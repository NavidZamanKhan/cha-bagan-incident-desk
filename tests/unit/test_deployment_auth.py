"""Deployment CORS, fail-closed storage, and isolated demo session checks."""

import hashlib
import json
import os
import secrets

import pytest
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.api.app import create_app
from backend.api.cors import allowed_origins


def test_cors_preflight_and_authenticated_request(monkeypatch, tmp_path):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_CORS_ORIGINS", "https://incident.example.test")
    token = secrets.token_urlsafe(48)
    path = tmp_path / "principals.json"
    path.write_text(json.dumps({"principals": [{"subject": "lead", "role": "sre_lead",
        "token_sha256": hashlib.sha256(token.encode()).hexdigest()}]}), encoding="utf-8")
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(path))
    client = TestClient(create_app())
    origin = "https://incident.example.test"
    preflight = client.options("/api/v1/session", headers={"Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization"})
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    response = client.post("/api/v1/session", headers={"Origin": origin,
        "Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"subject": "lead", "role": "sre_lead"}
    assert response.headers["access-control-allow-origin"] == origin
    assert "access-control-allow-credentials" not in response.headers
    assert client.options("/api/v1/session", headers={"Origin": "https://other.example.test",
        "Access-Control-Request-Method": "POST"}).status_code == 400


@pytest.mark.parametrize("value", ["*", "https://*.vercel.app", "http://remote.example",
    "https://incident.example/path", "https://name:pass@incident.example"])
def test_cors_rejects_broad_or_invalid_origins(value):
    with pytest.raises(ValueError):
        allowed_origins(value)


def test_deployed_storage_fails_closed(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("CHA_BAGAN_PG_DSN", raising=False)
    monkeypatch.setenv("CHA_BAGAN_DEPLOYMENT_MODE", "render")
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    with pytest.raises(ValueError, match="requires PostgreSQL"):
        create_app()
    monkeypatch.delenv("CHA_BAGAN_DEPLOYMENT_MODE", raising=False)
    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(ValueError, match="requires PostgreSQL"):
        create_app()


def test_explicit_local_memory_with_postgres_config_is_not_a_fallback(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_PG_DSN", "postgresql://example.test/demo?sslmode=require")
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_DEPLOYMENT_MODE", "local")
    monkeypatch.delenv("RENDER", raising=False)
    assert create_app().state.store_mode == "non-durable-memory"


def test_external_postgres_requires_tls(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_PG_DSN", "postgresql://example.test/demo")
    with pytest.raises(ValueError, match="require TLS"):
        _connect()


def test_demo_disabled_by_default(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.delenv("CHA_BAGAN_DEMO_ROLES", raising=False)
    client = TestClient(create_app())
    assert client.post("/api/v1/session/demo", json={"role": "sre_lead"}).status_code == 403


def test_demo_requires_isolated_postgres(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_DEMO_ROLES", "1")
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    with pytest.raises(ValueError, match="isolated PostgreSQL"):
        create_app()


def test_demo_postgres_session_lifecycle(monkeypatch, tmp_path):
    if not (os.getenv("CHA_BAGAN_PG_PASSWORD_FILE") and os.getenv("CHA_BAGAN_TEST_DEMO_DB") == "1"):
        pytest.skip("Dedicated demo PostgreSQL test database not configured")
    _install_schema()
    isolation_id = secrets.token_hex(16)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        database = cur.fetchone()[0]
        cur.execute("INSERT INTO platform_audit.demo_environment (isolation_id,database_name) VALUES (%s,%s)",
                    (isolation_id, database))
    token = secrets.token_urlsafe(48)
    principals = tmp_path / "principals.json"
    roles = ("sre_on_call", "sre_lead", "mesh_owner", "manager")
    principals.write_text(json.dumps({"principals": [{"subject": role, "role": role,
        "token_sha256": hashlib.sha256((token + role).encode()).hexdigest()}
        for role in roles]}), encoding="utf-8")
    allowlist = tmp_path / "demo.json"
    allowlist.write_text(json.dumps({"roles": {role: role for role in roles}}), encoding="utf-8")
    proxy_secret = secrets.token_urlsafe(48)
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(principals))
    monkeypatch.setenv("CHA_BAGAN_DEMO_PRINCIPALS_FILE", str(allowlist))
    monkeypatch.setenv("CHA_BAGAN_DEMO_PROXY_SECRET", proxy_secret)
    monkeypatch.setenv("CHA_BAGAN_DEMO_ISOLATION_ID", isolation_id)
    monkeypatch.setenv("CHA_BAGAN_DEMO_ORIGIN", "https://incident.example.test")
    monkeypatch.setenv("CHA_BAGAN_DEPLOYMENT_MODE", "isolated-demo")
    monkeypatch.setenv("CHA_BAGAN_DEMO_ROLES", "1")
    headers = {"Origin": "https://incident.example.test",
               "X-Cha-Bagan-Demo-Proxy": proxy_secret}
    try:
        with TestClient(create_app()) as client:
            assert client.post("/api/v1/session/demo", json={"role": "sre_lead"}).status_code == 403
            created = client.post("/api/v1/session/demo", headers=headers, json={"role": "sre_lead"})
            assert created.status_code == 200
            assert created.json() == {"subject": "sre_lead", "role": "sre_lead"}
            assert "httponly" in created.headers["set-cookie"].lower()
            assert "secure" in created.headers["set-cookie"].lower()
            assert "token" not in created.json()
            assert client.post("/api/v1/session", headers=headers).json() == created.json()
            assert client.delete("/api/v1/session/demo", headers=headers).status_code == 204
            assert client.post("/api/v1/session", headers=headers).status_code == 403
            for _ in range(9):
                assert client.post("/api/v1/session/demo", headers=headers,
                    json={"role": "manager"}).status_code == 200
            assert client.post("/api/v1/session/demo", headers=headers,
                json={"role": "manager"}).status_code == 429
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.demo_environment WHERE isolation_id=%s", (isolation_id,))
