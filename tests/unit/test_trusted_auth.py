"""Bearer identity is server validated and shared across replica instances."""

import hashlib
import json
import secrets

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.api.auth import BearerIdentities


def test_session_contract_accepts_browser_authorization_header(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    client = TestClient(create_app())
    response = client.options("/api/v1/session", headers={
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization",
    })
    assert response.status_code == 200
    assert "authorization" in response.headers["Access-Control-Allow-Headers"].lower()
    schema = client.get("/openapi.json").json()
    operation = schema["paths"]["/api/v1/session"]["post"]
    scheme_name = next(iter(operation["security"][0]))
    assert schema["components"]["securitySchemes"][scheme_name]["scheme"] == "bearer"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Actor",
    }
    assert "403" in operation["responses"]


def test_session_and_protected_commands_use_same_identity_on_replicas(monkeypatch, tmp_path):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    credentials = {name: secrets.token_urlsafe(48)
                   for name in ("oncall", "lead", "mesh", "manager")}
    path = tmp_path / "principals.json"
    path.write_text(json.dumps({"principals": [
        {"subject": subject, "role": role,
         "token_sha256": hashlib.sha256(credentials[subject].encode()).hexdigest()}
        for subject, role in (("oncall", "sre_on_call"), ("lead", "sre_lead"),
                              ("mesh", "mesh_owner"), ("manager", "manager"))
    ]}), encoding="utf-8")
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(path))
    replicas = [TestClient(create_app()), TestClient(create_app())]
    for client in replicas:
        assert client.post("/api/v1/session").status_code == 403
        assert client.post("/api/v1/session", headers={
            "X-Actor-Subject": "lead", "X-Actor-Role": "sre_lead",
        }).status_code == 403
        assert client.post("/api/v1/session", headers={
            "Authorization": "Bearer invalid", "X-Actor-Subject": "lead",
        }).status_code == 403
        for subject in ("oncall", "lead", "mesh", "manager"):
            headers = {"Authorization": f"Bearer {credentials[subject]}",
                       "X-Actor-Subject": "someone-else", "X-Actor-Role": "system"}
            assert client.post("/api/v1/session", headers=headers).json() == {
                "subject": subject,
                "role": {"oncall": "sre_on_call", "lead": "sre_lead",
                         "mesh": "mesh_owner", "manager": "manager"}[subject],
            }
    oncall = {"Authorization": f"Bearer {credentials['oncall']}",
              "If-Match": "0", "Idempotency-Key": "oncall-clear"}
    assert replicas[0].put("/api/v1/controls/kill-switch", json={"enabled": False},
                           headers=oncall).status_code == 403
    lead = {"Authorization": f"Bearer {credentials['lead']}",
            "If-Match": "0", "Idempotency-Key": "lead-clear"}
    assert replicas[1].put("/api/v1/controls/kill-switch", json={"enabled": False},
                           headers=lead).status_code == 200
    mesh = {"Authorization": f"Bearer {credentials['mesh']}",
            "If-Match": "0", "Idempotency-Key": "mesh-approval"}
    assert replicas[0].post("/api/v1/incidents/absent/approvals", json={
        "decision": "approve", "action_digest": "sha256:test", "plan_version": 1,
        "rationale": "reviewed",
    }, headers=mesh).status_code == 403
    assert replicas[0].post("/api/v1/incidents/absent/closure", json={
        "verified_ref": "ver-1", "rationale": "reviewed",
    }, headers=mesh).status_code == 403
    manager = {"Authorization": f"Bearer {credentials['manager']}",
               "If-Match": "0", "Idempotency-Key": "manager-clear"}
    assert replicas[0].put("/api/v1/controls/kill-switch", json={"enabled": False},
                           headers=manager).status_code == 403
    assert replicas[0].patch("/api/v1/incidents/absent", json={
        "lifecycle": "RESOLVED", "rationale": "reviewed",
    }, headers=lead).status_code == 409


def test_invalid_principal_file_fails_closed(tmp_path):
    path = tmp_path / "principals.json"
    path.write_text(json.dumps({"principals": [
        {"subject": "agent", "role": "agent", "token_sha256": "0" * 64},
    ]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid or duplicate"):
        BearerIdentities(str(path))
