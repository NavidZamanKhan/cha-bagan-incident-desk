"""Step 12A Scenario A deterministic agent investigation & proposal integration tests."""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import create_app
from backend.application.agent_bridge import AgentRunnerOutput
from backend.contracts import (
    Actor,
    ActorRole,
    ChangeSource,
    CommandRequest,
    FilterSpec,
    QuerySpec,
    ReceiptStatus,
    Scope,
    TimeWindow,
    TrajectoryStep,
    canonical_payload_digest,
)


def test_scenario_a_end_to_end_kill_l0_readonly_then_l2_proposals_and_human_approval():
    _install_schema()
    lead = Actor("sre-lead-12a", ActorRole.SRE_LEAD)
    proposed_actions = [{
        "operation": "open_revert_pr",
        "target": "ledger-service",
        "file_path": "destinationrules/ledger-service.yaml",
        "changes": {"trafficPolicy.connectionPool.tcp.maxConnections": 200},
    }]
    action_digest = canonical_payload_digest(proposed_actions)

    def deterministic_scenario_a_runner(
        incident_id, run_ctx, queries, cmd_service, clock, budget, autonomy, kill_active,
    ) -> AgentRunnerOutput:
        window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
        scope = Scope(environment="fixture-replay")
        m_res = queries.metrics.range(QuerySpec("http_requests_total", scope, window), run_ctx)
        l_res = queries.logs.search(FilterSpec(scope, query="UO"), window, None, run_ctx)
        c_res = queries.changes.list(scope, window, (ChangeSource.GIT,), run_ctx)
        assert m_res.gap is None and m_res.value is not None
        assert l_res.gap is None and l_res.value is not None
        assert c_res.gap is None and c_res.value is not None

        evidence_refs = (
            m_res.value.series[0].labels["source_ref"],
            l_res.value.items[0].source_ref,
            c_res.value.items[0].source_ref,
        )
        steps: list[TrajectoryStep] = [
            TrajectoryStep(
                step_id=f"{incident_id}-read-{kill_active}",
                run_id=run_ctx.run_id, incident_id=incident_id, step_index=0,
                input_digest=canonical_payload_digest({"evidence": evidence_refs}),
                reasoning_summary="Read Scenario A metrics, Envoy UO logs, and git config revisions",
                tool_name="query_metrics", arguments={"metric_name": "http_requests_total"},
                result_ref=evidence_refs[0], error=None, guard_trace=None,
                duration_ms=4.2, input_tokens=0, output_tokens=0,
                stop_reason="kill_switch_active" if kill_active else None,
            ),
        ]
        # Under kill switch (effective L0): read-only only; do NOT emit proposals or writes!
        if kill_active:
            return AgentRunnerOutput(
                trajectory=tuple(steps),
                stop_reason="kill_switch_active",
                budget_used={"steps": 1, "tool_calls": 3, "tokens": 0},
                proposal_refs=(),
            )

        agent_actor = Actor("agent-local", ActorRole.AGENT)
        attr_out = cmd_service.handle(
            CommandRequest("propose_attribution", incident_id, run_ctx.run_id,
                           target="ledger-service", payload={
                               "proposal_id": f"attr-{incident_id}",
                               "entity": "ledger-service",
                               "mechanism": "connection_pool_overflow",
                               "reason": "Envoy UO overflow aligned with CFG-014",
                               "evidence_refs": list(evidence_refs),
                           }),
            agent_actor, None, f"proposal:attr-{incident_id}",
        )
        assert attr_out.status is ReceiptStatus.APPLIED

        plan_out = cmd_service.handle(
            CommandRequest("propose_plan", incident_id, run_ctx.run_id,
                           target="ledger-service", payload={
                               "proposal_id": f"plan-{incident_id}",
                               "plan_version": 1,
                               "action_digest": action_digest,
                               "actions": proposed_actions,
                               "reason": "Restore ledger-service maxConnections to 200",
                               "evidence_refs": list(evidence_refs),
                           }),
            agent_actor, None, f"proposal:plan-{incident_id}",
        )
        assert plan_out.status is ReceiptStatus.APPLIED

        # Agent WRITE attempt remains strictly blocked by PlatformIncidentCommand.
        blocked_write = cmd_service.handle(
            CommandRequest("open_revert_pr", incident_id, run_ctx.run_id,
                           target="ledger-service", payload={"actions": proposed_actions}),
            agent_actor, None, f"write-blocked-{incident_id}",
        )
        assert blocked_write.status is ReceiptStatus.REFUSED and blocked_write.error == "FORBIDDEN"

        steps.append(TrajectoryStep(
            step_id=f"{incident_id}-propose",
            run_id=run_ctx.run_id, incident_id=incident_id, step_index=1,
            input_digest=action_digest,
            reasoning_summary="Proposed attribution and revert plan through IncidentCommand",
            tool_name="propose_plan", arguments={"target": "ledger-service"},
            result_ref=f"proposal:plan-{incident_id}", error=None, guard_trace=None,
            duration_ms=3.1, input_tokens=0, output_tokens=0, stop_reason="completed",
        ))
        return AgentRunnerOutput(
            trajectory=tuple(steps),
            stop_reason="completed",
            budget_used={"steps": 2, "tool_calls": 5, "tokens": 0},
            proposal_refs=(f"proposal:attr-{incident_id}", f"proposal:plan-{incident_id}"),
        )

    authed_app = create_app(
        actor_provider=lambda _req: lead,
        trusted_subjects=frozenset({lead.subject}),
        agent_runner=deterministic_scenario_a_runner,
    )
    client = TestClient(authed_app)
    key = f"scen-a-12a-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]

        # Pass 1: Kill switch is ON by default -> L0 read-only investigation only, 0 proposals!
        inv_l0 = client.post(f"/api/v1/incidents/{incident_id}/investigate")
        assert inv_l0.status_code == 200
        assert inv_l0.json()["stop_reason"] == "kill_switch_active"
        assert inv_l0.json()["kill_switch_active"] is True
        assert client.get(f"/api/v1/incidents/{incident_id}/proposals").json()["items"] == []
        assert len(client.get(f"/api/v1/incidents/{incident_id}/trajectory").json()["items"]) == 1

        # Pass 2: SRE_LEAD clears kill switch and sets L2 -> investigation proposes attribution + plan.
        ks = client.get("/api/v1/controls/kill-switch").json()
        assert client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                          headers={"If-Match": str(ks["version"]),
                                   "Idempotency-Key": f"{key}-clear"}).status_code == 200
        ver = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        assert client.post(f"/api/v1/incidents/{incident_id}/control", json={"level": "L2"},
                           headers={"If-Match": str(ver),
                                    "Idempotency-Key": f"{key}-l2"}).status_code == 200

        inv_l2 = client.post(f"/api/v1/incidents/{incident_id}/investigate")
        assert inv_l2.status_code == 200
        assert inv_l2.json()["stop_reason"] == "completed"
        assert inv_l2.json()["real_remediation_enabled"] is False
        proposals = client.get(f"/api/v1/incidents/{incident_id}/proposals").json()["items"]
        assert [p["event_type"] for p in proposals] == ["cause_attributed", "plan_proposed"]
        assert len(client.get(f"/api/v1/incidents/{incident_id}/trajectory").json()["items"]) == 3

        # Pass 3: Human SRE_LEAD approves persisted plan proposal; real actions still fail closed.
        ver2 = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        approved = client.post(
            f"/api/v1/incidents/{incident_id}/approvals",
            json={"decision": "approve", "action_digest": action_digest, "plan_version": 1,
                  "rationale": "Confirmed Scenario A evidence"},
            headers={"If-Match": str(ver2), "Idempotency-Key": f"{key}-approve"},
        )
        assert approved.status_code == 200
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["decision"] == "confirmed"
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["allowed_actions"] == []
    finally:
        kv = PostgresAuthorization().get_kill_state()["version"]
        PostgresAuthorization().kill(lead, True, kv, f"{key}-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key IN (%s,%s)", (f"{key}-clear", f"{key}-restore"))
            if incident_id:
                cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.platform_alerts WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s,%s,%s)",
                            ("replay-intake", f"pipeline:{incident_id}", f"control:{incident_id}",
                             f"proposal:{incident_id}", f"agent-step:{incident_id}",
                             f"decision:{incident_id}"))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))


def test_real_merged_agent_loop_and_signals_real_pipeline_on_scenario_a(monkeypatch):
    """End-to-end validation with ZERO mocks: real merged AgentLoop + RulesReasoningAdapter + signals_real."""
    _install_schema()
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    lead = Actor("sre-lead-real", ActorRole.SRE_LEAD)
    authed_app = create_app(
        actor_provider=lambda _req: lead,
        trusted_subjects=frozenset({lead.subject}),
    )
    client = TestClient(authed_app)
    key = f"real-loop-a-{uuid4()}"
    incident_id = None
    other_incident_id = None
    try:
        # 1. Replay Scenario A through real `signals_real` SLI evaluator (4260 / 30000 bad).
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        stages = {s["stage"]: s["status"] for s in run["pipeline"]["stages"]}
        assert stages["collect"] == "complete"
        assert stages["observe"] == "complete"
        assert run["pipeline"]["termination_reason"] == "ATTRIBUTOR_UNAVAILABLE"

        events = client.get(f"/api/v1/history/{incident_id}").json()["items"]
        observe_ev = next(e for e in events if e["payload"].get("stage") == "observe")
        assert observe_ev["payload"]["summary"]["bad"] == 4260
        assert observe_ev["payload"]["summary"]["total"] == 30000
        assert observe_ev["payload"]["source"] == "integrated"
        correlate_ev = next(e for e in events if e["payload"].get("stage") == "correlate")
        linked = correlate_ev["evidence_refs"]
        assert correlate_ev["event_type"] == "evidence_linked"
        assert correlate_ev["run_id"] == run["id"]
        assert correlate_ev["payload"]["source"] == "integrated"
        assert correlate_ev["payload"]["summary"]["evidence_count"] == 18
        assert len(linked) == 18 and len(set(linked)) == 18
        assert all(ref.startswith(f"ev-{run['id']}-") for ref in linked)
        provenance = correlate_ev["payload"]["evidence_provenance"]
        assert {item["id"] for item in provenance} == set(linked)
        assert {item["kind"] for item in provenance} == {"metric", "log", "span", "change"}
        assert all(item["source_ref"] and item["raw_digest"]
                   and item["adapter"] == "fixture-corrected" for item in provenance)
        assert {"CFG-014", "CFG-014b"} <= {item["source_ref"] for item in provenance}
        gap_codes = set(correlate_ev["payload"]["gaps"])
        assert {"TRACE_NOT_FOUND", "EXEMPLARS_UNAVAILABLE", "SPAN_TIMING_UNMEASURED"} <= gap_codes
        assert {item["code"] for item in correlate_ev["payload"]["evidence_gaps"]} == gap_codes

        # 2. Kill switch ON -> real AgentLoop runs L0 read-only triage (metrics, logs, changes) & stops cleanly!
        inv_l0 = client.post(f"/api/v1/incidents/{incident_id}/investigate")
        assert inv_l0.status_code == 200, inv_l0.text
        l0_body = inv_l0.json()
        assert l0_body["kill_switch_active"] is True
        assert l0_body["stop_reason"] == "completed"
        assert l0_body["trajectory_count"] >= 3
        assert all(step["persisted"] for step in l0_body["steps"])
        assert client.get(f"/api/v1/incidents/{incident_id}/proposals").json()["items"] == []

        # 3. Clear kill switch + set L2 -> real AgentLoop runs read triage, sees explicit
        #    ATTRIBUTOR_UNAVAILABLE gap, honestly calls `ask_operator` via PlatformIncidentCommand,
        #    and stops with `escalation_required` without fabricating a root cause!
        ks = client.get("/api/v1/controls/kill-switch").json()
        assert client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                          headers={"If-Match": str(ks["version"]),
                                   "Idempotency-Key": f"{key}-clear"}).status_code == 200
        ver = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        assert client.post(f"/api/v1/incidents/{incident_id}/control", json={"level": "L2"},
                           headers={"If-Match": str(ver),
                                    "Idempotency-Key": f"{key}-l2"}).status_code == 200

        inv_l2 = client.post(f"/api/v1/incidents/{incident_id}/investigate")
        assert inv_l2.status_code == 200, inv_l2.text
        l2_body = inv_l2.json()
        assert l2_body["stop_reason"] == "escalation_required"
        assert len(l2_body["proposal_refs"]) == 1
        assert all(step["persisted"] for step in l2_body["steps"])
        trajectory = client.get(f"/api/v1/incidents/{incident_id}/trajectory").json()["items"]
        assert len(trajectory) == l0_body["trajectory_count"] + l2_body["trajectory_count"]
        assert len({step["step_id"] for step in trajectory}) == len(trajectory)
        read_refs = [step["result_ref"] for step in trajectory
                     if step["tool_name"] in ("query_metrics", "query_logs", "list_changes")]
        assert any(ref and "#log_lines/" in ref for ref in read_refs)
        assert any(ref and "#config_revisions/" in ref for ref in read_refs)
        proposals = client.get(f"/api/v1/incidents/{incident_id}/proposals").json()["items"]
        assert len(proposals) == 1
        assert proposals[0]["event_type"] == "approval_requested"
        assert "ATTRIBUTOR_UNAVAILABLE" in proposals[0]["payload"]["missing"]
        cited = proposals[0]["payload"]["evidence_refs"]
        assert any("#log_lines/" in ref for ref in cited)
        assert any("#config_revisions/" in ref for ref in cited)
        assert set(linked) <= set(cited)
        assert all(ref.startswith(("fixture:corrected/scenario-A.compact.json#",
                                   f"ev-{run['id']}-")) for ref in cited)
        other = client.post("/api/v1/runs",
                            json={"dataset_ref": "corrected/scenario-A.compact.json"},
                            headers={"Idempotency-Key": f"{key}-other"}).json()
        other_incident_id = other["incident_id"]
        other_events = client.get(f"/api/v1/history/{other_incident_id}").json()["items"]
        other_linked = next(e for e in other_events if e["payload"].get("stage") == "correlate")
        assert other_linked["run_id"] == other["id"]
        assert len(other_linked["evidence_refs"]) == 18
        assert set(linked).isdisjoint(other_linked["evidence_refs"])
        assert all(ref.startswith(f"ev-{other['id']}-") for ref in other_linked["evidence_refs"])
    finally:
        kv = PostgresAuthorization().get_kill_state()["version"]
        PostgresAuthorization().kill(lead, True, kv, f"{key}-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key IN (%s,%s)", (f"{key}-clear", f"{key}-restore"))
            for current_incident in (incident_id, other_incident_id):
                if not current_incident:
                    continue
                cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE incident_id = %s", (current_incident,))
                cur.execute("DELETE FROM platform_audit.platform_alerts WHERE incident_id = %s", (current_incident,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s,%s)",
                            ("replay-intake", f"pipeline:{current_incident}", f"control:{current_incident}",
                             f"proposal:{current_incident}", f"agent-step:{current_incident}"))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (current_incident,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (current_incident,))
