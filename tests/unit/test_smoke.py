"""Smoke tests for the Cha-Bagan Incident Desk starter skeleton."""

import importlib

from fastapi.testclient import TestClient

from backend.api.app import app

PACKAGE_NAMES = [
    "backend",
    "backend.contracts",
    "backend.domain",
    "backend.domain.signals",
    "backend.domain.safety",
    "backend.intelligence",
    "backend.intelligence.evidence",
    "backend.intelligence.agent",
    "backend.application",
    "backend.adapters",
    "backend.adapters.telemetry",
    "backend.adapters.reasoning",
    "backend.adapters.changes",
    "backend.adapters.persistence",
    "backend.adapters.remediation",
    "backend.api",
]


def test_packages_are_importable() -> None:
    """Every agreed backend package must be importable."""
    for package_name in PACKAGE_NAMES:
        module = importlib.import_module(package_name)
        assert module is not None


def test_temporary_health_endpoints() -> None:
    """Temporary liveness and readiness endpoints respond with HTTP 200."""
    client = TestClient(app)

    live_resp = client.get("/livez")
    assert live_resp.status_code == 200
    assert live_resp.json()["status"] == "ok"

    ready_resp = client.get("/readyz")
    assert ready_resp.status_code == 200
    assert ready_resp.json()["status"] == "ready"
