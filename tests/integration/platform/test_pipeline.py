"""Durable pipeline progress, simulation labels, failures and retry safety."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.api.app import create_app
from backend.application.intake import ReplayIntake, project_incident
from backend.application.pipeline import PipelineComponents, PipelineOrchestrator
from backend.contracts import (
    ActionOperation,
    Actor,
    ActorRole,
    ApprovalState,
    Attribution,
    AttributionDecision,
    AutonomyLevel,
    CandidateSet,
    ClockMode,
    DataQuality,
    EventType,
    EvidenceBundle,
    EvidenceGap,
    EvidenceKind,
    EvidenceRef,
    FieldFinding,
    IdempotencyClass,
    ImpactAssessment,
    ImpactSummary,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    PlannedAction,
    Queries,
    RecoveryLadder,
    RecoveryPlan,
    RequestObservation,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
    Severity,
    SliEvaluation,
    SliMethod,
    TimeWindow,
    canonical_payload_digest,
)


@pytest.fixture(scope="session", autouse=True)
def schema():
    _install_schema()


@pytest.fixture
def persisted_run():
    key = f"pipeline-test-{uuid4()}"
    window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
    run = Run(
        id=f"run-{uuid4()}", dataset_ref="corrected/scenario-A.compact.json",
        reading=RunReading.CORRECTED, source_hash="test-source-hash",
        clock_mode=ClockMode.REPLAY, original_window=window, mapped_window=window,
        adapter_profile="fixture-corrected", config_version="pipeline-test-v1",
        status=RunStatus.DEGRADED,
    )
    store = PostgresAuditStore(project_incident)
    _, incident_id, _ = ReplayIntake(store).start(run, key=key, metric_ids=("MET-A1",))
    try:
        yield run, incident_id, store
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key IN (%s, %s)",
                        ("replay-intake", f"pipeline:{incident_id}"))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = %s AND idempotency_key = %s",
                        ("replay-intake", key))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = %s",
                        (f"pipeline:{incident_id}",))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))


def queries() -> Queries:
    return Queries(InMemoryMetricsQuery(), InMemoryLogQuery(), InMemoryTraceQuery(),
                   InMemoryChangeEvent())


def observation(run: Run) -> tuple[RequestObservation, ...]:
    return (RequestObservation(
        id="REQ-00001", run_id=run.id, source_ref="fixture:REQ-00001",
        offset_s=0, observed_at=run.original_window.start, service="payments-api",
        route="/v1/payments/charge", status_code=503, latency_ms=5.0,
    ),)


def test_simulated_four_stages_persist_without_actual_findings(persisted_run):
    run, incident_id, store = persisted_run

    def normalize(rows, window, context):
        assert rows[0]["timestamp"] == 0 and context.run_id == run.id
        return observation(run), ()

    def evaluate(items, window, policy, context):
        assert context.run_id == run.id and context.as_of == run.original_window.end
        return SliEvaluation(
            id="sli-sim", scope=context.scope, objective=0.999,
            method=SliMethod.OCCURRENCES, window=window,
            good=0, bad=1, total=1, unit="requests", coverage=1.0,
            quality=DataQuality.PROJECTED, config_version=context.config_version,
        )

    def correlate(anomaly, sources, context):
        assert anomaly.run_id == run.id and sources is not None
        return EvidenceBundle(
            id="bundle-sim", run_id=context.run_id, window=anomaly.window,
            missing=(EvidenceGap("LOG_GAP", "logs", "simulated", False),),
        )

    def attribute(bundle, changes, precedents, context):
        assert bundle.run_id == context.run_id
        return Attribution(
            id="attr-sim", decision=AttributionDecision.PROPOSED,
            ranked_candidates=CandidateSet((), "test", "simulated"),
            findings=(), reason="simulation only",
        )

    pipeline = PipelineOrchestrator(store, PipelineComponents(
        queries=queries(), normalize_requests=normalize,
        evaluate_sli=evaluate, correlate=correlate,
        attribute=attribute,
    ))
    progress = pipeline.run(run, incident_id, source_rows=({"timestamp": 0},))
    assert [item["status"] for item in progress["stages"]] == [
        "complete", "simulated", "simulated", "simulated", "stopped",
        "blocked", "blocked", "blocked",
    ]
    assert progress["stages"][2]["gaps"] == ["LOG_GAP"]
    assert progress["termination_reason"] == "EVIDENCE_INSUFFICIENT"
    assert progress["remediation_enabled"] is False
    events = store.read(incident_id)
    assert len(events) == 7
    assert [event.stream_version for event in events] == list(range(1, 8))
    assert next(event for event in events if event.payload.get("stage") == "impact").payload["reason"] == "EVIDENCE_INSUFFICIENT"
    assert all(event.event_type.value not in ("cause_attributed", "action_executed")
               for event in events)
    assert all(event.payload.get("simulated") is True for event in events[2:])
    assert events[1].occurred_at == "2026-12-02T20:05:00Z"
    assert pipeline.run(run, incident_id, source_rows=({"timestamp": 0},)) == progress
    assert len(store.read(incident_id)) == 7


@pytest.mark.parametrize("planner_available", (True, False))
def test_injected_impact_and_plan_persist_canonical_pending_proposal(
    persisted_run, planner_available,
):
    run, incident_id, store = persisted_run
    evidence_id = f"evidence-{run.id}"

    def evaluate(items, window, policy, context):
        return SliEvaluation("sli-measured", context.scope, 0.999, SliMethod.OCCURRENCES,
                             window, 0, 1, 1, "requests", 1.0, DataQuality.MEASURED,
                             context.config_version)

    def correlate(anomaly, sources, context):
        return EvidenceBundle(
            id="bundle-measured", run_id=run.id, window=run.original_window,
            evidence=(EvidenceRef(evidence_id, run.id, EvidenceKind.METRIC,
                                  "payments-api", "fixture:MET-A1", canonical_payload_digest({"id": evidence_id}), "test",
                                  DataQuality.MEASURED),),
            affected_routes=("/v1/payments/charge",),
        )

    def attribute(bundle, changes, precedents, context):
        return Attribution("attr-measured", AttributionDecision.CONFIRMED,
                           CandidateSet((), "test", "measured"),
                           (FieldFinding("payments-api", "config", "old", "new", "change-1",
                                         (evidence_id,)),), "confirmed")

    def measure(routes, items, sli, context):
        assert routes == ("/v1/payments/charge",) and sli.id == "sli-measured"
        return ImpactAssessment(Severity.SEV_2, "failed requests",
                                ImpactSummary("one failure", "route impact", 1, 1), routes)

    def plan(attribution, impact, policy, snapshot, candidate_actions=()):
        assert snapshot.incident_id == incident_id and impact.severity is Severity.SEV_2
        action = PlannedAction("action-1", RecoveryLadder.ESCALATE,
                               ActionOperation.REQUEST_REVIEW, "payments-api", {},
                               IdempotencyClass.IDEMPOTENT, True, "none", "one route",
                               "human review", "approval required", True,
                               (evidence_id,), "action-digest")
        return RecoveryPlan("plan-1", 3, incident_id, (action,), "test",
                            "policy-v1", ApprovalState.PENDING)

    snapshot = SafetySnapshot(incident_id, 1, "payments-api", None, None,
                              Actor("operator", ActorRole.SRE_ON_CALL), AutonomyLevel.L0,
                              True, 1, "policy-v1", run.original_window.end)
    pipeline = PipelineOrchestrator(store, PipelineComponents(
        queries=queries(), mode="integrated", evaluate_sli=evaluate,
        correlate=correlate, attribute=attribute, measure_impact=measure,
        plan_recovery=plan if planner_available else None,
    ))
    result = pipeline.run(run, incident_id, observation(run), safety_snapshot=snapshot)
    assert result["stages"][4]["status"] == ("complete" if planner_available else "stopped")
    events = store.read(incident_id)
    severity = next(event for event in events if event.event_type is EventType.SEVERITY_CHANGED)
    assert severity.payload["severity"] == "SEV-2"
    assert severity.evidence_refs == (evidence_id,)
    if planner_available:
        proposal = next(event for event in events if event.event_type is EventType.PLAN_PROPOSED)
        assert proposal.payload["plan_version"] == 3
        assert proposal.payload["actions"][0]["digest"] == "action-digest"
        assert proposal.payload["action_digest"]
        assert proposal.evidence_refs == (evidence_id,)
        assert proposal.payload["human_approved"] is False
        assert proposal.payload["external_execution"] is False
    else:
        assert result["termination_reason"] == "RECOVERY_PLANNER_UNAVAILABLE"
        assert not any(event.event_type is EventType.PLAN_PROPOSED for event in events)
    assert store.load_projection(incident_id).severity is Severity.SEV_2
    assert store.load_projection(incident_id).impact.users_failed_requests == 1
    assert pipeline.run(run, incident_id, observation(run), safety_snapshot=snapshot) == result
    assert len(store.read(incident_id)) == len(events)


def test_missing_impact_and_planner_are_explicit(persisted_run):
    run, incident_id, store = persisted_run

    def evaluate(items, window, policy, context):
        return SliEvaluation("sli-measured", context.scope, 0.999, SliMethod.OCCURRENCES,
                             window, 0, 1, 1, "requests", 1.0, DataQuality.MEASURED,
                             context.config_version)

    def correlate(anomaly, sources, context):
        return EvidenceBundle(
            id="bundle-measured", run_id=run.id, window=run.original_window,
            evidence=(EvidenceRef(f"evidence-{run.id}", run.id, EvidenceKind.METRIC,
                                  "payments-api", "fixture:MET-A1", canonical_payload_digest({"run": run.id}), "test",
                                  DataQuality.MEASURED),),
            affected_routes=("/v1/payments/charge",),
        )

    def attribute(bundle, changes, precedents, context):
        return Attribution("attr-measured", AttributionDecision.CONFIRMED,
                           CandidateSet((), "test", "measured"),
                           (FieldFinding("payments-api", "config", "old", "new", "change-1",
                                         (f"evidence-{run.id}",)),), "confirmed")

    pipeline = PipelineOrchestrator(store, PipelineComponents(
        queries=queries(), mode="integrated", evaluate_sli=evaluate,
        correlate=correlate, attribute=attribute,
    ))
    result = pipeline.run(run, incident_id, observation(run))
    assert result["termination_reason"] == "IMPACT_ENGINE_UNAVAILABLE"
    assert any(event.payload.get("reason") == "IMPACT_ENGINE_UNAVAILABLE"
               for event in store.read(incident_id))
    assert not any(event.event_type in (EventType.SEVERITY_CHANGED, EventType.PLAN_PROPOSED)
                   for event in store.read(incident_id))


def test_stage_exception_records_type_and_blocks_later_stages(persisted_run):
    run, incident_id, store = persisted_run

    def fail(items, window, policy, context):
        raise RuntimeError("private diagnostic must not be persisted")

    pipeline = PipelineOrchestrator(store, PipelineComponents(
        queries=queries(), evaluate_sli=fail,
    ))
    progress = pipeline.run(run, incident_id, observation(run))
    assert progress["stages"][1]["status"] == "failed"
    assert progress["termination_reason"] == "STAGE_ERROR:RuntimeError"
    assert progress["stages"][2]["status"] == "blocked"
    assert "private diagnostic" not in str([event.payload for event in store.read(incident_id)])
    assert pipeline.run(run, incident_id, observation(run)) == progress
    assert len(store.read(incident_id)) == 3


def test_profile_selection_is_explicit_and_fails_closed(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "custom")
    app = create_app({"custom": PipelineComponents(queries=queries())})
    assert app.state.pipeline_profile == "custom"
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "missing")
    with pytest.raises(ValueError, match="Unknown pipeline profile"):
        create_app({"custom": PipelineComponents(queries=queries())})


def test_concurrent_retry_creates_one_event_per_stage(persisted_run):
    run, incident_id, store = persisted_run

    def process():
        return PipelineOrchestrator(store, PipelineComponents(queries=queries())).run(
            run, incident_id,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: process(), range(2)))
    assert results[0]["termination_reason"] == "NORMALIZED_REQUESTS_UNAVAILABLE"
    assert results[1]["termination_reason"] == "NORMALIZED_REQUESTS_UNAVAILABLE"
    assert [event.stream_version for event in store.read(incident_id)] == [1, 2, 3]
