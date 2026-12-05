"""Real PostgreSQL and fixture-backed API checks for the provisional slice."""

from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import app, create_app
from backend.application.agent_bridge import AgentRunnerOutput
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    ReceiptStatus,
    TrajectoryStep,
    canonical_payload_digest,
)


def test_replay_intake_and_read_routes():
    client = TestClient(app)
    key = f"api-test-{uuid4()}"
    body = {"dataset_ref": "corrected/scenario-A.compact.json", "reading": "corrected"}
    try:
        assert client.get("/readyz").status_code == 200
        assert any(item["id"] == "A" for item in client.get("/api/v1/scenarios").json()["scenarios"])
        created = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": key})
        assert created.status_code == 202
        run = created.json()
        assert run["provisional"] is True and run["status"] == "degraded"
        assert run["replayed"] is False
        replayed = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": key})
        assert replayed.status_code == 202
        assert replayed.json()["id"] == run["id"]
        assert replayed.json()["replayed"] is True
        assert replayed.json()["pipeline"]["termination_reason"] == "NORMALIZED_REQUESTS_UNAVAILABLE"
        conflict = client.post(
            "/api/v1/runs", headers={"Idempotency-Key": key},
            json={"dataset_ref": "corrected/scenario-B.compact.json"},
        )
        assert conflict.status_code == 409
        loaded = client.get(f"/api/v1/runs/{run['id']}").json()
        assert loaded["incident_id"] == run["incident_id"]
        assert loaded["pipeline"]["stages"][0]["status"] == "complete"
        assert loaded["pipeline"]["stages"][5]["status"] == "blocked"
        incident = client.get(f"/api/v1/incidents/{run['incident_id']}").json()
        assert incident["severity"] == "UNATTRIBUTED"
        assert incident["allowed_actions"] == []
        assert "SIGNAL_ENGINE_PENDING" in incident["gaps"]
        assert any(item["incident_id"] == run["incident_id"]
                   for item in client.get("/api/v1/incidents").json()["items"])
        lead = Actor("read-route-lead", ActorRole.SRE_LEAD)
        readable = TestClient(create_app(actor_provider=lambda _request: lead,
                                          trusted_subjects=frozenset({lead.subject})))
        events = readable.get(f"/api/v1/history/{run['incident_id']}").json()["items"]
        assert len(events) == 3
        assert events[0]["payload"]["provisional"] is True
        assert events[1]["payload"]["stage"] == "collect"
        assert events[1]["payload"]["source"] == "fixture"
        assert events[2]["payload"]["stage_status"] == "stopped"
        ref = events[0]["evidence_refs"][0]
        evidence = client.get(f"/api/v1/evidence/{ref}")
        assert evidence.status_code == 200
        assert evidence.json()["provenance"] == "fixture"
        assert evidence.json()["raw"]["id"] == "MET-A1"
        refused = client.post(f"/api/v1/incidents/{run['incident_id']}/actions", json={
            "plan_id": "p", "plan_version": 1, "action_id": "a", "target": "t",
            "operation": "apply_simulated_action", "args": {}, "target_revision": "r",
            "policy_version": "v", "evidence_refs": ["e"],
        })
        assert refused.status_code == 403
        assert refused.json()["error"] == "FORBIDDEN"
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.events WHERE stream_id = %s", (run["incident_id"],))
            assert cur.fetchone()[0] == 3
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key = 'replay-intake' AND idempotency_key = %s", (key,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' AND idempotency_key = %s RETURNING commit_stream_id", (key,))
            row = cur.fetchone()
            if row and row[0]:
                cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key = %s", (f"pipeline:{row[0]}",))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = %s", (f"pipeline:{row[0]}",))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (row[0],))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (row[0],))


def test_path_traversal_conflict_and_local_cors():
    client = TestClient(app)
    response = client.post("/api/v1/runs", json={"dataset_ref": "corrected/../index.json"})
    assert response.status_code == 400
    local = client.options("/api/v1/runs", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
    })
    assert local.headers["access-control-allow-origin"] == "http://localhost:5173"
    foreign = client.options("/api/v1/runs", headers={
        "Origin": "https://example.com", "Access-Control-Request-Method": "POST",
    })
    assert "access-control-allow-origin" not in foreign.headers


def test_readiness_fails_closed_when_database_unavailable(monkeypatch):
    def unavailable():
        raise psycopg.OperationalError("unavailable")

    monkeypatch.setattr(app.state.audit_store, "check_ready", unavailable)
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503


def test_http_authorization_kill_switch_and_fail_closed_actions():
    _install_schema()
    current_role = {"role": ActorRole.SRE_ON_CALL, "subject": "oncall-1"}
    lead = Actor("lead-1", ActorRole.SRE_LEAD)
    authed_app = create_app(
        actor_provider=lambda _req: Actor(current_role["subject"], current_role["role"]),
        trusted_subjects=frozenset({"oncall-1", "lead-1"}),
    )
    client = TestClient(authed_app)
    key = f"http-auth-{uuid4()}"
    incident_id = None
    try:
        kill_state = client.get("/api/v1/controls/kill-switch").json()
        assert kill_state["kill_enabled"] is True
        platform = client.get("/api/v1/platform").json()
        assert platform["durable_store"] is True
        assert platform["kill_switch_enabled"] is True

        # SRE_ON_CALL cannot clear kill switch.
        denied = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                            headers={"If-Match": str(kill_state["version"]),
                                     "Idempotency-Key": f"{key}-deny"})
        assert denied.status_code == 403

        # SRE_LEAD clears kill switch; replay succeeds; conflict returns 409.
        current_role.update({"subject": "lead-1", "role": ActorRole.SRE_LEAD})
        cleared = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                             headers={"If-Match": str(kill_state["version"]),
                                      "Idempotency-Key": f"{key}-clear"})
        assert cleared.status_code == 200
        replay = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                            headers={"If-Match": str(kill_state["version"]),
                                     "Idempotency-Key": f"{key}-clear"})
        assert replay.status_code == 200 and replay.json()["replayed"] is True
        conflict = client.put("/api/v1/controls/kill-switch",
                              json={"enabled": False, "rationale": "changed"},
                              headers={"If-Match": str(kill_state["version"]),
                                       "Idempotency-Key": f"{key}-clear"})
        assert conflict.status_code == 409

        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        ver = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        moved = client.patch(f"/api/v1/incidents/{incident_id}",
                             json={"lifecycle": "ATTRIBUTING"},
                             headers={"If-Match": str(ver), "Idempotency-Key": f"{key}-tr"})
        assert moved.status_code == 200
        ctrl = client.post(f"/api/v1/incidents/{incident_id}/control",
                           json={"level": "L2"},
                           headers={"If-Match": str(moved.json()["version"]),
                                    "Idempotency-Key": f"{key}-ctrl"})
        assert ctrl.status_code == 200
        refused = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
            "plan_id": "p", "plan_version": 1, "action_id": "a", "target": "ledger",
            "operation": "open_revert_pr", "args": {}, "target_revision": "r",
            "policy_version": "v", "evidence_refs": ["MET-A1"],
        }, headers={"If-Match": str(ctrl.json()["version"]), "Idempotency-Key": f"{key}-act"})
        assert refused.status_code == 409
        assert refused.json()["error"] == "SAFETY_HOLD"
    finally:
        kv = PostgresAuthorization().get_kill_state()["version"]
        PostgresAuthorization().kill(lead, True, kv, f"{key}-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key IN (%s,%s)", (f"{key}-clear", f"{key}-restore"))
            if incident_id:
                cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s)",
                            ("replay-intake", f"pipeline:{incident_id}",
                             f"transition:{incident_id}", f"control:{incident_id}"))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))


def test_postgres_agent_proposal_persists_trajectory_and_binds_human_approval():
    _install_schema()
    lead = Actor("lead-agent-test", ActorRole.SRE_LEAD)
    actions = [{"operation": "open_revert_pr", "target": "ledger-service"}]
    action_digest = canonical_payload_digest(actions)

    def runner(incident_id, run_ctx, queries, cmd_service, clock, budget, autonomy, kill_active):
        agent_actor = Actor("agent-local", ActorRole.AGENT)
        prop = cmd_service.handle(
            CommandRequest("propose_plan", incident_id, run_ctx.run_id, payload={
                "proposal_id": "pg-prop-1", "plan_version": 1,
                "actions": actions, "action_digest": action_digest,
                "reason": "Revert connection pool limit",
            }),
            agent_actor, None, f"proposal:{incident_id}:1",
        )
        assert prop.status is ReceiptStatus.APPLIED
        step = TrajectoryStep(
            step_id=f"pg-step-{incident_id}", run_id=run_ctx.run_id, incident_id=incident_id,
            step_index=0, input_digest="in-1", reasoning_summary="Proposed revert plan",
            tool_name="propose_plan", arguments={"target": "ledger-service"},
            result_ref="pg-prop-1", error=None, guard_trace=None,
            duration_ms=5.0, stop_reason="completed",
        )
        return AgentRunnerOutput((step,), "completed", {"steps": 1}, ("pg-prop-1",))

    authed_app = create_app(
        actor_provider=lambda _req: lead,
        trusted_subjects=frozenset({lead.subject}),
        agent_runner=runner,
    )
    client = TestClient(authed_app)
    key = f"pg-agent-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        inv = client.post(f"/api/v1/incidents/{incident_id}/investigate")
        assert inv.status_code == 200 and inv.json()["trajectory_count"] == 1
        traj = client.get(f"/api/v1/incidents/{incident_id}/trajectory").json()["items"]
        assert len(traj) == 1 and traj[0]["tool_name"] == "propose_plan"

        # Human SRE_LEAD can now approve the exact persisted agent plan proposal!
        ver = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        approved = client.post(
            f"/api/v1/incidents/{incident_id}/approvals",
            json={"decision": "approve", "action_digest": action_digest, "plan_version": 1,
                  "rationale": "Verified evidence"},
            headers={"If-Match": str(ver), "Idempotency-Key": f"{key}-approve"},
        )
        assert approved.status_code == 200
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["decision"] == "confirmed"
    finally:
        with _connect() as conn, conn.cursor() as cur:
            if incident_id:
                cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s,%s)",
                            ("replay-intake", f"pipeline:{incident_id}", f"proposal:{incident_id}",
                             f"agent-step:{incident_id}", f"decision:{incident_id}"))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))
