"""Step 12 independent recovery verification and hold-window gate coordinator.

Delegates verification math exclusively to an injected `VerifyRecoveryFn` (never
recreating teammate-owned SLI/verification algorithms), fails closed when
authoritative verification is unavailable, enforces configurable hold/coverage
and independent deployment-sync gates, and preserves Scenario M's HOLD
(`cause_removed=True`, `symptom_resolved=False`) against premature resolution.
"""

from __future__ import annotations

import importlib
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from backend.application.commands import PlatformIncidentCommand
from backend.contracts import (
    Actor,
    CommandRequest,
    EffectReceipt,
    Outcome,
    Scope,
    SliEvaluation,
    SyncObservation,
    TimeWindow,
    Verification,
    VerificationDisposition,
    VerifyRecoveryFn,
)


@dataclass(frozen=True)
class PostFixSample:
    window: TimeWindow
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class PostFixEvidence:
    """Rows and provenance supplied by a server-owned telemetry adapter."""

    run_id: str
    action_ref: str
    source: Literal["telemetry", "fixture-replay"]
    source_ref: str
    fixture_hash: str | None
    observed_at: str
    source_digest: str
    samples: tuple[PostFixSample, ...]
    incident_id: str | None = None
    action_event_id: str | None = None
    action_receipt_digest: str | None = None
    scope: Scope | None = None
    metric_digest: str | None = None


@dataclass(frozen=True)
class HoldPolicy:
    """Configurable post-action observation hold and sample coverage gates (Contract §4)."""

    min_intervals: int = 3
    min_hold_seconds: int = 180
    min_coverage: float = 0.95
    require_sync: bool = False
    policy_version: str = "v0.1"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def discover_verify_recovery_fn() -> VerifyRecoveryFn | None:
    """Discover Tahmid's authoritative VerifyRecoveryFn when installed."""
    for mod_name in (
        "backend.domain.signals.verification",
        "backend.domain.safety.verification",
        "backend.domain.safety",
    ):
        try:
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, "verify_recovery", None)
            if callable(fn):
                return fn
        except ImportError:
            continue
    return None


def verification_to_dict(v: Verification) -> dict[str, Any]:
    data = asdict(v)
    data["disposition"] = v.disposition.value
    data["sli_refs"] = list(v.sli_refs)
    return data


def enforce_sample_hold(
    raw: Verification,
    samples: tuple[SliEvaluation, ...],
    policy: HoldPolicy,
) -> tuple[VerificationDisposition, str | None]:
    """Apply the platform's minimum three contiguous one-minute sample gate."""
    disposition, gap = raw.disposition, raw.remaining_gap
    required = max(3, policy.min_intervals)
    if len(samples) < required and disposition is VerificationDisposition.HOLD:
        return VerificationDisposition.UNKNOWN, "INSUFFICIENT_HOLD_OR_COVERAGE"
    if disposition is not VerificationDisposition.PASS:
        return disposition, gap

    windows = [(_parse_iso(s.window.start), _parse_iso(s.window.end)) for s in samples]
    one_minute_hold = all(
        start is not None and end is not None and (end - start).total_seconds() == 60
        for start, end in windows
    ) and all(windows[i][1] == windows[i + 1][0] for i in range(len(windows) - 1))
    held_s = (
        (windows[-1][1] - windows[0][0]).total_seconds()
        if windows and one_minute_hold else -1.0
    )
    if raw.cause_removed is not True or raw.symptom_resolved is not True:
        return VerificationDisposition.UNKNOWN, gap or "INCOMPLETE_CAUSE_OR_SYMPTOM_PROOF"
    if (
        len(samples) < required or not one_minute_hold or held_s < policy.min_hold_seconds
        or raw.coverage is None or raw.coverage < policy.min_coverage
    ):
        return VerificationDisposition.UNKNOWN, "INSUFFICIENT_HOLD_OR_COVERAGE"
    return disposition, gap


class RecoveryVerificationService:
    """Coordinates independent recovery verification and persists audited outcomes."""

    def __init__(
        self,
        command_service: PlatformIncidentCommand,
        verify_recovery: VerifyRecoveryFn | None = None,
        *,
        default_hold_policy: HoldPolicy | None = None,
    ) -> None:
        self.command_service = command_service
        self.verify_recovery = verify_recovery if verify_recovery is not None else discover_verify_recovery_fn()
        self.default_hold_policy = default_hold_policy or HoldPolicy()

    def evaluate(
        self,
        receipt: EffectReceipt,
        sync_observation: SyncObservation | None,
        post_effect_sli: tuple[SliEvaluation, ...],
        *,
        hold_policy: HoldPolicy | None = None,
        extra_policy: dict[str, Any] | None = None,
    ) -> Verification:
        policy = hold_policy or self.default_hold_policy
        sync_ref = (
            f"{sync_observation.target}@{sync_observation.applied_sha or sync_observation.desired_sha}"
            if sync_observation is not None else None
        )

        # Fail closed when authoritative VerifyRecoveryFn is unavailable.
        if self.verify_recovery is None:
            return Verification(
                id=f"ver-{uuid4()}",
                action_ref=receipt.effect_key,
                cause_removed=None,
                symptom_resolved=None,
                hold_start=None,
                hold_end=None,
                coverage=None,
                sli_refs=tuple(s.id for s in post_effect_sli),
                disposition=VerificationDisposition.UNKNOWN,
                sync_ref=sync_ref,
                remaining_gap="VERIFIER_UNAVAILABLE",
            )

        merged_policy = {
            "min_intervals": policy.min_intervals,
            "min_hold_seconds": policy.min_hold_seconds,
            "min_coverage": policy.min_coverage,
            "require_sync": policy.require_sync,
            "policy_version": policy.policy_version,
            **(extra_policy or {}),
        }
        merged_policy["min_hold_intervals"] = max(
            3, int(merged_policy.get("min_hold_intervals", policy.min_intervals)),
        )
        raw = self.verify_recovery(receipt, sync_observation, post_effect_sli, merged_policy)

        disposition = raw.disposition
        gap = raw.remaining_gap

        # Independent deployment synchronization gate (Git merge != deployment sync).
        if sync_observation is not None and sync_observation.synced is False:
            if disposition is VerificationDisposition.PASS:
                disposition = VerificationDisposition.HOLD
            gap = gap or "DEPLOYMENT_SYNC_PENDING"
        elif policy.require_sync and (sync_observation is None or sync_observation.synced is not True):
            if disposition is VerificationDisposition.PASS:
                disposition = VerificationDisposition.HOLD
            gap = gap or "DEPLOYMENT_SYNC_UNCONFIRMED"

        disposition, gap = enforce_sample_hold(
            replace(raw, disposition=disposition, remaining_gap=gap), post_effect_sli, policy,
        )

        return Verification(
            id=raw.id or f"ver-{uuid4()}",
            action_ref=receipt.effect_key,
            cause_removed=raw.cause_removed,
            symptom_resolved=raw.symptom_resolved,
            hold_start=raw.hold_start,
            hold_end=raw.hold_end,
            coverage=raw.coverage,
            sli_refs=raw.sli_refs,
            disposition=disposition,
            sync_ref=raw.sync_ref or sync_ref,
            remaining_gap=gap,
        )

    def verify_and_record(
        self,
        incident_id: str,
        run_id: str | None,
        actor: Actor,
        receipt: EffectReceipt,
        sync_observation: SyncObservation | None,
        post_effect_sli: tuple[SliEvaluation, ...],
        *,
        expected_version: int | None,
        idempotency_key: str,
        hold_policy: HoldPolicy | None = None,
        extra_policy: dict[str, Any] | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> tuple[Verification, Outcome]:
        policy = hold_policy or self.default_hold_policy
        verification = self.evaluate(
            receipt, sync_observation, post_effect_sli,
            hold_policy=policy, extra_policy=extra_policy,
        )
        if provenance is None:
            verification = replace(
                verification, disposition=VerificationDisposition.UNKNOWN,
                remaining_gap="POST_FIX_PROVENANCE_UNAVAILABLE",
            )
        deployment_synced = sync_observation.synced if sync_observation is not None else None
        cmd = CommandRequest(
            command_type="record_verification",
            incident_id=incident_id,
            run_id=run_id,
            payload={
                "verification": verification_to_dict(verification),
                "deployment_synced": deployment_synced,
                "policy_version": policy.policy_version,
                "provenance": provenance or {},
            },
        )
        outcome = self.command_service.handle(cmd, actor, expected_version, idempotency_key)
        return verification, outcome
