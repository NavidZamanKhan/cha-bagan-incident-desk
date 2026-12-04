"""Unit checks for Step 9 effect keys, simulated provider durability, and PlatformHealth contract."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.adapters.persistence.authorization import make_effect_key
from backend.adapters.remediation.simulated import (
    AUTHORITATIVE_NOT_FOUND,
    PersistentSimulatedRemediation,
)
from backend.api.app import create_app
from backend.application.worker import OutboxWorker
from backend.contracts import (
    CommandRequest,
    InMemoryRemediation,
    ReceiptStatus,
    Remediation,
    RunContext,
    Scope,
)


def _ctx() -> RunContext:
    return RunContext(
        run_id="run-unit-1",
        scope=Scope(environment="unit", service="ledger"),
        as_of="2026-12-04T00:00:00Z",
        config_version="step9",
        adapter_profile="simulated",
        correlation_id="corr-1",
    )


def test_effect_key_is_deterministic_and_collision_resistant():
    k1 = make_effect_key("inc-1", "digest-a", "cmd-1")
    k2 = make_effect_key("inc-1", "digest-a", "cmd-1")
    k3 = make_effect_key("inc-2", "digest-a", "cmd-1")
    k4 = make_effect_key("inc-1", "digest-b", "cmd-1")
    k5 = make_effect_key("inc-1", "digest-a", "cmd-2")
    assert k1 == k2
    assert len({k1, k3, k4, k5}) == 4
    assert k1.startswith("eff-") and len(k1) == 68


def test_simulated_provider_persists_across_instances_and_supports_undo(tmp_path: Path):
    db = tmp_path / "sim-provider.db"
    p1 = PersistentSimulatedRemediation(db)
    assert isinstance(p1, Remediation)
    ctx = _ctx()
    key = make_effect_key("inc-1", "digest-a", "cmd-1")
    before = p1.lookup(key, ctx)
    assert before.status is ReceiptStatus.UNKNOWN and before.detail == AUTHORITATIVE_NOT_FOUND

    cmd = CommandRequest("reserve_action", "inc-1", "run-unit-1", target="ledger",
                         payload={"target": "ledger", "operation": "sim_revert"})
    receipt = p1.execute(cmd, key, 1, ctx)
    assert receipt.status is ReceiptStatus.APPLIED
    assert receipt.provider_ref is not None

    # Reopen from a brand-new instance simulating a restarted process.
    p2 = PersistentSimulatedRemediation(db)
    found = p2.lookup(key, ctx)
    assert found.status is ReceiptStatus.APPLIED and found.provider_ref == receipt.provider_ref
    assert p2.execution_count(key) == 1

    # Idempotent replay does not increment execution_count.
    replay = p2.execute(cmd, key, 2, ctx)
    assert replay.provider_ref == receipt.provider_ref
    assert p2.execution_count(key) == 1

    # Reversible undo transitions effect to compensated.
    undone = p2.undo(receipt, f"undo-{key}", ctx)
    assert undone.review_required is False and undone.receipt is not None
    assert p2.lookup(key, ctx).status is ReceiptStatus.COMPENSATED


def test_worker_rejects_non_simulated_provider():
    with pytest.raises(ValueError, match="Real remediation providers remain disabled"):
        OutboxWorker(None, None, InMemoryRemediation())  # type: ignore[arg-type]


def test_platform_health_matches_openapi_contract_in_memory_mode(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    client = TestClient(create_app())
    response = client.get("/api/v1/platform")
    assert response.status_code == 200
    body = response.json()
    for field in ("status", "durable_store", "telemetry_mode", "kill_switch_enabled", "alerts"):
        assert field in body
    assert isinstance(body["status"], str)
    assert body["durable_store"] is False
    assert isinstance(body["telemetry_mode"], str)
    assert body["kill_switch_enabled"] is True
    assert isinstance(body["alerts"], list)
    assert body["worker_status"] == "disabled-in-memory"
