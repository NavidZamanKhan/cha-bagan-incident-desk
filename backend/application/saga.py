"""Step 11 durable remediation Saga coordinator with reverse-order compensation.

Strict invariants:
- No database transaction is ever held open while making external provider calls.
- Interrupted Sagas resume from persisted step state and reconcile via `lookup()`
  before retrying; ambiguous outcomes never blind-retry.
- Previously admitted steps continue reconciling even when the kill switch is enabled,
  without admitting new forward steps.
- Compensation revalidates safety and controller ownership, runs in reverse order,
  never marks a pending compensating PR as completed compensation, and escalates
  conflicts/failures to human review.
- Cause removal, deployment synchronization, and symptom recovery are tracked distinctly.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

from backend.adapters.persistence.authorization import make_effect_key
from backend.adapters.persistence.saga import (
    MemorySagaStore,
    PostgresSagaStore,
    SagaRecord,
    SagaStepRecord,
)
from backend.adapters.remediation.simulated import (
    AUTHORITATIVE_NOT_FOUND,
    AmbiguousEffectError,
    PreEffectTransientError,
)
from backend.adapters.telemetry.runtime import current_correlation_id, observed
from backend.application.verification import (
    HoldPolicy,
    discover_verify_recovery_fn,
    enforce_sample_hold,
)
from backend.contracts import (
    Actor,
    CommandRequest,
    EffectReceipt,
    EvaluateGuardsFn,
    EventType,
    GuardOutcome,
    PlannedAction,
    ReceiptStatus,
    Remediation,
    RunContext,
    SafetySnapshot,
    Scope,
    SliEvaluation,
    SyncObservation,
    VerificationDisposition,
    VerifyRecoveryFn,
    canonical_payload_digest,
)

SagaStore = PostgresSagaStore | MemorySagaStore

_CONFLICTING_CONTROLLER_STATES = frozenset({
    "conflict",
    "controller_conflict",
    "self_heal",
    "self_heal_active",
    "deny_window",
    "reconciling",
})


@dataclass(frozen=True)
class SagaActionStep:
    """One durable step within a remediation Saga."""

    name: str
    command: CommandRequest
    planned_action: PlannedAction | None = None


@dataclass(frozen=True)
class SagaRunResult:
    """Measured Saga state returned after a forward or compensation pass."""

    saga: SagaRecord
    steps: tuple[SagaStepRecord, ...]
    stale_lease: bool = False


def _receipt_to_dict(receipt: EffectReceipt) -> dict[str, Any]:
    data = asdict(receipt)
    data["status"] = receipt.status.value
    data["evidence_refs"] = list(receipt.evidence_refs)
    return data


def _receipt_from_dict(data: dict[str, Any]) -> EffectReceipt:
    return EffectReceipt(
        command_id=str(data["command_id"]),
        status=ReceiptStatus(data["status"]),
        effect_key=str(data["effect_key"]),
        target=str(data["target"]),
        before=data.get("before"),
        after=data.get("after"),
        provider_ref=data.get("provider_ref"),
        applied_at=data.get("applied_at"),
        evidence_refs=tuple(data.get("evidence_refs") or ()),
    )


def _is_authoritative_not_found(provider: Remediation, status: ReceiptStatus, detail: str | None) -> bool:
    return (
        bool(getattr(provider, "supports_authoritative_not_found", False))
        and status is ReceiptStatus.UNKNOWN
        and detail == AUTHORITATIVE_NOT_FOUND
    )


class RemediationSagaCoordinator:
    """Coordinates durable, resumable, compensable remediation Sagas."""

    def __init__(
        self,
        saga_store: SagaStore,
        provider: Remediation,
        *,
        kill_state_provider: Callable[[], dict[str, Any]],
        evaluate_guards: EvaluateGuardsFn | None = None,
        verify_recovery: VerifyRecoveryFn | None = None,
        authoritative_guard: bool = False,
        execution_mode: str = "simulated",
    ) -> None:
        if execution_mode not in ("simulated", "gitops_test"):
            raise ValueError(f"Unsupported execution_mode: {execution_mode}")
        if execution_mode == "simulated" and not getattr(provider, "simulated", False):
            raise ValueError("Simulated Saga mode requires a simulated Remediation provider")
        self.store = saga_store
        self.provider = provider
        self.kill_state_provider = kill_state_provider
        self.evaluate_guards = evaluate_guards
        self.verify_recovery = verify_recovery if verify_recovery is not None else discover_verify_recovery_fn()
        self.authoritative_guard = authoritative_guard
        self.execution_mode = execution_mode

    def _ctx(self, saga_id: str, run_id: str, target: str | None) -> RunContext:
        return RunContext(
            run_id=run_id or "saga-run",
            scope=Scope(environment=self.execution_mode, service=target),
            as_of=datetime.now(UTC).isoformat(),
            config_version="step11-saga",
            adapter_profile=self.execution_mode,
            correlation_id=current_correlation_id() or saga_id,
        )

    def _check_authorization(
        self,
        snapshot: SafetySnapshot | None,
        action: PlannedAction | None,
        *,
        for_compensation: bool = False,
    ) -> tuple[bool, str | None]:
        kill_state = self.kill_state_provider()
        if not for_compensation and bool(kill_state.get("kill_enabled", True)):
            return False, "KILL_SWITCH_ENABLED"
        if snapshot is None:
            return False, "SAFETY_SNAPSHOT_UNAVAILABLE"
        if snapshot.emergency_change:
            return False, "EMERGENCY_HOLD"
        if (snapshot.controller_state or "").lower() in _CONFLICTING_CONTROLLER_STATES:
            return False, "CONTROLLER_CONFLICT"
        if not self.authoritative_guard or self.evaluate_guards is None:
            return False, "SAFETY_GUARD_UNAVAILABLE"
        if action is not None:
            trace = self.evaluate_guards(action, snapshot, {})
            if getattr(trace, "simulated", False):
                return False, "SIMULATED_GUARD_REJECTED"
            if trace.effective_decision is not GuardOutcome.PASS:
                return False, f"GUARD_{trace.effective_decision.value.upper()}"
        return True, None

    @observed("saga.simulated")
    def run_simulated_saga(
        self,
        saga_id: str,
        incident_id: str,
        run_id: str,
        actor: Actor,
        steps: tuple[SagaActionStep, ...],
        *,
        snapshot: SafetySnapshot | None,
        post_effect_sli: tuple[SliEvaluation, ...] = (),
        policy: dict[str, Any] | None = None,
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        auto_compensate_on_failure: bool = True,
    ) -> SagaRunResult:
        """Execute or resume a multi-step simulated remediation Saga."""
        if not steps:
            raise ValueError("Saga requires at least one step")
        action_digest = canonical_payload_digest(
            [{"name": s.name, "payload": s.command.payload} for s in steps],
        )
        kill_state = self.kill_state_provider()
        self.store.create_or_load_saga(
            saga_id, incident_id, run_id, action_digest, self.execution_mode,
            kill_version=int(kill_state.get("version", 0)), fence=fence,
        )

        last_receipt: EffectReceipt | None = None
        last_target: str | None = None

        for idx, step_spec in enumerate(steps):
            effect_key = make_effect_key(incident_id, action_digest, f"{saga_id}:step-{idx}:{step_spec.name}")
            ctx = self._ctx(saga_id, run_id, step_spec.command.target or step_spec.command.payload.get("target"))
            last_target = ctx.scope.service

            existing = self.store.get_step(saga_id, idx)
            if existing is not None and existing.status == "completed":
                if existing.receipt_json:
                    last_receipt = _receipt_from_dict(existing.receipt_json)
                continue

            # If previously admitted, reconcile via provider.lookup() BEFORE retrying,
            # EVEN WHEN the kill switch is enabled!
            if existing is not None and existing.status == "admitted":
                state = self.provider.lookup(effect_key, ctx)
                if state.status is ReceiptStatus.APPLIED:
                    rec = EffectReceipt(
                        f"rec-{saga_id}-{idx}", ReceiptStatus.APPLIED, effect_key,
                        last_target or "simulated", provider_ref=state.provider_ref,
                        applied_at=datetime.now(UTC).isoformat(),
                    )
                    ok = self.store.record_step_outcome(
                        saga_id, idx, status="completed", provider_ref=state.provider_ref,
                        receipt_json=_receipt_to_dict(rec), fence=fence,
                        outbox_id=outbox_id, worker_id=worker_id,
                        audit_event=(incident_id, run_id, actor, EventType.SAGA_STEP_COMPLETED, {
                            "saga_id": saga_id, "step_index": idx, "step_name": step_spec.name,
                            "effect_key": effect_key, "reconciled": True,
                            "provider_ref": state.provider_ref, "simulated": True,
                        }),
                    )
                    if not ok:
                        return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                    last_receipt = rec
                    continue
                if not _is_authoritative_not_found(self.provider, state.status, state.detail):
                    reason = f"AMBIGUOUS_PROVIDER_STATE:{state.status.value}"
                    ok = self.store.record_step_outcome(
                        saga_id, idx, status="ambiguous", failure_reason=reason,
                        fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    )
                    if not ok:
                        return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                    self.store.update_saga(
                        saga_id, status="escalated", current_step=step_spec.name,
                        failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                        audit_event=(incident_id, run_id, actor, EventType.INCIDENT_ESCALATED, {
                            "saga_id": saga_id, "reason": reason, "step_name": step_spec.name,
                            "effect_key": effect_key,
                        }),
                    )
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

            # Revalidate kill-switch and authorization before admitting any new step.
            auth_ok, auth_reason = self._check_authorization(snapshot, step_spec.planned_action)
            if not auth_ok:
                ok_prep, _ = self.store.prepare_step(
                    saga_id, idx, step_spec.name, effect_key,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id, admit=False,
                )
                if not ok_prep:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                self.store.record_step_outcome(
                    saga_id, idx, status="failed", failure_reason=auth_reason,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(incident_id, run_id, actor, EventType.ACTION_REFUSED, {
                        "saga_id": saga_id, "step_name": step_spec.name, "reason": auth_reason,
                        "effect_key": effect_key,
                    }),
                )
                self.store.update_saga(
                    saga_id, status="failed", current_step=step_spec.name,
                    failure_reason=auth_reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

            # Phase 1 (short DB tx): mark step admitted, commit, and close DB connection.
            ok_admit, _ = self.store.prepare_step(
                saga_id, idx, step_spec.name, effect_key,
                fence=fence, outbox_id=outbox_id, worker_id=worker_id, admit=True,
            )
            if not ok_admit:
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)

            # Phase 2 (NO DB transaction held): execute external provider call.
            try:
                receipt = self.provider.execute(step_spec.command, effect_key, fence, ctx)
            except PreEffectTransientError as exc:
                reason = f"TRANSIENT_PRE_EFFECT:{exc}"
                ok = self.store.record_step_outcome(
                    saga_id, idx, status="failed", failure_reason=reason,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                if auto_compensate_on_failure and idx > 0:
                    return self.compensate(
                        saga_id, actor, snapshot=snapshot, reason=reason,
                        fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    )
                self.store.update_saga(
                    saga_id, status="failed", current_step=step_spec.name,
                    failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))
            except (AmbiguousEffectError, Exception) as exc:  # noqa: BLE001
                reason = f"AMBIGUOUS_EXTERNAL_OUTCOME:{type(exc).__name__}"
                ok = self.store.record_step_outcome(
                    saga_id, idx, status="ambiguous", failure_reason=reason,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                self.store.update_saga(
                    saga_id, status="escalated", current_step=step_spec.name,
                    failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(incident_id, run_id, actor, EventType.INCIDENT_ESCALATED, {
                        "saga_id": saga_id, "step_name": step_spec.name,
                        "reason": reason, "effect_key": effect_key,
                    }),
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

            # Phase 3 (short DB tx): verify fence and commit receipt + audit event.
            if receipt.status is ReceiptStatus.APPLIED:
                ok = self.store.record_step_outcome(
                    saga_id, idx, status="completed", provider_ref=receipt.provider_ref,
                    receipt_json=_receipt_to_dict(receipt), fence=fence,
                    outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(incident_id, run_id, actor, EventType.SAGA_STEP_COMPLETED, {
                        "saga_id": saga_id, "step_index": idx, "step_name": step_spec.name,
                        "effect_key": effect_key, "provider_ref": receipt.provider_ref,
                        "reconciled": False, "simulated": True,
                    }),
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                last_receipt = receipt
            else:
                reason = f"STEP_REJECTED:{receipt.status.value}"
                ok = self.store.record_step_outcome(
                    saga_id, idx, status="failed", receipt_json=_receipt_to_dict(receipt),
                    failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                if auto_compensate_on_failure and idx > 0:
                    return self.compensate(
                        saga_id, actor, snapshot=snapshot, reason=reason,
                        fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    )
                self.store.update_saga(
                    saga_id, status="failed", current_step=step_spec.name,
                    failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

        return self._finish_sync_and_verify(
            saga_id, incident_id, run_id, actor, last_receipt, last_target or "simulated",
            desired_sha=last_receipt.provider_ref if last_receipt else "",
            post_effect_sli=post_effect_sli, policy=policy or {},
            fence=fence, outbox_id=outbox_id, worker_id=worker_id,
        )

    @observed("saga.gitops")
    def run_gitops_saga(
        self,
        saga_id: str,
        incident_id: str,
        run_id: str,
        actor: Actor,
        command: CommandRequest,
        *,
        snapshot: SafetySnapshot | None,
        planned_action: PlannedAction | None = None,
        required_checks: tuple[str, ...] = (),
        post_effect_sli: tuple[SliEvaluation, ...] = (),
        policy: dict[str, Any] | None = None,
        fence: int = 0,
    ) -> SagaRunResult:
        """Drive or resume a disposable-repo GitOps PR Saga through preview->PR->merge->sync->verify."""
        if self.execution_mode != "gitops_test":
            raise ValueError("GitOps Saga requires execution_mode='gitops_test'")
        repo = str(command.payload.get("repo") or command.target or "")
        action_digest = canonical_payload_digest(command.payload)
        ctx = self._ctx(saga_id, run_id, repo)
        kill_state = self.kill_state_provider()
        self.store.create_or_load_saga(
            saga_id, incident_id, run_id, action_digest, "gitops_test",
            kill_version=int(kill_state.get("version", 0)), fence=fence,
        )

        # Step 0: preview (no DB tx during external call)
        preview_step = self.store.get_step(saga_id, 0)
        preview_diff: dict[str, Any]
        if preview_step is not None and preview_step.status == "completed" and preview_step.receipt_json:
            preview_diff = dict(preview_step.receipt_json)
        else:
            self.store.prepare_step(
                saga_id, 0, "preview", make_effect_key(incident_id, action_digest, f"{saga_id}:preview"),
                fence=fence, admit=True,
            )
            prev = self.provider.preview(command, ctx)
            if prev.guards.effective_decision is not GuardOutcome.PASS:
                reason = prev.guards.guards[0].reason_code if prev.guards.guards else "PREVIEW_REFUSED"
                self.store.record_step_outcome(saga_id, 0, status="failed", failure_reason=reason, fence=fence)
                self.store.update_saga(saga_id, status="failed", current_step="preview",
                                       failure_reason=reason, fence=fence)
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))
            preview_diff = dict(prev.diff)
            self.store.record_step_outcome(
                saga_id, 0, status="completed", receipt_json=preview_diff, fence=fence,
            )

        # Step 1: open_pr (reconcile via lookup if previously admitted)
        pr_effect_key = make_effect_key(incident_id, action_digest, f"{saga_id}:open_pr")
        pr_step = self.store.get_step(saga_id, 1)
        pr_receipt: EffectReceipt | None = None
        if pr_step is not None and pr_step.status in ("completed", "pending_external") and pr_step.receipt_json:
            pr_receipt = _receipt_from_dict(pr_step.receipt_json)
        else:
            if pr_step is not None and pr_step.status == "admitted":
                state = self.provider.lookup(pr_effect_key, ctx)
                if state.status in (ReceiptStatus.PENDING, ReceiptStatus.APPLIED) and state.provider_ref:
                    pr_receipt = EffectReceipt(
                        f"git-rec-{saga_id}", state.status, pr_effect_key, repo,
                        before={"file_path": preview_diff["file_path"], "fields": preview_diff["before"]},
                        after={"file_path": preview_diff["file_path"], "fields": preview_diff["after"]},
                        provider_ref=state.provider_ref,
                    )
                    self.store.record_step_outcome(
                        saga_id, 1,
                        status="completed" if state.status is ReceiptStatus.APPLIED else "pending_external",
                        provider_ref=state.provider_ref,
                        receipt_json=_receipt_to_dict(pr_receipt), fence=fence,
                    )
                elif not _is_authoritative_not_found(self.provider, state.status, state.detail):
                    reason = f"AMBIGUOUS_PR_STATE:{state.detail}"
                    self.store.record_step_outcome(saga_id, 1, status="ambiguous",
                                                   failure_reason=reason, fence=fence)
                    self.store.update_saga(saga_id, status="escalated", current_step="open_pr",
                                           failure_reason=reason, fence=fence)
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

            if pr_receipt is None:
                auth_ok, auth_reason = self._check_authorization(snapshot, planned_action)
                if not auth_ok:
                    self.store.prepare_step(saga_id, 1, "open_pr", pr_effect_key, fence=fence, admit=False)
                    self.store.record_step_outcome(saga_id, 1, status="failed",
                                                   failure_reason=auth_reason, fence=fence)
                    self.store.update_saga(saga_id, status="failed", current_step="authorize",
                                           failure_reason=auth_reason, fence=fence)
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

                self.store.prepare_step(saga_id, 1, "open_pr", pr_effect_key, fence=fence, admit=True)
                bound_cmd = CommandRequest(
                    command.command_type, command.incident_id, command.run_id, target=repo,
                    payload={**command.payload, "approved_preview_digest": preview_diff["preview_digest"]},
                )
                pr_receipt = self.provider.execute(bound_cmd, pr_effect_key, fence, ctx)
                if pr_receipt.status is ReceiptStatus.REFUSED or not pr_receipt.provider_ref:
                    self.store.record_step_outcome(saga_id, 1, status="failed",
                                                   failure_reason="PR_EXECUTION_REFUSED", fence=fence)
                    self.store.update_saga(saga_id, status="failed", current_step="open_pr",
                                           failure_reason="PR_EXECUTION_REFUSED", fence=fence)
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))
                self.store.record_step_outcome(
                    saga_id, 1,
                    status="completed" if pr_receipt.status is ReceiptStatus.APPLIED else "pending_external",
                    provider_ref=pr_receipt.provider_ref,
                    receipt_json=_receipt_to_dict(pr_receipt), fence=fence,
                    audit_event=(incident_id, run_id, actor, EventType.SAGA_STEP_COMPLETED, {
                        "saga_id": saga_id, "step_name": "open_pr",
                        "effect_key": pr_effect_key, "provider_ref": pr_receipt.provider_ref,
                    }),
                )

        # Step 2: gated merge (checks approval, required checks, branch protection, revisions)
        merge_step = self.store.get_step(saga_id, 2)
        merge_sha: str
        if merge_step is not None and merge_step.status == "completed" and merge_step.provider_ref:
            merge_sha = merge_step.provider_ref.split("@", 1)[1]
            merge_receipt = _receipt_from_dict(merge_step.receipt_json) if merge_step.receipt_json else pr_receipt
        else:
            auth_ok, auth_reason = self._check_authorization(snapshot, planned_action)
            if not auth_ok:
                self.store.update_saga(saga_id, status="escalated", current_step="merge",
                                       failure_reason=auth_reason, fence=fence)
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

            assert pr_receipt.provider_ref is not None
            pr_num_str, head_sha = pr_receipt.provider_ref.removeprefix("pr:").split("@", 1)
            merge_effect_key = make_effect_key(incident_id, action_digest, f"{saga_id}:merge")
            self.store.prepare_step(saga_id, 2, "merge", merge_effect_key, fence=fence, admit=True)
            merge_fn = getattr(self.provider, "merge_if_approved", None)
            if merge_fn is None:
                self.store.record_step_outcome(saga_id, 2, status="failed",
                                               failure_reason="MERGE_UNSUPPORTED", fence=fence)
                self.store.update_saga(saga_id, status="failed", current_step="merge",
                                       failure_reason="MERGE_UNSUPPORTED", fence=fence)
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))
            merge_receipt = merge_fn(
                repo, int(pr_num_str),
                expected_head_sha=head_sha,
                expected_base_sha=preview_diff["target_revision"],
                required_checks=required_checks,
                effect_key=pr_effect_key,
            )
            if merge_receipt.status is not ReceiptStatus.APPLIED or not merge_receipt.provider_ref:
                self.store.record_step_outcome(
                    saga_id, 2, status="pending_external",
                    failure_reason="AWAITING_APPROVAL_OR_CHECKS", fence=fence,
                )
                self.store.update_saga(
                    saga_id, status="waiting_approval", current_step="merge",
                    failure_reason="AWAITING_APPROVAL_OR_CHECKS", fence=fence,
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))
            merge_sha = merge_receipt.provider_ref.split("@", 1)[1]
            self.store.record_step_outcome(
                saga_id, 1, status="completed", provider_ref=merge_receipt.provider_ref,
                receipt_json=_receipt_to_dict(EffectReceipt(
                    pr_receipt.command_id, ReceiptStatus.APPLIED, pr_effect_key, repo,
                    before=pr_receipt.before, after=pr_receipt.after,
                    provider_ref=merge_receipt.provider_ref, applied_at=merge_receipt.applied_at,
                )),
                fence=fence,
            )
            self.store.record_step_outcome(
                saga_id, 2, status="completed", provider_ref=merge_receipt.provider_ref,
                receipt_json=_receipt_to_dict(merge_receipt), fence=fence,
                audit_event=(incident_id, run_id, actor, EventType.SAGA_STEP_COMPLETED, {
                    "saga_id": saga_id, "step_name": "merge",
                    "effect_key": merge_effect_key, "provider_ref": merge_receipt.provider_ref,
                    "cause_removed_git": True, "deployment_synced": None,
                }),
            )

        return self._finish_sync_and_verify(
            saga_id, incident_id, run_id, actor, merge_receipt, repo,
            desired_sha=merge_sha, post_effect_sli=post_effect_sli,
            policy=policy or {}, fence=fence, cause_removed_hint=True,
        )

    def _finish_sync_and_verify(
        self,
        saga_id: str,
        incident_id: str,
        run_id: str,
        actor: Actor,
        receipt: EffectReceipt | None,
        target: str,
        *,
        desired_sha: str,
        post_effect_sli: tuple[SliEvaluation, ...],
        policy: dict[str, Any],
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
        cause_removed_hint: bool | None = None,
    ) -> SagaRunResult:
        """Keep cause removal, deployment synchronization, and symptom recovery distinct."""
        ctx = self._ctx(saga_id, run_id, target)
        sync_obs: SyncObservation | None = None
        if desired_sha:
            sync_obs = self.provider.sync_status(target, desired_sha, ctx)
        deployment_synced = sync_obs.synced if sync_obs is not None else None

        if self.verify_recovery is None or receipt is None:
            ok = self.store.update_saga(
                saga_id,
                status="verifying" if deployment_synced is not False else "waiting_sync",
                current_step="verify",
                cause_removed=cause_removed_hint,
                deployment_synced=deployment_synced,
                symptom_resolved=None,
                failure_reason="VERIFIER_UNAVAILABLE",
                fence=fence, outbox_id=outbox_id, worker_id=worker_id,
            )
            return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), not ok)

        verify_policy = {
            **policy,
            "min_hold_intervals": max(3, int(policy.get("min_hold_intervals", 3))),
        }
        verification = self.verify_recovery(receipt, sync_obs, post_effect_sli, verify_policy)
        disposition, gap = enforce_sample_hold(
            verification, post_effect_sli,
            HoldPolicy(
                min_intervals=verify_policy["min_hold_intervals"],
                min_hold_seconds=max(180, int(policy.get("min_hold_seconds", 180))),
            ),
        )
        verification = replace(verification, disposition=disposition, remaining_gap=gap)
        if verification.disposition is VerificationDisposition.PASS:
            final_status = "completed"
            ev_type = EventType.RECOVERY_VERIFIED
            reason = None
        elif verification.disposition is VerificationDisposition.FAIL:
            final_status = "escalated"
            ev_type = EventType.VERIFICATION_FAILED
            reason = verification.remaining_gap or "VERIFICATION_FAILED"
        else:
            final_status = "verifying"
            ev_type = EventType.STAGE_STOPPED
            reason = verification.remaining_gap or f"VERIFICATION_{verification.disposition.value.upper()}"

        ok = self.store.update_saga(
            saga_id,
            status=final_status,
            current_step="verify",
            cause_removed=verification.cause_removed,
            deployment_synced=deployment_synced,
            symptom_resolved=verification.symptom_resolved,
            failure_reason=reason,
            fence=fence, outbox_id=outbox_id, worker_id=worker_id,
            audit_event=(incident_id, run_id, actor, ev_type, {
                "saga_id": saga_id,
                "verification_id": verification.id,
                "disposition": verification.disposition.value,
                "cause_removed": verification.cause_removed,
                "deployment_synced": deployment_synced,
                "symptom_resolved": verification.symptom_resolved,
                "remaining_gap": verification.remaining_gap,
            }),
        )
        return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), not ok)

    @observed("saga.compensate")
    def compensate(
        self,
        saga_id: str,
        actor: Actor,
        *,
        snapshot: SafetySnapshot | None,
        planned_action: PlannedAction | None = None,
        reason: str = "COMPENSATION_REQUESTED",
        fence: int = 0,
        outbox_id: str | None = None,
        worker_id: str | None = None,
    ) -> SagaRunResult:
        """Compensate completed/pending steps in reverse order after safety/controller checks."""
        saga = self.store.load_saga(saga_id)
        if saga is None:
            raise ValueError(f"Unknown saga_id: {saga_id}")

        # Revalidate safety and controller ownership BEFORE compensating!
        auth_ok, auth_reason = self._check_authorization(
            snapshot, planned_action, for_compensation=True,
        )
        if not auth_ok:
            full_reason = f"COMPENSATION_BLOCKED:{auth_reason}"
            ok = self.store.update_saga(
                saga_id, status="escalated", current_step="compensate",
                failure_reason=full_reason, fence=fence,
                outbox_id=outbox_id, worker_id=worker_id,
                audit_event=(saga.incident_id, saga.run_id, actor, EventType.INCIDENT_ESCALATED, {
                    "saga_id": saga_id, "reason": full_reason,
                }),
            )
            return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), not ok)

        ok_start = self.store.update_saga(
            saga_id, status="compensating", current_step="compensate",
            failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
        )
        if not ok_start:
            return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)

        steps = self.store.list_steps(saga_id)
        pending_comp = False
        for step in reversed(steps):
            if step.step_name in ("preview", "merge"):
                continue
            if step.status not in ("completed", "pending_external") or not step.receipt_json:
                continue
            receipt = _receipt_from_dict(step.receipt_json)
            undo_key = make_effect_key(
                saga.incident_id, saga.action_digest, f"{saga_id}:undo-{step.step_index}:{step.step_name}",
            )
            ctx = self._ctx(saga_id, saga.run_id, receipt.target)

            # Call provider.undo() strictly OUTSIDE any DB transaction!
            undo_res = self.provider.undo(receipt, undo_key, ctx)

            if (undo_res.receipt is not None
                    and undo_res.receipt.status is ReceiptStatus.COMPENSATED
                    and not undo_res.review_required):
                ok = self.store.record_step_outcome(
                    saga_id, step.step_index, status="compensated",
                    provider_ref=undo_res.receipt.provider_ref,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(saga.incident_id, saga.run_id, actor, EventType.SAGA_COMPENSATED, {
                        "saga_id": saga_id, "step_index": step.step_index,
                        "step_name": step.step_name, "undo_key": undo_key,
                        "provider_ref": undo_res.receipt.provider_ref,
                    }),
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
            elif undo_res.receipt is not None and undo_res.receipt.status is ReceiptStatus.PENDING:
                # Never mark a pending compensating PR as completed compensation!
                pending_comp = True
                ok = self.store.record_step_outcome(
                    saga_id, step.step_index, status="compensation_pending",
                    provider_ref=undo_res.receipt.provider_ref,
                    failure_reason=undo_res.reason,
                    fence=fence, outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(saga.incident_id, saga.run_id, actor, EventType.STAGE_STOPPED, {
                        "saga_id": saga_id, "step_index": step.step_index,
                        "status": "compensation_pending", "reason": undo_res.reason,
                        "provider_ref": undo_res.receipt.provider_ref,
                    }),
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
            else:
                esc_reason = undo_res.reason or "COMPENSATION_FAILED"
                ok = self.store.record_step_outcome(
                    saga_id, step.step_index, status="escalated",
                    failure_reason=esc_reason, fence=fence,
                    outbox_id=outbox_id, worker_id=worker_id,
                )
                if not ok:
                    return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), True)
                self.store.update_saga(
                    saga_id, status="escalated", current_step=step.step_name,
                    failure_reason=esc_reason, fence=fence,
                    outbox_id=outbox_id, worker_id=worker_id,
                    audit_event=(saga.incident_id, saga.run_id, actor, EventType.INCIDENT_ESCALATED, {
                        "saga_id": saga_id, "step_index": step.step_index,
                        "step_name": step.step_name, "reason": esc_reason,
                    }),
                )
                return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id))

        final_status = "compensation_pending" if pending_comp else "compensated"
        ok_end = self.store.update_saga(
            saga_id, status=final_status, current_step="compensate",
            failure_reason=reason, fence=fence, outbox_id=outbox_id, worker_id=worker_id,
        )
        return SagaRunResult(self.store.load_saga(saga_id), self.store.list_steps(saga_id), not ok_end)
