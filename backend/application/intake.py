"""Provisional replay intake through the approved AuditStore port."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from backend.adapters.telemetry.runtime import current_correlation_id, current_trace_id
from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    ClockMode,
    CommandReservation,
    EventEnvelope,
    EventType,
    HumanDecisionState,
    IdempotencyConflictError,
    IncidentView,
    LifecycleState,
    ProcessingStatus,
    Run,
    RunReading,
    RunStatus,
    Scope,
    Severity,
    TimeWindow,
    Verification,
    VerificationDisposition,
    canonical_payload_digest,
)


def project_incident(events: tuple[EventEnvelope, ...]) -> IncidentView:
    """Rebuild the currently supported provisional view solely from events."""
    first = events[0]
    lifecycle = LifecycleState.DETECTED
    decision = HumanDecisionState.PENDING
    verification: Verification | None = None
    for event in events[1:]:
        if "lifecycle" in event.payload:
            lifecycle = LifecycleState(event.payload["lifecycle"])
        if event.event_type is EventType.INCIDENT_REOPENED:
            verification = None
        elif isinstance(event.payload.get("verification"), dict):
            v = event.payload["verification"]
            verification = Verification(
                id=str(v["id"]),
                action_ref=str(v.get("action_ref", "")),
                cause_removed=v.get("cause_removed"),
                symptom_resolved=v.get("symptom_resolved"),
                hold_start=v.get("hold_start"),
                hold_end=v.get("hold_end"),
                coverage=float(v["coverage"]) if v.get("coverage") is not None else None,
                sli_refs=tuple(v.get("sli_refs") or ()),
                disposition=VerificationDisposition(str(v.get("disposition", "unknown")).lower()),
                sync_ref=v.get("sync_ref"),
                remaining_gap=v.get("remaining_gap"),
            )
        if event.event_type is EventType.APPROVAL_DECIDED:
            kind = event.payload.get("decision")
            if kind == "approve":
                decision = HumanDecisionState.CONFIRMED
            elif kind == "reject":
                decision = HumanDecisionState.REJECTED
            elif kind == "edit":
                decision = HumanDecisionState.EDITED
        elif event.event_type is EventType.PLAN_EDITED:
            decision = HumanDecisionState.EDITED
        elif event.event_type is EventType.ATTRIBUTION_CORRECTED:
            decision = HumanDecisionState.TAKEN_OVER
    return IncidentView(
        incident_id=first.stream_id,
        run_id=first.run_id,
        as_of=events[-1].recorded_at,
        version=events[-1].stream_version,
        lifecycle=lifecycle,
        processing=ProcessingStatus.DEGRADED,
        decision=decision,
        severity=Severity.UNATTRIBUTED,
        severity_reason="Provisional intake; signal evaluation has not run",
        scope=Scope(environment="fixture-replay", service=first.payload.get("service")),
        impact=None,
        verification=verification,
        gaps=("SIGNAL_ENGINE_PENDING", "INVESTIGATION_ENGINE_PENDING"),
        degraded_sources=("contract-doubles",),
        allowed_actions=(),
    )


class ReplayIntake:
    def __init__(self, store: AuditStore) -> None:
        self.store = store

    def start(self, run: Run, *, key: str, metric_ids: tuple[str, ...]) -> tuple[Run, str, bool]:
        digest = canonical_payload_digest({
            "dataset_ref": run.dataset_ref,
            "reading": run.reading.value,
            "source_hash": run.source_hash,
        })
        previous = self.store.lookup_command("replay-intake", key)
        if previous is not None:
            if previous.payload_digest != digest:
                raise IdempotencyConflictError("Idempotency key belongs to a different replay request")
            incident_id = previous.outcome_payload["incident_id"]
            event = self.store.read(incident_id)[0]
            return run_from_event(event), incident_id, True

        incident_id = f"inc-{run.id}"
        now = datetime.now(UTC).isoformat()
        event = EventEnvelope(
            event_id=f"evt-{uuid4()}", stream_id=incident_id, stream_version=1,
            event_type=EventType.INCIDENT_DETECTED, schema_version=1,
            occurred_at=now, recorded_at=now,
            actor=Actor(subject="replay-intake", role=ActorRole.SYSTEM),
            entity_id=incident_id, correlation_id=current_correlation_id() or run.id,
            run_id=run.id,
            evidence_refs=tuple(f"ev-{run.id}-metric-{item}" for item in metric_ids),
            payload={"run": {
                "id": run.id, "dataset_ref": run.dataset_ref, "reading": run.reading.value,
                "source_hash": run.source_hash, "clock_mode": run.clock_mode.value,
                "original_window": vars(run.original_window), "mapped_window": vars(run.mapped_window),
                "adapter_profile": run.adapter_profile, "config_version": run.config_version,
                "status": run.status.value, "seed": run.seed,
            }, "provenance": "fixture", "provisional": True,
                "trace_id": current_trace_id()},
        )
        reservation = CommandReservation(
            scope_key="replay-intake", idempotency_key=key, payload_digest=digest,
            command_id=f"cmd-{uuid4()}", status="applied",
            outcome_payload={"incident_id": incident_id},
        )
        receipt = self.store.commit(incident_id, 0, (event,), (reservation,))
        if receipt.stream_id != incident_id:
            event = self.store.read(receipt.stream_id)[0]
            return run_from_event(event), receipt.stream_id, True
        return run, incident_id, False


def run_from_event(event: EventEnvelope) -> Run:
    value = event.payload["run"]
    return Run(
        id=value["id"], dataset_ref=value["dataset_ref"],
        reading=RunReading(value["reading"]), source_hash=value["source_hash"],
        clock_mode=ClockMode(value["clock_mode"]),
        original_window=TimeWindow(**value["original_window"]),
        mapped_window=TimeWindow(**value["mapped_window"]),
        adapter_profile=value["adapter_profile"], config_version=value["config_version"],
        status=RunStatus(value["status"]), seed=value["seed"],
    )
