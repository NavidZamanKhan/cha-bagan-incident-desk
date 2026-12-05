"""Provisional replay intake through the approved AuditStore port."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from backend.adapters.telemetry.runtime import current_correlation_id, current_trace_id
from backend.application.corrections import attribution_from_correction, correction_from_event
from backend.contracts import (
    Actor,
    ActorRole,
    Attribution,
    AuditStore,
    BudgetBasis,
    ClockMode,
    CommandReservation,
    ErrorBudget,
    EventEnvelope,
    EventType,
    HumanDecisionState,
    IdempotencyConflictError,
    ImpactSummary,
    IncidentView,
    LifecycleState,
    ProcessingStatus,
    RecoveryPlan,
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

_ATTRIBUTION = TypeAdapter(Attribution)
_RECOVERY_PLAN = TypeAdapter(RecoveryPlan)


def infer_edge_service(fixture: dict[str, Any]) -> str | None:
    """Infer measured user-visible service from fixture observations or context without hardcoding."""
    block = fixture.get("request_observations")
    if isinstance(block, dict):
        cols = block.get("columns") or []
        rows = block.get("rows") or []
        if "service" in cols and rows:
            svc_idx = list(cols).index("service")
            val = rows[0][svc_idx] if len(rows[0]) > svc_idx else None
            if isinstance(val, str) and val.strip():
                return val.strip()
    ctx = fixture.get("context")
    if isinstance(ctx, dict):
        for item in ctx.get("services") or ():
            if isinstance(item, dict) and item.get("edge_path") and item.get("id") != "gateway-edge":
                return str(item["id"])
    return None


def latest_sli_summary(events: tuple[EventEnvelope, ...]) -> dict[str, Any] | None:
    """Return latest integrated `SliEvaluation` payload dict verbatim (`None` preserved)."""
    for event in reversed(events):
        if event.event_type is EventType.INDICATOR_COMPUTED and not event.payload.get("simulated"):
            summary = event.payload.get("summary")
            if isinstance(summary, dict) and isinstance(summary.get("sli"), dict):
                return dict(summary["sli"])
    return None


def project_incident(events: tuple[EventEnvelope, ...]) -> IncidentView:
    """Rebuild the currently supported provisional view solely from events."""
    first = events[0]
    lifecycle = LifecycleState.DETECTED
    decision = HumanDecisionState.PENDING
    verification: Verification | None = None
    sli_refs: tuple[str, ...] = ()
    budget: ErrorBudget | None = None
    sli_integrated = False
    severity = Severity.UNATTRIBUTED
    impact = None
    severity_reason = None
    attribution = None
    plans: tuple[RecoveryPlan, ...] = ()
    for event in events[1:]:
        if (event.event_type in (EventType.CAUSE_ATTRIBUTED, EventType.CAUSE_DECLINED)
                and not event.payload.get("simulated")
                and isinstance(event.payload.get("attribution"), dict)):
            try:
                attribution = _ATTRIBUTION.validate_python(event.payload["attribution"])
            except ValidationError:
                pass
        if (event.event_type is EventType.PLAN_PROPOSED
                and not event.payload.get("simulated")
                and isinstance(event.payload.get("plan"), dict)):
            try:
                plans = (*plans, _RECOVERY_PLAN.validate_python(event.payload["plan"]))
            except ValidationError:
                pass
        if event.event_type is EventType.SEVERITY_CHANGED and not event.payload.get("simulated"):
            severity = Severity(event.payload["severity"])
            severity_reason = str(event.payload["severity_reason"])
            impact = ImpactSummary(**event.payload["impact"])
        if "lifecycle" in event.payload:
            lifecycle = LifecycleState(event.payload["lifecycle"])
        if event.event_type is EventType.INDICATOR_COMPUTED and not event.payload.get("simulated"):
            sli_integrated = True
            summary = event.payload.get("summary") or {}
            if summary.get("sli_id"):
                sli_refs = (str(summary["sli_id"]),)
            sli_dict = summary.get("sli")
            if isinstance(sli_dict, dict) and isinstance(sli_dict.get("budget"), dict):
                b = sli_dict["budget"]
                budget = ErrorBudget(
                    horizon_s=int(b["horizon_s"]),
                    allowance=float(b["allowance"]) if b.get("allowance") is not None else None,
                    spent=float(b["spent"]) if b.get("spent") is not None else None,
                    remaining=float(b["remaining"]) if b.get("remaining") is not None else None,
                    basis=BudgetBasis(str(b["basis"])),
                )
        if event.event_type is EventType.SEVERITY_CHANGED and isinstance(event.payload.get("severity"), str):
            projected_severity = Severity(str(event.payload["severity"]))
            if isinstance(event.payload.get("severity_reason"), str):
                projected_sev_reason = event.payload["severity_reason"]
            imp = event.payload.get("impact")
            if isinstance(imp, dict):
                projected_impact = ImpactSummary(
                    observed=str(imp.get("observed", "")),
                    potential=str(imp.get("potential", "")),
                    users_failed_requests=(
                        int(imp["users_failed_requests"])
                        if imp.get("users_failed_requests") is not None
                        else None
                    ),
                    merchant_count=(
                        int(imp["merchant_count"])
                        if imp.get("merchant_count") is not None
                        else None
                    ),
                    attempts=(
                        int(imp["attempts"])
                        if imp.get("attempts") is not None
                        else None
                    ),
                    amplification=(
                        float(imp["amplification"])
                        if imp.get("amplification") is not None
                        else None
                    ),
                )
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
        elif (event.event_type is EventType.ATTRIBUTION_CORRECTED
              and event.payload.get("learning_only") is not True):
            decision = HumanDecisionState.TAKEN_OVER
            if "after" in event.payload:
                try:
                    attribution = attribution_from_correction(correction_from_event(event))
                except (TypeError, ValueError):
                    # Preserve legacy decision events without asserting a validated attribution.
                    pass
    gaps = tuple(dict.fromkeys((
        *(("INVESTIGATION_ENGINE_PENDING",) if sli_integrated and attribution is None else
          ("SIGNAL_ENGINE_PENDING", "INVESTIGATION_ENGINE_PENDING") if not sli_integrated else ()),
        *(gap for event in events for gap in event.payload.get("gaps", ())
          if isinstance(gap, str)),
    )))
    degraded = () if sli_integrated else ("contract-doubles",)
    sev_reason = (
        "SLI evaluated; causal attribution and impact classification pending"
        if sli_integrated
        else "Provisional intake; signal evaluation has not run"
    )
    env_name = (
        "synthetic-generated"
        if first.payload.get("provenance") == "synthetic_generated"
        else "fixture-replay"
    )
    return IncidentView(
        incident_id=first.stream_id,
        run_id=first.run_id,
        as_of=events[-1].recorded_at,
        version=events[-1].stream_version,
        lifecycle=lifecycle,
        processing=ProcessingStatus.DEGRADED,
        decision=decision,
        severity=severity,
        severity_reason=severity_reason or sev_reason,
        scope=Scope(environment=env_name, service=first.payload.get("service")),
        impact=impact,
        sli_refs=sli_refs,
        attribution=attribution,
        plans=plans,
        verification=verification,
        budget=budget,
        gaps=gaps,
        degraded_sources=degraded,
        allowed_actions=(),
    )


class ReplayIntake:
    def __init__(self, store: AuditStore) -> None:
        self.store = store

    def start(
        self,
        run: Run,
        *,
        key: str,
        metric_ids: tuple[str, ...],
        service: str | None = None,
        provenance: str = "fixture",
        idempotency_payload: dict[str, Any] | None = None,
        synthetic_params: dict[str, Any] | None = None,
    ) -> tuple[Run, str, bool]:
        digest = canonical_payload_digest(
            idempotency_payload
            if idempotency_payload is not None
            else {
                "dataset_ref": run.dataset_ref,
                "reading": run.reading.value,
                "source_hash": run.source_hash,
                "config_version": run.config_version,
            }
        )
        previous = self.store.lookup_command("replay-intake", key)
        if previous is not None:
            if previous.payload_digest != digest:
                raise IdempotencyConflictError("Idempotency key belongs to a different replay request")
            incident_id = previous.outcome_payload["incident_id"]
            event = self.store.read(incident_id)[0]
            return run_from_event(event), incident_id, True

        incident_id = f"inc-{run.id}"
        now = datetime.now(UTC).isoformat()
        intake_payload: dict[str, Any] = {
            "run": {
                "id": run.id, "dataset_ref": run.dataset_ref, "reading": run.reading.value,
                "source_hash": run.source_hash, "clock_mode": run.clock_mode.value,
                "original_window": vars(run.original_window), "mapped_window": vars(run.mapped_window),
                "adapter_profile": run.adapter_profile, "config_version": run.config_version,
                "status": run.status.value, "seed": run.seed,
            },
            "service": service,
            "provenance": provenance,
            "provisional": True,
            "trace_id": current_trace_id(),
        }
        if synthetic_params is not None:
            intake_payload["synthetic_params"] = dict(synthetic_params)
        event = EventEnvelope(
            event_id=f"evt-{uuid4()}", stream_id=incident_id, stream_version=1,
            event_type=EventType.INCIDENT_DETECTED, schema_version=1,
            occurred_at=now, recorded_at=now,
            actor=Actor(subject="replay-intake", role=ActorRole.SYSTEM),
            entity_id=incident_id, correlation_id=current_correlation_id() or run.id,
            run_id=run.id,
            evidence_refs=tuple(f"ev-{run.id}-metric-{item}" for item in metric_ids),
            payload=intake_payload,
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
