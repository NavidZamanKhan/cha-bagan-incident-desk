"""Durable pipeline progress, simulation labels, failures and retry safety."""

from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.api.app import create_app
from backend.application.intake import ReplayIntake, project_incident
from backend.application.pipeline import PipelineComponents, PipelineOrchestrator
from backend.contracts import (
    Attribution,
    AttributionDecision,
    CandidateSet,
    ClockMode,
    DataQuality,
    EvidenceBundle,
    EvidenceGap,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    Queries,
    RequestObservation,
    Run,
    RunReading,
    RunStatus,
    SliEvaluation,
    SliMethod,
    TimeWindow,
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
    assert progress["termination_reason"] == "AUTHORIZATION_NOT_IMPLEMENTED"
    assert progress["remediation_enabled"] is False
    events = store.read(incident_id)
    assert len(events) == 6
    assert [event.stream_version for event in events] == list(range(1, 7))
    assert all(event.event_type.value not in ("cause_attributed", "action_executed")
               for event in events)
    assert all(event.payload.get("simulated") is True for event in events[2:])
    assert events[1].occurred_at == "2026-12-02T20:05:00Z"
    assert pipeline.run(run, incident_id, source_rows=({"timestamp": 0},)) == progress
    assert len(store.read(incident_id)) == 6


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
