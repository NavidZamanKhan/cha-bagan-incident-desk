"""Integration tests for G1/G3 synthetic generation API + R14 preservation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.api.app import create_app


def _write_principals(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    tokens = {
        "oncall": "oncall-token-0123456789abcdef0123456789abcdef",
        "lead": "lead-token-0123456789abcdef0123456789abcdef",
    }
    principals = {
        "principals": [
            {
                "subject": "sre-oncall-1",
                "role": "sre_on_call",
                "token_sha256": hashlib.sha256(tokens["oncall"].encode("utf-8")).hexdigest(),
            },
            {
                "subject": "sre-lead-1",
                "role": "sre_lead",
                "token_sha256": hashlib.sha256(tokens["lead"].encode("utf-8")).hexdigest(),
            },
        ]
    }
    auth_file = tmp_path / "principals.json"
    auth_file.write_text(json.dumps(principals), encoding="utf-8")
    return auth_file, tokens


def test_synthetic_api_auth_validation_idempotency_and_pipeline(tmp_path: Path, monkeypatch: Any) -> None:
    auth_file, tokens = _write_principals(tmp_path)
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(auth_file))
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_SYNTHETIC_DIR", str(tmp_path / "syn_cache"))

    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {tokens['oncall']}"}

    # 1. Catalog discovery
    cat = client.get("/api/v1/synthetic/catalog")
    assert cat.status_code == 200
    assert cat.json()["provenance"] == "synthetic_generated"

    # 2. Auth enforcement (403 without bearer token)
    unauth = client.post(
        "/api/v1/synthetic/incidents",
        json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 500,
            "failure_rate": 0.14,
            "duration_s": 300,
            "seed": 42,
        },
    )
    assert unauth.status_code == 403

    # 3. Validation error (422 for unsupported mechanism & out-of-bounds volume)
    bad_mech = client.post(
        "/api/v1/synthetic/incidents",
        headers=headers,
        json={
            "target_service": "ledger-service",
            "mechanism": "unsupported_mechanism",
            "request_volume": 500,
            "failure_rate": 0.14,
            "duration_s": 300,
        },
    )
    assert bad_mech.status_code == 422
    assert bad_mech.json()["error"] == "INVALID_FIELD"

    bad_vol = client.post(
        "/api/v1/synthetic/incidents",
        headers=headers,
        json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 999_999,
            "failure_rate": 0.14,
            "duration_s": 300,
        },
    )
    assert bad_vol.status_code == 422

    # 4. Generate connection_pool_exhaustion incident with Idempotency-Key
    req_body = {
        "target_service": "ledger-service",
        "mechanism": "connection_pool_exhaustion",
        "request_volume": 1000,
        "failure_rate": 0.14,
        "duration_s": 300,
        "seed": 4242,
    }
    resp1 = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-req-1"},
        json=req_body,
    )
    assert resp1.status_code == 202
    body1 = resp1.json()
    assert body1["provenance"] == "synthetic_generated"
    assert body1["replayed"] is False
    assert body1["impact_summary"]["severity"] == "SEV-1"
    assert body1["sli_summary"]["bad"] == 140
    assert body1["pipeline"]["remediation_enabled"] is False
    assert body1["learning_review"] is not None

    # Idempotent replay
    resp1_replay = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-req-1"},
        json=req_body,
    )
    assert resp1_replay.status_code == 202
    assert resp1_replay.json()["replayed"] is True
    assert resp1_replay.json()["incident_id"] == body1["incident_id"]

    # Conflict on same Idempotency-Key with different payload
    resp_conflict = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-req-1"},
        json={**req_body, "seed": 9999},
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"

    # Reproducibility + run isolation: same seed + fresh key -> identical source_hash, new run_id & incident_id
    resp2 = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-req-2"},
        json=req_body,
    )
    assert resp2.status_code == 202
    body2 = resp2.json()
    assert body2["source_hash"] == body1["source_hash"]
    assert body2["id"] != body1["id"]
    assert body2["incident_id"] != body1["incident_id"]

    # 5. Incident projection, evidence lookup, R14 learning/review, and durable reconstruction
    inc_id = body1["incident_id"]
    run_id = body1["id"]

    run_res = client.get(f"/api/v1/runs/{run_id}")
    assert run_res.status_code == 200
    assert run_res.json()["provenance"] == "synthetic_generated"

    inc_res = client.get(f"/api/v1/incidents/{inc_id}")
    assert inc_res.status_code == 200
    inc_json = inc_res.json()
    assert inc_json["scope"]["environment"] == "synthetic-generated"
    assert inc_json["severity"] == "SEV-1"
    version_before_gets = inc_json["version"]

    # Simulate process restart / second API replica by clearing in-memory LRU cache & synthetic cache dir
    app.state.synthetic_registry._runs.clear()
    for p in (tmp_path / "syn_cache").glob("*.json"):
        p.unlink()

    ev_res = client.get(f"/api/v1/evidence/ev-{run_id}-metric-MET-SYN-1")
    assert ev_res.status_code == 200
    assert ev_res.json()["provenance"] == "synthetic_generated"

    # G3 Read-Only Brief
    brief_res = client.get(f"/api/v1/incidents/{inc_id}/brief")
    assert brief_res.status_code == 200
    brief_json = brief_res.json()
    assert brief_json["provenance"] == "synthetic_generated"
    assert brief_json["generated_by"] == "deterministic"
    assert "ATTRIBUTOR_UNAVAILABLE" in " ".join(brief_json["uncertainty"]) or brief_json["cause"]

    # G5 Read-Only Recommendations (separates advisory eligibility from execution authorization)
    rec_res = client.get(f"/api/v1/incidents/{inc_id}/recommendations")
    assert rec_res.status_code == 200
    rec_json = rec_res.json()
    assert rec_json["real_remediation_enabled"] is False
    assert len(rec_json["recommendations"]) >= 1
    first_rec = rec_json["recommendations"][0]
    assert first_rec["execution_authorized"] is False
    assert first_rec["real_remediation_enabled"] is False
    assert "REAL_REMEDIATION_DISABLED" in first_rec["execution_blockers"]

    # G6 Read-Only Measured Analytics & Topology
    ana_res = client.get(f"/api/v1/incidents/{inc_id}/analytics")
    assert ana_res.status_code == 200
    ana_json = ana_res.json()
    assert ana_json["provenance"] == "synthetic_generated"
    assert len(ana_json["time_series"]) >= 1
    assert any(edge["observation_type"] == "observed" for edge in ana_json["topology"]["edges"])

    # Verify all GET endpoints remained strictly read-only (no event stream mutations)
    assert client.get(f"/api/v1/incidents/{inc_id}").json()["version"] == version_before_gets

    # G4 Authenticated Interactive Investigation (403 without token, 200 with operator token + question)
    unauth_inv = client.post(f"/api/v1/incidents/{inc_id}/investigate")
    assert unauth_inv.status_code == 403

    inv_res = client.post(
        f"/api/v1/incidents/{inc_id}/investigate",
        headers=headers,
        json={
            "question": "Check whether maxConnections changed before the 503 errors.",
            "focus": "changes",
        },
    )
    assert inv_res.status_code == 200
    inv_json = inv_res.json()
    assert inv_json["real_remediation_enabled"] is False
    assert inv_json["trajectory_count"] >= 1
    assert inv_json["question"] == "Check whether maxConnections changed before the 503 errors."
    assert inv_json["focus"] == "changes"
    assert inv_json["requested_by"] == "sre-oncall-1"
    assert "learning_review" in inv_json

    learn_res = client.get(f"/api/v1/incidents/{inc_id}/learning")
    assert learn_res.status_code == 200
    assert learn_res.json()["learning_review"] is not None

    pir_res = client.get(f"/api/v1/incidents/{inc_id}/review?include_markdown=true")
    assert pir_res.status_code == 200
    assert pir_res.json()["incident_id"] == inc_id
    assert "markdown" in pir_res.json()

    eval_res = client.get("/api/v1/evaluation")
    assert eval_res.status_code == 200

    # 6. Canary regression vs Retry amplification via API
    can_res = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-canary-1"},
        json={
            "target_service": "kyc-service",
            "mechanism": "canary_regression",
            "request_volume": 1000,
            "failure_rate": 1.0,
            "duration_s": 300,
            "seed": 55,
        },
    )
    assert can_res.status_code == 202
    assert can_res.json()["impact_summary"]["severity"] == "SEV-2"

    rtx_res = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "syn-retry-1"},
        json={
            "target_service": "fx-rates-service",
            "mechanism": "retry_amplification",
            "request_volume": 1000,
            "failure_rate": 0.04,
            "duration_s": 300,
            "seed": 77,
        },
    )
    assert rtx_res.status_code == 202
    assert rtx_res.json()["impact_summary"]["amplification"] > 1.0
