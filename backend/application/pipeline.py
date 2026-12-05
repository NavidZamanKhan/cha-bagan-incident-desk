"""Bounded, event-backed eight-stage replay orchestration."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Literal
from uuid import uuid4

from backend.adapters.telemetry.runtime import current_correlation_id, current_trace_id, observed
from backend.application.learning import LearningService, select_review
from backend.contracts import (
    Actor,
    ActorRole,
    Anomaly,
    ApprovalState,
    AttributeFn,
    Attribution,
    AttributionDecision,
    AuditStore,
    ChangeRecord,
    CommandReservation,
    CorrelateFn,
    DataQuality,
    EvaluateSliFn,
    EventEnvelope,
    EventType,
    EvidenceBundle,
    EvidenceKind,
    ImpactAssessment,
    MeasureImpactFn,
    NormalizeRequestsFn,
    PlanRecoveryFn,
    Precedents,
    Queries,
    RecoveryPlan,
    RequestObservation,
    Run,
    RunContext,
    SafetySnapshot,
    SimulationClock,
    SliEvaluation,
    StaleVersionError,
    SystemClock,
    canonical_payload_digest,
)
from backend.intelligence.agent.learning import check_evidence_path
from backend.intelligence.evidence.correlator import ALL_CHANGE_SOURCES
from backend.intelligence.evidence.target_normalizer import build_change_window

STAGES = ("collect", "observe", "correlate", "attribute", "decide", "remediate", "verify", "learn")


@dataclass(frozen=True)
class PipelineComponents:
    """Injected approved callables; mode controls whether outputs are authoritative."""

    queries: Queries
    mode: Literal["simulated", "integrated"] = "simulated"
    normalize_requests: NormalizeRequestsFn | None = None
    evaluate_sli: EvaluateSliFn | None = None
    correlate: CorrelateFn | None = None
    attribute: AttributeFn | None = None
    measure_impact: MeasureImpactFn | None = None
    plan_recovery: PlanRecoveryFn | None = None


def pipeline_progress(events: tuple[EventEnvelope, ...]) -> dict:
    latest: dict[str, dict] = {}
    for event in events:
        payload = event.payload
        stage = payload.get("stage")
        if stage in STAGES:
            latest[stage] = {
                "stage": stage,
                "status": payload["stage_status"],
                "source": payload["source"],
                "reason": payload.get("reason"),
                "gaps": payload.get("gaps", []),
                "event_id": event.event_id,
            }
    items = []
    blocked = False
    for stage in STAGES:
        item = latest.get(stage)
        if item is None:
            item = {"stage": stage, "status": "blocked" if blocked else "pending",
                    "source": None, "reason": None, "gaps": [], "event_id": None}
        items.append(item)
        if item["status"] in ("stopped", "failed"):
            blocked = True
    terminal = next((item["reason"] for item in reversed(items)
                     if item["status"] in ("stopped", "failed")), None)
    return {"stages": items, "termination_reason": terminal,
            "remediation_enabled": False}


def _serialize_sli(sli: SliEvaluation) -> dict[str, Any]:
    return {
        "id": sli.id,
        "scope": {
            "environment": sli.scope.environment,
            "service": sli.scope.service,
            "route": sli.scope.route,
            "merchant": sli.scope.merchant,
            "pod": sli.scope.pod,
            "reporter": sli.scope.reporter,
            "cluster": sli.scope.cluster,
            "subset": sli.scope.subset,
        },
        "objective": sli.objective,
        "method": sli.method.value,
        "window": {
            "start": sli.window.start,
            "end": sli.window.end,
            "step_s": sli.window.step_s,
        },
        "good": sli.good,
        "bad": sli.bad,
        "total": sli.total,
        "unit": sli.unit,
        "coverage": sli.coverage,
        "quality": sli.quality.value,
        "config_version": sli.config_version,
        "exclusions": [
            {
                "rule": ex.rule,
                "removed_total": ex.removed_total,
                "removed_bad": ex.removed_bad,
            }
            for ex in sli.exclusions
        ],
        "counterfactuals": [
            {
                "label": cf.label,
                "good": cf.good,
                "bad": cf.bad,
                "total": cf.total,
                "rate": cf.rate,
            }
            for cf in sli.counterfactuals
        ],
        "tiers": [
            {
                "tier_name": t.tier_name,
                "short_window_s": t.short_window_s,
                "long_window_s": t.long_window_s,
                "good_short": t.good_short,
                "bad_short": t.bad_short,
                "total_short": t.total_short,
                "burn_short": t.burn_short,
                "good_long": t.good_long,
                "bad_long": t.bad_long,
                "total_long": t.total_long,
                "burn_long": t.burn_long,
                "threshold": t.threshold,
                "page_decision": t.page_decision,
                "action": t.action,
            }
            for t in sli.tiers
        ],
        "budget": (
            {
                "horizon_s": sli.budget.horizon_s,
                "allowance": sli.budget.allowance,
                "spent": sli.budget.spent,
                "remaining": sli.budget.remaining,
                "basis": sli.budget.basis.value,
            }
            if sli.budget is not None
            else None
        ),
    }


class PipelineOrchestrator:
    def __init__(
        self,
        store: AuditStore,
        components: PipelineComponents,
        *,
        slo_policy: dict[str, Any] | None = None,
        learning: LearningService | None = None,
    ) -> None:
        self.store = store
        self.components = components
        self.slo_policy = dict(slo_policy or {})
        self.wall_clock = SystemClock()
        self._event_time: str | None = None
        self.last_sli: SliEvaluation | None = None
        self.learning = learning

    def _record(
        self, incident_id: str, run: Run, stage: str, event_type: EventType,
        status: str, *, reason: str | None = None, gaps: tuple[str, ...] = (),
        evidence_refs: tuple[str, ...] = (),
        source: str | None = None,
        summary: dict | None = None,
        details: dict | None = None,
        correlation: tuple[EvidenceBundle, RunContext] | None = None,
    ) -> None:
        scope = f"pipeline:{incident_id}"
        key = f"{run.config_version}:{self.components.mode}:{stage}"
        if self.store.lookup_command(scope, key) is not None:
            return
        digest = canonical_payload_digest({"stage": stage, "mode": self.components.mode,
                                           "config_version": run.config_version})
        for _ in range(3):
            events = self.store.read(incident_id)
            version = events[-1].stream_version
            now = self.wall_clock.now_utc()
            stage_source = source or self.components.mode
            event_id = f"evt-{uuid4()}"
            review = None
            if self.learning is not None and correlation is not None and stage_source == "integrated":
                bundle, context = correlation
                if context.scope.route is None and len(bundle.affected_routes) == 1:
                    context = replace(context, scope=replace(context.scope, route=bundle.affected_routes[0]))
                review = select_review(bundle, context, self.learning.precedents(events[0], context.scope),
                                       bundle_event_id=event_id)
            payload = {"stage": stage, "stage_status": status,
                       "source": stage_source, "simulated": stage_source == "simulated",
                       "reason": reason, "gaps": list(gaps), "summary": summary or {},
                       "trace_id": current_trace_id(), **(details or {})}
            if review is not None:
                payload["learning_review"] = review
            event = EventEnvelope(
                event_id=event_id, stream_id=incident_id,
                stream_version=version + 1, event_type=event_type, schema_version=1,
                occurred_at=self._event_time or now, recorded_at=now,
                actor=Actor(subject="pipeline", role=ActorRole.SYSTEM),
                entity_id=incident_id, correlation_id=current_correlation_id() or run.id,
                run_id=run.id,
                payload=payload,
                evidence_refs=evidence_refs if stage_source != "simulated" else (),
            )
            reservation = CommandReservation(
                scope_key=scope, idempotency_key=key, payload_digest=digest,
                command_id=f"cmd-{uuid4()}", status="applied",
                outcome_payload={"event_id": event.event_id},
            )
            next_events = (event,)
            if review is not None and review["correction_ref"] is not None:
                selected = next(option for option in review["options"]
                                if option["ref"] == review["selected_ref"])
                reuse = replace(
                    event, event_id=f"evt-{uuid4()}", stream_version=version + 2,
                    event_type=EventType.CORRECTION_REUSED, causation_id=event_id,
                    payload={"correction_ref": review["correction_ref"],
                             "baseline_ref": review["baseline_ref"], "selected_ref": selected["ref"],
                             "question": selected["question"]},
                    evidence_refs=tuple(selected["evidence_refs"]),
                )
                next_events += (reuse,)
            try:
                self.store.commit(incident_id, version, next_events, (reservation,))
                return
            except StaleVersionError:
                continue
        raise StaleVersionError(f"Could not append {stage} after concurrent updates")

    @observed("pipeline")
    def run(
        self, run: Run, incident_id: str,
        observations: tuple[RequestObservation, ...] | None = None,
        changes: tuple[ChangeRecord, ...] = (),
        source_rows: tuple[dict[str, Any], ...] | None = None,
        safety_snapshot: SafetySnapshot | None = None,
    ) -> dict:
        intake = self.store.read(incident_id)
        if not intake or intake[0].run_id != run.id:
            raise ValueError("Run and incident do not match persisted intake")
        if any(
            event.payload.get("source") == self.components.mode
            and event.payload.get("stage_status") in ("stopped", "failed")
            for event in intake
        ):
            return pipeline_progress(intake)
        sim_clock = SimulationClock(event_start=run.original_window.end)
        scope = self.store.load_projection(incident_id).scope
        context = RunContext(
            run_id=run.id, scope=scope,
            as_of=run.original_window.end,
            config_version=run.config_version, adapter_profile=run.adapter_profile,
            correlation_id=current_correlation_id() or run.id,
        )
        self._event_time = sim_clock.event_now(context)
        if not intake[0].evidence_refs:
            self._record(incident_id, run, "collect", EventType.STAGE_STOPPED, "stopped",
                         reason="NO_FIXTURE_EVIDENCE", gaps=("NO_FIXTURE_EVIDENCE",),
                         source="fixture")
            return pipeline_progress(self.store.read(incident_id))
        normalization_gaps: tuple[str, ...] = ()
        if observations is None and source_rows is not None and self.components.normalize_requests:
            try:
                observations, normalization_gaps = self.components.normalize_requests(
                    source_rows, run.original_window, context,
                )
                if not all(isinstance(item, RequestObservation) and item.run_id == run.id
                           for item in observations):
                    raise TypeError("Normalizer returned incompatible observations")
            except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
                self._record(incident_id, run, "collect", EventType.STAGE_STOPPED, "failed",
                             reason=f"STAGE_ERROR:{type(exc).__name__}",
                             gaps=("STAGE_ERROR",), source="fixture")
                return pipeline_progress(self.store.read(incident_id))
        self._record(incident_id, run, "collect", EventType.EVIDENCE_LINKED, "complete",
                     evidence_refs=intake[0].evidence_refs, source="fixture",
                     gaps=normalization_gaps,
                     summary={"evidence_count": len(intake[0].evidence_refs),
                              "normalized_count": len(observations) if observations else 0,
                              "normalization_source": self.components.mode if source_rows else None})
        if observations is None or self.components.evaluate_sli is None:
            reason = ("NORMALIZED_REQUESTS_UNAVAILABLE" if observations is None
                      else "SIGNAL_ENGINE_UNAVAILABLE")
            self._record(incident_id, run, "observe", EventType.STAGE_STOPPED,
                         "stopped", reason=reason, gaps=(reason,))
            return pipeline_progress(self.store.read(incident_id))
        try:
            sli: SliEvaluation = self.components.evaluate_sli(
                observations, run.original_window, self.slo_policy, context,
            )
            if not isinstance(sli, SliEvaluation):
                raise TypeError("Observe returned non-SliEvaluation object")
        except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
            self._record(incident_id, run, "observe", EventType.STAGE_STOPPED, "failed",
                         reason=f"STAGE_ERROR:{type(exc).__name__}", gaps=("STAGE_ERROR",))
            return pipeline_progress(self.store.read(incident_id))
        if sli.quality is DataQuality.UNAVAILABLE:
            self._record(incident_id, run, "observe", EventType.STAGE_STOPPED,
                         "stopped", reason="SLI_UNAVAILABLE", gaps=("SLI_UNAVAILABLE",))
            return pipeline_progress(self.store.read(incident_id))
        if sli.total is None or sli.bad is None:
            self._record(incident_id, run, "observe", EventType.STAGE_STOPPED, "failed",
                         reason="STAGE_ERROR:ValueError", gaps=("STAGE_ERROR",))
            return pipeline_progress(self.store.read(incident_id))
        simulated_output = (
            self.components.mode == "simulated" or sli.quality is not DataQuality.MEASURED
        )
        if not simulated_output:
            self.last_sli = sli
        self._record(incident_id, run, "observe", EventType.INDICATOR_COMPUTED,
                     "simulated" if simulated_output else "complete",
                     source="simulated" if simulated_output else "integrated",
                     summary={"sli_id": sli.id, "good": sli.good, "bad": sli.bad,
                              "total": sli.total, "coverage": sli.coverage,
                              "quality": sli.quality.value,
                              "sli": _serialize_sli(sli)})
        if sli.bad == 0:
            self._record(incident_id, run, "correlate", EventType.STAGE_STOPPED,
                         "stopped", reason="NO_OBSERVED_ANOMALY")
            return pipeline_progress(self.store.read(incident_id))
        if self.components.correlate is None:
            self._record(incident_id, run, "correlate", EventType.STAGE_STOPPED,
                         "stopped", reason="CORRELATOR_UNAVAILABLE",
                         gaps=("CORRELATOR_UNAVAILABLE",))
            return pipeline_progress(self.store.read(incident_id))
        anomaly = Anomaly(
            id=f"anomaly-{run.id}", run_id=run.id, scope=context.scope,
            window=run.original_window, observed_at=context.as_of,
            reason_code="SLI_BAD_REQUESTS", quality=sli.quality,
            sli_evaluation=sli,
        )
        try:
            bundle: EvidenceBundle = self.components.correlate(
                anomaly, self.components.queries, context,
            )
            if (not isinstance(bundle, EvidenceBundle) or bundle.run_id != run.id
                    or any(item.run_id != run.id for item in bundle.evidence)):
                raise ValueError("Correlator returned incompatible evidence")
        except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
            self._record(incident_id, run, "correlate", EventType.STAGE_STOPPED, "failed",
                         reason=f"STAGE_ERROR:{type(exc).__name__}", gaps=("STAGE_ERROR",))
            return pipeline_progress(self.store.read(incident_id))
        change_refs = {item.source_ref for item in bundle.evidence
                       if item.kind in (EvidenceKind.CHANGE, EvidenceKind.CONTROLLER)}
        if not changes and change_refs:
            try:
                change_result = self.components.queries.changes.list(
                    scope, build_change_window(run.original_window, 3600),
                    ALL_CHANGE_SOURCES, context,
                )
                if change_result.value is not None and change_result.value.next_cursor is None:
                    changes = tuple(item for item in change_result.value.items
                                    if item.run_id == run.id and item.source_ref in change_refs)
            except Exception:  # noqa: BLE001 - missing change records must not be invented
                changes = ()
        gaps = tuple(item.code for item in bundle.missing)
        self._record(incident_id, run, "correlate", EventType.EVIDENCE_LINKED,
                     "simulated" if simulated_output else "complete",
                     gaps=gaps, evidence_refs=tuple(item.id for item in bundle.evidence),
                     source="simulated" if simulated_output else "integrated",
                     correlation=(bundle, context),
                     summary={"bundle_id": bundle.id, "evidence_count": len(bundle.evidence)},
                     details={"evidence_provenance": [
                         {"id": item.id, "kind": item.kind.value,
                          "source_ref": item.source_ref, "raw_digest": item.raw_digest,
                          "adapter": item.adapter, "quality": item.quality.value}
                         for item in bundle.evidence
                     ], "evidence_gaps": [
                         {"code": item.code, "source": item.source,
                          "retryable": item.retryable}
                         for item in bundle.missing
                     ], "change_records": [asdict(item) for item in changes],
                     "dependency_graph": asdict(bundle.graph)})
        evidence_refs = tuple(item.id for item in bundle.evidence)
        impact: ImpactAssessment | None = None
        impact_gap: str | None = None
        if simulated_output or not bundle.evidence:
            impact_gap = "EVIDENCE_INSUFFICIENT"
        elif self.components.measure_impact is None:
            impact_gap = "IMPACT_ENGINE_UNAVAILABLE"
        else:
            try:
                impact = self.components.measure_impact(
                    bundle.affected_routes, observations, sli, context,
                )
                if not isinstance(impact, ImpactAssessment):
                    raise TypeError("Impact engine returned incompatible result")
                self._record(
                    incident_id, run, "impact", EventType.SEVERITY_CHANGED, "complete",
                    evidence_refs=evidence_refs,
                    details={"severity": impact.severity.value,
                             "severity_reason": impact.severity_reason,
                             "impact": asdict(impact.impact),
                             "affected_routes": list(impact.affected_routes),
                             "sli_ref": sli.id, "bundle_id": bundle.id},
                )
            except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
                impact_gap = f"STAGE_ERROR:{type(exc).__name__}"
        if impact_gap:
            self._record(incident_id, run, "impact", EventType.STAGE_STOPPED,
                         "stopped", reason=impact_gap, gaps=(impact_gap,))
        if self.components.attribute is None:
            self._record(incident_id, run, "attribute", EventType.STAGE_STOPPED,
                         "stopped", reason="ATTRIBUTOR_UNAVAILABLE",
                         gaps=("ATTRIBUTOR_UNAVAILABLE",))
            return pipeline_progress(self.store.read(incident_id))
        try:
            precedents = (self.learning.precedents(intake[0], scope)
                          if self.learning is not None else Precedents())
            attribution: Attribution = self.components.attribute(
                bundle, changes, precedents, context,
            )
            if not isinstance(attribution, Attribution) or check_evidence_path(bundle, attribution):
                raise TypeError("Attributor returned incompatible result")
        except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
            self._record(incident_id, run, "attribute", EventType.STAGE_STOPPED, "failed",
                         reason=f"STAGE_ERROR:{type(exc).__name__}", gaps=("STAGE_ERROR",))
            return pipeline_progress(self.store.read(incident_id))
        if simulated_output or not bundle.evidence:
            self._record(incident_id, run, "attribute", EventType.STAGE_STOPPED,
                         "simulated" if simulated_output else "stopped",
                         reason="SIMULATION_ONLY" if simulated_output else "EVIDENCE_INSUFFICIENT",
                         gaps=gaps or (() if simulated_output else ("EVIDENCE_INSUFFICIENT",)),
                         source="simulated" if simulated_output else "integrated",
                         summary={"attribution_id": attribution.id,
                                  "decision": attribution.decision.value},
                         details={"attribution": asdict(attribution)}
                         if not simulated_output and attribution.decision is AttributionDecision.ABSTAINED
                         else None)
        elif attribution.decision in (AttributionDecision.PROPOSED, AttributionDecision.CONFIRMED):
            self._record(incident_id, run, "attribute", EventType.CAUSE_ATTRIBUTED, "complete",
                         gaps=gaps,
                         summary={"attribution_id": attribution.id,
                                  "decision": attribution.decision.value},
                         details={"attribution": asdict(attribution),
                                  "provisional_proposal": attribution.decision is AttributionDecision.PROPOSED,
                                  "human_confirmed": attribution.decision is AttributionDecision.CONFIRMED},
                         evidence_refs=tuple(item.id for item in bundle.evidence))
        else:
            self._record(incident_id, run, "attribute", EventType.CAUSE_DECLINED, "complete",
                         reason=attribution.decision.value,
                         summary={"attribution_id": attribution.id,
                                  "decision": attribution.decision.value},
                         details={"attribution": asdict(attribution)})
        plan_gap = "AUTHORIZATION_NOT_IMPLEMENTED"
        if simulated_output or not bundle.evidence:
            plan_gap = "EVIDENCE_INSUFFICIENT"
        elif attribution.decision is AttributionDecision.ABSTAINED:
            plan_gap = "ATTRIBUTION_UNCONFIRMED"
        elif impact is None:
            plan_gap = impact_gap or "IMPACT_ENGINE_UNAVAILABLE"
        elif self.components.plan_recovery is None:
            plan_gap = "RECOVERY_PLANNER_UNAVAILABLE"
        elif safety_snapshot is None or safety_snapshot.incident_id != incident_id:
            plan_gap = "SAFETY_SNAPSHOT_UNAVAILABLE"
        elif any(event.event_type is EventType.PLAN_PROPOSED
                 for event in self.store.read(incident_id)):
            plan_gap = "PLAN_ALREADY_PROPOSED"
        else:
            try:
                plan: RecoveryPlan = self.components.plan_recovery(
                    attribution, impact, self.slo_policy, safety_snapshot,
                )
                if (not isinstance(plan, RecoveryPlan) or plan.incident_id != incident_id
                        or plan.version < 1 or plan.approval_state is not ApprovalState.PENDING
                        or not plan.actions):
                    raise ValueError("Planner returned incompatible or non-pending plan")
                known_refs = set(evidence_refs) | set(intake[0].evidence_refs)
                if any(not action.digest or not set(action.evidence_refs) <= known_refs
                       for action in plan.actions):
                    raise ValueError("Plan action digest or evidence references invalid")
                actions = [asdict(action) for action in plan.actions]
                plan_refs = tuple(dict.fromkeys((*evidence_refs, *(
                    ref for action in plan.actions for ref in action.evidence_refs))))
                self._record(
                    incident_id, run, "decide", EventType.PLAN_PROPOSED, "complete",
                    evidence_refs=plan_refs,
                    details={"plan_id": plan.plan_id, "plan_version": plan.version,
                             "plan": asdict(plan), "actions": actions,
                             "action_digest": canonical_payload_digest(actions),
                             "snapshot_target": safety_snapshot.target,
                             "target_revision": safety_snapshot.target_revision,
                             "attribution_id": attribution.id,
                             "provisional_proposal": True, "human_approved": False,
                             "external_execution": False},
                )
            except Exception as exc:  # noqa: BLE001 - injected stage may raise any exception
                plan_gap = f"STAGE_ERROR:{type(exc).__name__}"
        if plan_gap != "AUTHORIZATION_NOT_IMPLEMENTED":
            self._record(incident_id, run, "decide", EventType.STAGE_STOPPED, "stopped",
                         reason=plan_gap, gaps=(plan_gap,))
        elif not any(event.event_type is EventType.PLAN_PROPOSED
                     for event in self.store.read(incident_id)):
            self._record(incident_id, run, "decide", EventType.STAGE_STOPPED, "stopped",
                         reason=plan_gap)
        return pipeline_progress(self.store.read(incident_id))
