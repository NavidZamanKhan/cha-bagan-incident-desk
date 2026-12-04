"""Docker-free API behavior and canonical HTTP error bodies."""

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app


def test_memory_mode_replay_is_explicit_and_idempotent(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    app = create_app()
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
