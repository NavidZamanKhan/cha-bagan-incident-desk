"""Docker-free API behavior and canonical HTTP error bodies."""

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.contracts import Actor, ActorRole


def test_memory_mode_replay_is_explicit_and_idempotent(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    lead = Actor("history-test-lead", ActorRole.SRE_LEAD)
    app = create_app(actor_provider=lambda _request: lead,
                     trusted_subjects=frozenset({lead.subject}))
    with TestClient(app) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["mode"] == "non-durable-memory"
        assert ready.json()["database"] == "not-configured"
        body = {"dataset_ref": "corrected/scenario-A.compact.json"}
        headers = {"Idempotency-Key": "memory-test-A"}
        first = client.post("/api/v1/runs", json=body, headers=headers)
        second = client.post("/api/v1/runs", json=body, headers=headers)
        assert first.status_code == second.status_code == 202
        assert first.json()["id"] == second.json()["id"]
        assert second.json()["replayed"] is True
        assert first.json()["store_mode"] == "non-durable-memory"
        conflict = client.post(
            "/api/v1/runs", json={"dataset_ref": "corrected/scenario-B.compact.json"},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert set(conflict.json()) == {"error", "message", "detail"}
        assert conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"
        run = client.get(f"/api/v1/runs/{first.json()['id']}")
        assert run.json()["pipeline"]["termination_reason"] == "NORMALIZED_REQUESTS_UNAVAILABLE"
        incident_id = first.json()["incident_id"]
        assert len(client.get(f"/api/v1/history/{incident_id}").json()["items"]) == 3
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["allowed_actions"] == []
        kill_state = client.get("/api/v1/controls/kill-switch").json()
        assert kill_state["kill_enabled"] is True and kill_state["store_mode"] == "non-durable-memory"
        platform = client.get("/api/v1/platform").json()
        assert platform["durable_store"] is False
        assert platform["kill_switch_enabled"] is True
        assert platform["store_mode"] == "non-durable-memory"


def test_errors_use_approved_three_field_body(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    app = create_app()

    @app.get("/test-application-error")
    def crash():
        raise RuntimeError("private detail must not leak")

    client = TestClient(app, raise_server_exceptions=False)
    cases = (
        (client.post("/api/v1/runs", json={"dataset_ref": 42}), 422, "INVALID_FIELD"),
        (client.get("/api/v1/runs/missing"), 404, "UNKNOWN_ENTITY"),
        (client.post("/api/v1/runs", json={"dataset_ref": "../escape"}), 400, "INVALID_FIELD"),
        (client.get("/test-application-error"), 500, "INTERNAL_ERROR"),
    )
    for response, status, code in cases:
        assert response.status_code == status
        assert set(response.json()) == {"error", "message", "detail"}
        assert response.json()["error"] == code
        assert "private detail" not in str(response.json())


def test_configured_postgres_failure_never_falls_back(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_PG_PASSWORD_FILE", "C:/missing-postgres-password-file")
    monkeypatch.delenv("CHA_BAGAN_STORE_BACKEND", raising=False)
    app = create_app()
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503
    assert response.json() == {
        "error": "STORE_UNAVAILABLE",
        "message": "Audit store unavailable",
        "detail": "Configured PostgreSQL is not ready",
    }
    assert app.state.store_mode == "postgres"


def test_explicit_postgres_requires_configuration(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "postgres")
    with pytest.raises(ValueError, match="requires CHA_BAGAN_PG_PASSWORD_FILE"):
        create_app()


def test_memory_mode_rejects_real_effects_even_with_trusted_lead(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    app = create_app(actor_provider=lambda request: Actor("lead", ActorRole.SRE_LEAD),
                     trusted_subjects=frozenset({"lead"}))
    client = TestClient(app)
    kill = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                      headers={"If-Match": "0", "Idempotency-Key": "memory-kill"})
    assert kill.status_code == 200
    repeated = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                          headers={"If-Match": "0", "Idempotency-Key": "memory-kill"})
    assert repeated.status_code == 200 and repeated.json()["replayed"] is True
    changed = client.put("/api/v1/controls/kill-switch",
                         json={"enabled": False, "rationale": "different"},
                         headers={"If-Match": "0", "Idempotency-Key": "memory-kill"})
    assert changed.status_code == 409
    assert changed.json()["error"] == "IDEMPOTENCY_CONFLICT"
    run = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"})
    incident_id = run.json()["incident_id"]
    action = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
        "plan_id": "p", "plan_version": 1, "action_id": "a", "target": "ledger",
        "operation": "open_revert_pr", "args": {}, "target_revision": "r",
        "policy_version": "v", "evidence_refs": ["MET-A1"],
    }, headers={"If-Match": "3", "Idempotency-Key": "effect-1"})
    assert action.status_code == 409
    assert action.json()["error"] == "NON_DURABLE_MODE"
    assert client.get(f"/api/v1/incidents/{incident_id}").json()["allowed_actions"] == []


def test_mutations_require_server_actor_and_local_cors(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    client = TestClient(create_app())
    refused = client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                         headers={"If-Match": "0", "Idempotency-Key": "forged",
                                  "X-Actor-Subject": "lead"})
    assert refused.status_code == 403
    assert refused.json()["error"] == "FORBIDDEN"
    assert set(refused.json()) == {"error", "message", "detail"}
    preflight = client.options("/api/v1/controls/kill-switch", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "if-match,idempotency-key,content-type",
    })
    assert preflight.status_code == 200
    foreign = client.options("/api/v1/controls/kill-switch", headers={
        "Origin": "https://example.com", "Access-Control-Request-Method": "PUT",
    })
    assert foreign.status_code == 400
