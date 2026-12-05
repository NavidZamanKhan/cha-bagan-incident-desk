"""Docker-free unit tests for FixtureBackedQueries, agent proposal gates, and trajectory API."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.application.agent_bridge import (
    AgentRunnerOutput,
    build_deterministic_agent_runner,
    build_fixture_queries,
    build_observation_digest,
)
from backend.application.sli_bridge import build_signals_sli_callables
from backend.contracts import (
    Actor,
    ActorRole,
    ChangeSource,
    CommandRequest,
    DataQuality,
    FilterSpec,
    Queries,
    QuerySpec,
    ReceiptStatus,
    RunContext,
    Scope,
    TimeWindow,
    TraceSpec,
    TrajectoryStep,
)
from backend.intelligence.agent.loop import _read_evidence_refs

_FIXTURE_A = Path(__file__).resolve().parents[2] / "fixtures" / "corrected" / "scenario-A.compact.json"


def test_fixture_backed_queries_preserve_provenance_and_explicit_gaps():
    fixture = json.loads(_FIXTURE_A.read_text(encoding="utf-8"))
    queries = build_fixture_queries(fixture, "corrected/scenario-A.compact.json")
    assert isinstance(queries, Queries)
    window = TimeWindow(fixture["window"]["start"], fixture["window"]["end"])
    ctx = RunContext("run-q-1", Scope(environment="fixture"), window.end, "v0.1", "fixture", "c-1")

    metrics = queries.metrics.range(QuerySpec("http_requests_total", Scope(environment="fixture"), window), ctx)
    assert metrics.gap is None and metrics.value is not None and len(metrics.value.series) >= 1
    assert "fixture:corrected/scenario-A.compact.json#metric_series/" in metrics.value.series[0].labels["source_ref"]
    assert _read_evidence_refs(metrics.value, "run-q-1")
    assert _read_evidence_refs(metrics.value, "another-run") == ()

    missing_m = queries.metrics.range(QuerySpec("nonexistent_metric", Scope(environment="fixture"), window), ctx)
    assert missing_m.value is None and missing_m.gap is not None and missing_m.gap.code == "METRIC_NOT_FOUND"

    logs = queries.logs.search(FilterSpec(Scope(environment="fixture"), query="UO"), window, None, ctx)
    assert logs.gap is None and logs.value is not None and len(logs.value.items) >= 1
    assert "UO" in logs.value.items[0].response_flags
    assert _read_evidence_refs(logs.value, "run-q-1")
    assert _read_evidence_refs(logs.value, "another-run") == ()

    traces = queries.traces.search(TraceSpec(Scope(environment="fixture")), window, ctx)
    assert traces.gap is None and traces.value is not None and len(traces.value) >= 1
    graph = queries.traces.get(traces.value[0], ctx)
    assert graph.gap is None and graph.value is not None and len(graph.value.spans) >= 1
    assert _read_evidence_refs(graph.value, "run-q-1")
    assert _read_evidence_refs(graph.value, "another-run") == ()

    changes = queries.changes.list(Scope(environment="fixture"), window, (ChangeSource.GIT, ChangeSource.GITOPS), ctx)
    assert changes.gap is None and changes.value is not None and len(changes.value.items) >= 1
    assert _read_evidence_refs(changes.value, "run-q-1")
    assert _read_evidence_refs(changes.value, "another-run") == ()
    gitops_receipt = next(r for r in changes.value.receipts if r.source is ChangeSource.GITOPS)
    assert gitops_receipt.ok is False and gitops_receipt.gap_code == "SOURCE_NOT_IN_FIXTURE"


def test_status_500_log_filter_reads_structured_status_only():
    fixture = {"log_lines": [
        {"id": "bad", "message": '{"code":503}', "level": "warn"},
        {"id": "good", "message": '{"status":200,"latency_ms":500}', "level": "info"},
        {"id": "also-bad", "message": '{"status_code":500}', "level": "warn"},
        {"id": "field-bad", "message": "server error", "status_code": 503, "level": "warn"},
        {"id": "text", "message": "500 errors mentioned, no response status", "level": "info"},
    ]}
    queries = build_fixture_queries(fixture, "test-log.json")
    window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
    context = RunContext("run-logs", Scope(environment="fixture"), window.end,
                         "v0.1", "fixture", "corr-logs")
    result = queries.logs.search(FilterSpec(context.scope, query="status>=500"),
                                 window, None, context)
    assert result.value is not None
    assert [item.source_ref.rsplit("/", 1)[-1] for item in result.value.items] == [
        "bad", "also-bad", "field-bad",
    ]


def test_signals_bridge_marks_empty_population_unavailable():
    callables = build_signals_sli_callables()
    assert callables is not None
    window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
    context = RunContext("run-empty", Scope(environment="fixture"), window.end,
                         "v0.1", "fixture", "corr-empty")
    result = callables[1]((), window, {}, context)
    assert result.good is None and result.bad is None and result.total is None
    assert result.quality is DataQuality.UNAVAILABLE


def test_investigate_fails_closed_without_runner_and_blocks_agent_writes(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")

    def trusted_oncall(_request):
        return Actor("sre-oncall-1", ActorRole.SRE_ON_CALL)

    # 1. Fail-closed when no AgentLoop runner is mounted (and 403 when unauthenticated).
    import backend.api.app as app_mod

    monkeypatch.setattr(app_mod, "build_deterministic_agent_runner", lambda: None)
    client_no_auth = TestClient(create_app())
    run_unauth = client_no_auth.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"}).json()
    assert client_no_auth.post(f"/api/v1/incidents/{run_unauth['incident_id']}/investigate").status_code == 403

    client_no_agent = TestClient(
        create_app(actor_provider=trusted_oncall, trusted_subjects=frozenset({"sre-oncall-1"}))
    )
    run = client_no_agent.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"}).json()
    inc_id = run["incident_id"]
    unavail = client_no_agent.post(f"/api/v1/incidents/{inc_id}/investigate")
    assert unavail.status_code == 503
    assert set(unavail.json()) == {"error", "message", "detail"}
    assert unavail.json()["error"] == "SOURCE_UNAVAILABLE"

    # 2. Injected offline runner queries real fixture, proposes plan, records trajectory,
    #    and CANNOT bypass PlatformIncidentCommand to execute WRITE or approval commands.
    agent_write_outcomes: list[ReceiptStatus] = []

    def fake_agent_runner(incident_id, run_ctx, queries, cmd_service, clock, budget, autonomy, kill_active):
        assert kill_active is True
        window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
        m_res = queries.metrics.range(QuerySpec("http_requests_total", Scope(environment="fixture"), window), run_ctx)
        assert m_res.gap is None and m_res.value is not None

        agent_actor = Actor("agent-local", ActorRole.AGENT)
        prop = cmd_service.handle(
            CommandRequest("propose_plan", incident_id, run_ctx.run_id, payload={
                "proposal_id": "prop-1",
                "plan_version": 1,
                "actions": [{"operation": "open_revert_pr", "target": "ledger-service"}],
                "reason": "Revert connection pool limit",
            }),
            agent_actor, None, "proposal:prop-1",
        )
        assert prop.status is ReceiptStatus.APPLIED

        # Agent attempting WRITE / approval / kill MUST be refused with FORBIDDEN!
        for forbidden_cmd in (
            CommandRequest("open_revert_pr", incident_id, run_ctx.run_id, payload={"target": "ledger-service"}),
            CommandRequest("reserve_action", incident_id, run_ctx.run_id, payload={"target": "ledger-service"}),
            CommandRequest("decision", incident_id, run_ctx.run_id,
                           payload={"decision": "approve", "action_digest": "x", "plan_version": 1}),
            CommandRequest("kill", None, None, payload={"enabled": False}),
        ):
            res = cmd_service.handle(forbidden_cmd, agent_actor, 1, f"bad-{forbidden_cmd.command_type}")
            agent_write_outcomes.append(res.status)
            assert res.status is ReceiptStatus.REFUSED and res.error == "FORBIDDEN"

        step = TrajectoryStep(
            step_id="step-a-1", run_id=run_ctx.run_id, incident_id=incident_id, step_index=0,
            input_digest="dig-1", reasoning_summary="Inspected Scenario A metrics and proposed revert",
            tool_name="propose_plan", arguments={"target": "ledger-service"},
            result_ref="proposal:prop-1", error=None, guard_trace=None,
            duration_ms=12.5, input_tokens=0, output_tokens=0, stop_reason="completed",
        )
        return AgentRunnerOutput(
            trajectory=(step,),
            stop_reason="completed",
            budget_used={"steps": 1, "tool_calls": 2, "tokens": 0},
            proposal_refs=("proposal:prop-1",),
        )

    client = TestClient(
        create_app(
            agent_runner=fake_agent_runner,
            actor_provider=trusted_oncall,
            trusted_subjects=frozenset({"sre-oncall-1"}),
        )
    )
    run2 = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"}).json()
    inc2 = run2["incident_id"]
    inv = client.post(f"/api/v1/incidents/{inc2}/investigate")
    assert inv.status_code == 200
    body = inv.json()
    assert body["stop_reason"] == "completed"
    assert body["trajectory_count"] == 1
    assert body["real_remediation_enabled"] is False
    assert len(agent_write_outcomes) == 4 and all(s is ReceiptStatus.REFUSED for s in agent_write_outcomes)

    traj = client.get(f"/api/v1/incidents/{inc2}/trajectory")
    assert traj.status_code == 200
    items = traj.json()["items"]
    assert len(items) == 1 and items[0]["step_id"].endswith(":step-a-1")
    props = client.get(f"/api/v1/incidents/{inc2}/proposals")
    assert props.status_code == 200
    p_items = props.json()["items"]
    assert len(p_items) == 1 and p_items[0]["event_type"] == "plan_proposed"
    assert p_items[0]["payload"]["provisional_proposal"] is True
    assert client.get(f"/api/v1/incidents/{inc2}").json()["allowed_actions"] == []

    again = client.post(f"/api/v1/incidents/{inc2}/investigate")
    assert again.status_code == 200 and all(s["persisted"] for s in again.json()["steps"])
    repeated_steps = client.get(f"/api/v1/incidents/{inc2}/trajectory").json()["items"]
    assert len(repeated_steps) == 2
    assert len({step["step_id"] for step in repeated_steps}) == 2
    assert len(client.get(f"/api/v1/incidents/{inc2}/proposals").json()["items"]) == 1

    # Verify honest observation digest & fail-closed factory checks when teammate modules absent.
    events = client.app.state.audit_store.read(inc2)
    digest = build_observation_digest(
        inc2, RunContext(run2["id"], Scope(environment="fixture"), "2026-12-03T02:05:00+06:00",
                         "v0.1", "fixture", inc2), events,
    )
    assert digest.incident_id == inc2 and len(digest.evidence_refs) >= 1
    assert build_deterministic_agent_runner() is None or callable(build_deterministic_agent_runner())
    assert build_signals_sli_callables() is None or len(build_signals_sli_callables()) == 2
