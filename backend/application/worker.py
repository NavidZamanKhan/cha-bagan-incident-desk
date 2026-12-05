"""Independently runnable Step 9 transactional outbox worker with lease fencing.

Delivery semantics: at-least-once claim with fenced atomic reconciliation.
Never claims exactly-once external execution without provider-side guarantees.
Real Git/production remediation remains disabled; only explicitly isolated
simulated execution (`destination='remediation:simulated'`) is processed.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.adapters.persistence._postgres import PostgresAuditStore, _install_schema
from backend.adapters.persistence.authorization import (
    OutboxAdmission,
    PostgresAuthorization,
    configure_trace_hooks,
)
from backend.adapters.persistence.saga import PostgresSagaStore
from backend.adapters.remediation.simulated import (
    AUTHORITATIVE_NOT_FOUND,
    AmbiguousEffectError,
    PersistentSimulatedRemediation,
    PreEffectTransientError,
)
from backend.adapters.telemetry.runtime import (
    configure_telemetry,
    current_correlation_id,
    current_trace_id,
    current_traceparent,
    observed,
    telemetry,
)
from backend.application.intake import project_incident
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    EventType,
    ReceiptStatus,
    Remediation,
    RunContext,
    Scope,
)

DELIVERY_SEMANTICS = "at_least_once_with_provider_reconciliation"


@dataclass(frozen=True)
class WorkerStepResult:
    """Measured outcome of one `run_once()` poll cycle."""

    claimed: bool
    outbox_id: str | None = None
    fence: int | None = None
    outcome: str = "idle"
    detail: str | None = None


def _is_authoritative_not_found(provider: Remediation, state_status: ReceiptStatus,
                                state_detail: str | None) -> bool:
    return (
        bool(getattr(provider, "supports_authoritative_not_found", False))
        and state_status is ReceiptStatus.UNKNOWN
        and state_detail == AUTHORITATIVE_NOT_FOUND
    )


class OutboxWorker:
    """Claims fenced outbox rows, atomically revalidates safety, and reconciles effects."""

    def __init__(
        self,
        store: PostgresAuditStore,
        ledger: PostgresAuthorization,
        provider: Remediation,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 15,
        max_attempts: int = 3,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        l3_allowlisted: bool = False,
        saga_store: PostgresSagaStore | None = None,
    ) -> None:
        if not getattr(provider, "simulated", False):
            raise ValueError("Real remediation providers remain disabled in Step 9")
        configure_telemetry()
        configure_trace_hooks(current_correlation_id, current_trace_id, current_traceparent)
        self.store = store
        self.ledger = ledger
        self.provider = provider
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.l3_allowlisted = l3_allowlisted
        self.saga_store = saga_store

    def _backoff_iso(self, attempts: int) -> str:
        delay = min(self.max_backoff_seconds,
                    self.base_backoff_seconds * (2 ** max(0, attempts - 1)))
        return (datetime.now(UTC) + timedelta(seconds=delay)).isoformat()

    def _context(self, admission: OutboxAdmission) -> RunContext:
        return RunContext(
            run_id=admission.run_id or "worker-run",
            scope=Scope(environment="simulated-worker",
                        service=(admission.command_payload or {}).get("target")),
            as_of=datetime.now(UTC).isoformat(),
            config_version="step9-simulated",
            adapter_profile="simulated-remediation",
            correlation_id=admission.correlation_id or admission.outbox_id,
        )

    def _base_payload(self, admission: OutboxAdmission, fence: int, **extra: Any) -> dict[str, Any]:
        requested = admission.command_payload or {}
        return {
            "outbox_id": admission.outbox_id,
            "fence": fence,
            "worker_id": self.worker_id,
            "effect_key": admission.effect_key,
            "action_digest": admission.action_digest,
            "requested_target": requested.get("target"),
            "requested_target_revision": requested.get("target_revision"),
            "simulated": True,
            "external_execution": False,
            "delivery_semantics": DELIVERY_SEMANTICS,
            "provider_idempotent": bool(getattr(self.provider, "provider_idempotent", False)),
            **extra,
        }

    def heartbeat(self, *, status: str = "running", processed_delta: int = 0,
                  failed_delta: int = 0, last_error: str | None = None) -> None:
        self.ledger.record_worker_heartbeat(
            self.worker_id,
            status=status,
            processed_delta=processed_delta,
            failed_delta=failed_delta,
            last_error=last_error,
        )

    @observed("worker")
    def run_once(self) -> WorkerStepResult:
        self.heartbeat(status="running")
        claim = self.store.claim_outbox(self.worker_id, self.lease_seconds)
        if claim is None:
            return WorkerStepResult(claimed=False, outcome="idle")

        outbox_id = claim.outbox_id
        fence = claim.fence
        admission = self.ledger.admit_outbox_execution(
            outbox_id, fence, self.worker_id, l3_allowlisted=self.l3_allowlisted,
        )
        if admission.outcome == "stale_lease":
            return WorkerStepResult(True, outbox_id, fence, "stale_lease",
                                    "Lease lost before admission")
        if admission.outcome == "refused":
            self.heartbeat(status="running", processed_delta=1)
            return WorkerStepResult(True, outbox_id, fence, "refused", admission.reason)

        actor = admission.actor or Actor(self.worker_id, ActorRole.SYSTEM)
        idem_key = str(claim.row.payload.get("idempotency_key", ""))
        ctx = self._context(admission)

        if admission.outcome == "reconcile_existing":
            return self._reconcile(admission, fence, actor, idem_key, ctx)

        # Newly admitted effect (kill switch was off & approval verified atomically).
        command = CommandRequest(
            command_type="reserve_action",
            incident_id=admission.incident_id,
            run_id=admission.run_id,
            target=(admission.command_payload or {}).get("target"),
            payload=dict(admission.command_payload or {}),
        )
        try:
            with telemetry().span("platform.worker.effect", admission.traceparent) as span:
                if span is not None and admission.correlation_id:
                    span.set_attribute("cha_bagan.correlation_id", admission.correlation_id)
                receipt = self.provider.execute(command, admission.effect_key, fence, ctx)
        except PreEffectTransientError as exc:
            return self._handle_safe_pre_effect_failure(admission, fence, actor, idem_key, str(exc))
        except AmbiguousEffectError as exc:
            return self._complete_ambiguous(admission, fence, actor, idem_key, str(exc))
        except Exception as exc:  # noqa: BLE001 - treat unknown provider exception as ambiguous
            return self._complete_ambiguous(
                admission, fence, actor, idem_key, f"Uncertain provider failure: {type(exc).__name__}",
            )

        if receipt.status is ReceiptStatus.APPLIED:
            if (receipt.effect_key != admission.effect_key
                    or receipt.target != command.target
                    or not receipt.provider_ref or not receipt.applied_at):
                return self._complete_ambiguous(
                    admission, fence, actor, idem_key,
                    "Applied provider receipt does not match the admitted effect and target",
                )
            if self.saga_store is not None:
                saga_id = f"saga-{outbox_id}"
                self.saga_store.create_or_load_saga(
                    saga_id, admission.incident_id, admission.run_id,
                    admission.action_digest, "simulated",
                    kill_version=admission.kill_version, fence=fence,
                )
                ok_s, _ = self.saga_store.prepare_step(
                    saga_id, 0, "execute", admission.effect_key,
                    fence=fence, outbox_id=outbox_id, worker_id=self.worker_id, admit=True,
                )
                if not ok_s:
                    return WorkerStepResult(True, outbox_id, fence, "stale_lease",
                                            "Lease expired before Saga receipt commit")
                self.saga_store.record_step_outcome(
                    saga_id, 0, status="completed", provider_ref=receipt.provider_ref,
                    receipt_json={"command_id": receipt.command_id, "status": receipt.status.value,
                                  "effect_key": receipt.effect_key, "target": receipt.target,
                                  "provider_ref": receipt.provider_ref, "applied_at": receipt.applied_at},
                    fence=fence, outbox_id=outbox_id, worker_id=self.worker_id,
                )
                self.saga_store.update_saga(
                    saga_id, status="verifying", current_step="verify",
                    cause_removed=None, deployment_synced=None, symptom_resolved=None,
                    failure_reason="VERIFIER_UNAVAILABLE",
                    fence=fence, outbox_id=outbox_id, worker_id=self.worker_id,
                )
            ok = self.ledger.complete_outbox_execution(
                outbox_id, fence, self.worker_id,
                incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
                final_status="applied", event_type=EventType.ACTION_EXECUTED,
                event_payload=self._base_payload(
                    admission, fence, target=receipt.target,
                    provider_ref=receipt.provider_ref, applied_at=receipt.applied_at,
                    receipt=asdict(receipt), reconciled=False,
                ),
                provider_ref=receipt.provider_ref, idempotency_key=idem_key,
            )
            if not ok:
                return WorkerStepResult(True, outbox_id, fence, "stale_lease",
                                        "Lease expired before atomic completion")
            self.heartbeat(status="running", processed_delta=1)
            return WorkerStepResult(True, outbox_id, fence, "applied", receipt.provider_ref)

        return self._complete_ambiguous(
            admission, fence, actor, idem_key, f"Unexpected receipt status: {receipt.status.value}",
        )

    def _reconcile(
        self, admission: OutboxAdmission, fence: int, actor: Actor,
        idem_key: str, ctx: RunContext,
    ) -> WorkerStepResult:
        state = self.provider.lookup(admission.effect_key, ctx)
        if state.status is ReceiptStatus.APPLIED:
            ok = self.ledger.complete_outbox_execution(
                admission.outbox_id, fence, self.worker_id,
                incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
                final_status="reconciled", event_type=EventType.ACTION_REPLAYED,
                event_payload=self._base_payload(
                    admission, fence, provider_ref=state.provider_ref, reconciled=True,
                ),
                provider_ref=state.provider_ref, reconciled=True, idempotency_key=idem_key,
            )
            if not ok:
                return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease",
                                        "Lease expired before reconciliation commit")
            self.heartbeat(status="running", processed_delta=1)
            return WorkerStepResult(True, admission.outbox_id, fence, "reconciled",
                                    state.provider_ref)

        if state.status is ReceiptStatus.COMPENSATED:
            ok = self.ledger.complete_outbox_execution(
                admission.outbox_id, fence, self.worker_id,
                incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
                final_status="compensated", event_type=EventType.SAGA_COMPENSATED,
                event_payload=self._base_payload(
                    admission, fence, provider_ref=state.provider_ref, reconciled=True,
                ),
                provider_ref=state.provider_ref, reconciled=True, idempotency_key=idem_key,
            )
            if not ok:
                return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease")
            self.heartbeat(status="running", processed_delta=1)
            return WorkerStepResult(True, admission.outbox_id, fence, "compensated")

        if _is_authoritative_not_found(self.provider, state.status, state.detail):
            if admission.kill_enabled:
                ok = self.ledger.complete_outbox_execution(
                    admission.outbox_id, fence, self.worker_id,
                    incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
                    final_status="refused", event_type=EventType.ACTION_REFUSED,
                    event_payload=self._base_payload(
                        admission, fence, reason="KILL_SWITCH_ENABLED",
                        detail="No prior effect occurred; kill switch blocks new admission",
                    ),
                    failure_reason="KILL_SWITCH_ENABLED", reconciled=True,
                    idempotency_key=idem_key,
                )
                if not ok:
                    return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease")
                self.heartbeat(status="running", processed_delta=1)
                return WorkerStepResult(True, admission.outbox_id, fence, "refused",
                                        "KILL_SWITCH_ENABLED")
            return self._handle_safe_pre_effect_failure(
                admission, fence, actor, idem_key,
                "Authoritative NOT_FOUND on reconciliation; safe retry",
            )

        return self._complete_ambiguous(
            admission, fence, actor, idem_key,
            f"Ambiguous provider state: {state.status.value} ({state.detail})",
        )

    def _handle_safe_pre_effect_failure(
        self, admission: OutboxAdmission, fence: int, actor: Actor,
        idem_key: str, detail: str,
    ) -> WorkerStepResult:
        if admission.attempts < self.max_attempts:
            next_at = self._backoff_iso(admission.attempts)
            ok = self.ledger.retry_outbox_execution(
                admission.outbox_id, fence, self.worker_id,
                next_at=next_at, failure_reason=detail, reset_admitted=True,
            )
            if not ok:
                return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease")
            self.heartbeat(status="running", failed_delta=1, last_error=detail)
            return WorkerStepResult(True, admission.outbox_id, fence, "retry_scheduled", next_at)

        ok = self.ledger.complete_outbox_execution(
            admission.outbox_id, fence, self.worker_id,
            incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
            final_status="failed", event_type=EventType.ACTION_REFUSED,
            event_payload=self._base_payload(
                admission, fence, reason="RETRY_BUDGET_EXHAUSTED", detail=detail,
            ),
            failure_reason="RETRY_BUDGET_EXHAUSTED", idempotency_key=idem_key,
        )
        if not ok:
            return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease")
        self.heartbeat(status="running", failed_delta=1, last_error="RETRY_BUDGET_EXHAUSTED")
        return WorkerStepResult(True, admission.outbox_id, fence, "failed",
                                "RETRY_BUDGET_EXHAUSTED")

    def _complete_ambiguous(
        self, admission: OutboxAdmission, fence: int, actor: Actor,
        idem_key: str, detail: str,
    ) -> WorkerStepResult:
        ok = self.ledger.complete_outbox_execution(
            admission.outbox_id, fence, self.worker_id,
            incident_id=admission.incident_id, run_id=admission.run_id, actor=actor,
            final_status="ambiguous", event_type=EventType.STAGE_STOPPED,
            event_payload=self._base_payload(
                admission, fence, reason="AMBIGUOUS_EXTERNAL_OUTCOME",
                reconciliation_required=True, detail=detail,
            ),
            failure_reason="AMBIGUOUS_EXTERNAL_OUTCOME", idempotency_key=idem_key,
        )
        if not ok:
            return WorkerStepResult(True, admission.outbox_id, fence, "stale_lease")
        self.heartbeat(status="running", failed_delta=1, last_error="AMBIGUOUS_EXTERNAL_OUTCOME")
        return WorkerStepResult(True, admission.outbox_id, fence, "ambiguous", detail)

    def run_forever(self, *, poll_interval: float = 0.5, max_cycles: int | None = None) -> int:
        stop = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop
            stop = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_stop)
            except (ValueError, OSError):
                pass

        cycles = 0
        try:
            while not stop and (max_cycles is None or cycles < max_cycles):
                result = self.run_once()
                cycles += 1
                if not result.claimed and not stop and (max_cycles is None or cycles < max_cycles):
                    time.sleep(poll_interval)
        finally:
            self.heartbeat(status="stopped")
        return cycles


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cha-Bagan Step 9 outbox worker (simulated only)")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--lease-seconds", type=int, default=15)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--base-backoff", type=float, default=1.0)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    parser.add_argument("--provider-db", default=os.getenv("CHA_BAGAN_SIM_PROVIDER_DB"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-cycles", type=int, default=None)
    args = parser.parse_args(argv)

    if not (os.getenv("CHA_BAGAN_PG_PASSWORD_FILE") or os.getenv("CHA_BAGAN_PG_DSN")):
        print("PostgreSQL worker requires CHA_BAGAN_PG_DSN or password file", file=sys.stderr)
        return 2
    if not args.provider_db:
        print("Simulated worker requires --provider-db or CHA_BAGAN_SIM_PROVIDER_DB",
              file=sys.stderr)
        return 2

    _install_schema()
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider = PersistentSimulatedRemediation(Path(args.provider_db))
    worker = OutboxWorker(
        store, ledger, provider,
        worker_id=args.worker_id,
        lease_seconds=args.lease_seconds,
        max_attempts=args.max_attempts,
        base_backoff_seconds=args.base_backoff,
    )
    if args.once:
        try:
            worker.run_once()
        finally:
            worker.heartbeat(status="stopped")
            telemetry().flush()
        return 0
    worker.run_forever(poll_interval=args.poll_interval, max_cycles=args.max_cycles)
    telemetry().flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
