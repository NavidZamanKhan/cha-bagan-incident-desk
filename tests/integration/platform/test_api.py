"""Real PostgreSQL and fixture-backed API checks for the provisional slice."""

from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect
from backend.api.app import app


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
        events = client.get(f"/api/v1/history/{run['incident_id']}").json()["items"]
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
