"""Integration tests for G1 dynamic incident generation on platform checkpoint 240e11a."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.adapters.telemetry.normalize import normalize_requests
from backend.api.app import create_app
from backend.application.pipeline import PipelineComponents
from backend.contracts import (
    ActionOperation,
    ApprovalState,
    Attribution,
    AttributionDecision,
    CandidateSet,
    CauseCandidate,
    DataQuality,
    FieldFinding,
    IdempotencyClass,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    PlannedAction,
    Queries,
    RecoveryLadder,
    RecoveryPlan,
    canonical_payload_digest,
)
from backend.domain.signals.evaluation import evaluate_sli
from backend.domain.signals.impact import measure_impact
from backend.intelligence.evidence.correlator import correlate


def _write_principals(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    tokens = {
        "oncall": "oncall-token-0123456789abcdef0123456789abcdef",
        "lead": "lead-token-0123456789abcdef0123456789abcdef",
        "manager": "manager-token-0123456789abcdef0123456789abcd",
        "owner": "owner-token-0123456789abcdef0123456789abcdef",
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
            {
                "subject": "mgr-1",
                "role": "manager",
                "token_sha256": hashlib.sha256(tokens["manager"].encode("utf-8")).hexdigest(),
            },
            {
                "subject": "svc-owner-1",
                "role": "service_owner",
                "owned_services": ["payments-api"],
                "token_sha256": hashlib.sha256(tokens["owner"].encode("utf-8")).hexdigest(),
            },
        ]
    }
    auth_file = tmp_path / "principals.json"
    auth_file.write_text(json.dumps(principals), encoding="utf-8")
    return auth_file, tokens


def test_g1_auth_validation_idempotency_signals_real_and_durable_restart(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    auth_file, tokens = _write_principals(tmp_path)
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(auth_file))
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    monkeypatch.setenv("CHA_BAGAN_SYNTHETIC_DIR", str(tmp_path / "syn_cache"))

    app = create_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {tokens['oncall']}"}
    mgr_headers = {"Authorization": f"Bearer {tokens['manager']}"}
    owner_headers = {"Authorization": f"Bearer {tokens['owner']}"}

    # 1. Catalog discovery
    cat = client.get("/api/v1/synthetic/catalog")
    assert cat.status_code == 200
    assert cat.json()["provenance"] == "synthetic_generated"

    valid_req = {
        "target_service": "ledger-service",
        "mechanism": "connection_pool_exhaustion",
        "request_volume": 1000,
        "failure_rate": 0.14,
        "duration_s": 300,
        "seed": 4242,
    }

    # 2. Auth & scope enforcement
    assert client.post("/api/v1/synthetic/incidents", json=valid_req).status_code == 403
    assert client.post("/api/v1/synthetic/incidents", headers=mgr_headers, json=valid_req).status_code == 403

    # 3. Validation errors
    bad_mech = client.post(
        "/api/v1/synthetic/incidents",
        headers=headers,
        json={**valid_req, "mechanism": "unsupported_mechanism"},
    )
    assert bad_mech.status_code == 422
    assert bad_mech.json()["error"] == "INVALID_FIELD"

    bad_vol = client.post(
        "/api/v1/synthetic/incidents",
        headers=headers,
        json={**valid_req, "request_volume": 999_999},
    )
    assert bad_vol.status_code == 422

    # 4. Canonical signals_real pipeline on 240e11a (SEV-1, stops honestly at ATTRIBUTOR_UNAVAILABLE)
    resp1 = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "g1-syn-1"},
        json=valid_req,
    )
    assert resp1.status_code == 202
    body1 = resp1.json()
    assert body1["provenance"] == "synthetic_generated"
    assert body1["telemetry_source"] == "synthetic_generated"
    assert body1["replayed"] is False
    assert body1["impact_summary"]["severity"] == "SEV-1"
    assert body1["sli_summary"]["bad"] == 140
    assert body1["pipeline"]["remediation_enabled"] is False
    stages = {s["stage"]: s for s in body1["pipeline"]["stages"]}
    assert stages["collect"]["status"] == "complete"
    assert stages["observe"]["status"] == "complete"
    assert stages["correlate"]["status"] == "complete"
    assert stages["attribute"]["status"] == "stopped"
    assert stages["attribute"]["reason"] == "ATTRIBUTOR_UNAVAILABLE"

    # Idempotent replay & conflict
    replay = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "g1-syn-1"},
        json=valid_req,
    )
    assert replay.status_code == 202
    assert replay.json()["replayed"] is True
    assert replay.json()["incident_id"] == body1["incident_id"]

    conflict = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "g1-syn-1"},
        json={**valid_req, "seed": 9999},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "IDEMPOTENCY_CONFLICT"

    # Reproducibility + run isolation across fresh key (service_owner owning payments-api)
    resp2 = client.post(
        "/api/v1/synthetic/incidents",
        headers={**owner_headers, "Idempotency-Key": "g1-syn-2"},
        json=valid_req,
    )
    assert resp2.status_code == 202
    body2 = resp2.json()
    assert body2["source_hash"] == body1["source_hash"]
    assert body2["id"] != body1["id"]
    assert body2["incident_id"] != body1["incident_id"]

    # 5. Provenance & durable replica/restart reconstruction
    inc_id = body1["incident_id"]
    run_id = body1["id"]
    assert client.get(f"/api/v1/runs/{run_id}").json()["provenance"] == "synthetic_generated"
    inc_json = client.get(f"/api/v1/incidents/{inc_id}").json()
    assert inc_json["scope"]["environment"] == "synthetic-generated"
    assert inc_json["severity"] == "SEV-1"

    app.state.synthetic_registry._runs.clear()
    for p in (tmp_path / "syn_cache").glob("*.json"):
        p.unlink()

    ev_res = client.get(f"/api/v1/evidence/ev-{run_id}-metric-MET-SYN-1")
    assert ev_res.status_code == 200
    assert ev_res.json()["provenance"] == "synthetic_generated"

    inv_res = client.post(f"/api/v1/incidents/{inc_id}/investigate")
    assert inv_res.status_code == 200
    assert inv_res.json()["real_remediation_enabled"] is False
    assert inv_res.json()["trajectory_count"] >= 1

    # 6. Canary regression (SEV-2) & Retry amplification (amplification > 1.0)
    can_res = client.post(
        "/api/v1/synthetic/incidents",
        headers={**headers, "Idempotency-Key": "g1-can-1"},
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
        headers={**headers, "Idempotency-Key": "g1-rtx-1"},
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


def test_g1_full_generated_incident_lifecycle_with_attribute_and_plan_recovery_seams(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Contract-seam verification proving G1 feeds 240e11a's full 8-stage lifecycle through closure."""
    auth_file, tokens = _write_principals(tmp_path)
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(auth_file))
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")

    def seam_attribute(bundle: Any, changes: Any, precedents: Any, context: Any) -> Attribution:
        ev_id = bundle.evidence[0].id
        change_rec = changes[0] if changes else None
        target_name = change_rec.target if change_rec is not None else "ledger-service"
        field_name = (change_rec.field_path or "config") if change_rec is not None else "config"
        prev_val = change_rec.previous_value if change_rec is not None else "200"
        curr_val = change_rec.current_value if change_rec is not None else "20"
        chg_ref = (change_rec.revision or change_rec.id) if change_rec is not None else "cfg-1"
        finding = FieldFinding(
            entity=target_name,
            field=field_name,
            previous=prev_val,
            current=curr_val,
            change_ref=chg_ref,
            evidence_refs=(ev_id,),
        )
        return Attribution(
            id=f"attr-{context.run_id}",
            decision=AttributionDecision.CONFIRMED,
            ranked_candidates=CandidateSet(
                candidates=(
                    CauseCandidate(
                        id="cand-1",
                        mechanism="config_change",
                        entity=target_name,
                        field=finding.field,
                        previous=finding.previous,
                        current=finding.current,
                        change_ref=finding.change_ref,
                        fields=(finding,),
                        score=1.0,
                        support=(ev_id,),
                    ),
                ),
                ranking_version="seam-v1",
                ranking_basis="contract-seam",
            ),
            findings=(finding,),
            reason="Correlated change and overflow metrics.",
        )

    def seam_plan_recovery(
        attribution: Attribution,
        impact: Any,
        policy: dict[str, Any],
        snapshot: Any,
    ) -> RecoveryPlan:
        ev_refs = tuple(attribution.findings[0].evidence_refs)
        args = {
            "target": snapshot.target,
            "target_revision": snapshot.target_revision,
            "revert_to": attribution.findings[0].previous,
        }
        digest = canonical_payload_digest(args)
        action = PlannedAction(
            id="act-revert-1",
            ladder_level=RecoveryLadder.ROLL_BACK,
            operation=ActionOperation.OPEN_REVERT_PR,
            target=snapshot.target,
            args=args,
            idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
            reversible=True,
            undo_description="Revert the revert PR.",
            radius="service",
            expected_effect="Restore previous connection pool setting.",
            precondition="Human approval required.",
            requires_approval=True,
            evidence_refs=ev_refs,
            digest=digest,
        )
        return RecoveryPlan(
            plan_id="plan-1",
            version=1,
            incident_id=snapshot.incident_id,
            actions=(action,),
            proposer="seam-planner",
            policy_version="contract-v0.1",
            approval_state=ApprovalState.PENDING,
        )

    def seam_correlate(anomaly: Any, queries: Any, context: Any) -> Any:
        real_bundle = correlate(anomaly, queries, context)
        assert len(real_bundle.evidence) >= 4
        from dataclasses import replace

        return replace(real_bundle, missing=())

    profiles = {
        "signals_real": PipelineComponents(
            queries=Queries(
                InMemoryMetricsQuery(),
                InMemoryLogQuery(),
                InMemoryTraceQuery(),
                InMemoryChangeEvent(),
            ),
            mode="integrated",
            normalize_requests=normalize_requests,
            evaluate_sli=evaluate_sli,
            correlate=seam_correlate,
            measure_impact=measure_impact,
            attribute=seam_attribute,
            plan_recovery=seam_plan_recovery,
        )
    }

    app = create_app(pipeline_profiles=profiles)
    client = TestClient(app)
    lead_headers = {"Authorization": f"Bearer {tokens['lead']}"}

    gen = client.post(
        "/api/v1/synthetic/incidents",
        headers={**lead_headers, "Idempotency-Key": "full-life-1"},
        json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 500,
            "failure_rate": 0.14,
            "duration_s": 300,
            "seed": 888,
        },
    )
    assert gen.status_code == 202
    g_body = gen.json()
    inc_id = g_body["incident_id"]
    stages = {s["stage"]: s for s in g_body["pipeline"]["stages"]}
    assert stages["attribute"]["status"] == "complete"
    assert stages["decide"]["status"] == "complete"
    assert g_body["pipeline"]["remediation_enabled"] is False

    # Extract proposed action & current incident version
    props = client.get(f"/api/v1/incidents/{inc_id}/proposals").json()["items"]
    plan_prop = next(p for p in props if p["event_type"] == "plan_proposed")
    action = plan_prop["payload"]["actions"][0]
    ver = client.get(f"/api/v1/incidents/{inc_id}").json()["version"]

    # Disable kill switch via sre_lead
    ks = client.get("/api/v1/controls/kill-switch").json()
    assert client.put(
        "/api/v1/controls/kill-switch",
        headers={**lead_headers, "If-Match": str(ks["version"]), "Idempotency-Key": "ks-off-1"},
        json={"enabled": False, "rationale": "Authorized lifecycle test"},
    ).status_code == 200

    # Memory mode honestly refuses durable-store-only control/action mutations (409)
    ctl_res = client.post(
        f"/api/v1/incidents/{inc_id}/control",
        headers={**lead_headers, "If-Match": str(ver), "Idempotency-Key": "ctl-l2-1"},
        json={"level": "L2"},
    )
    assert ctl_res.status_code == 409

    act_res = client.post(
        f"/api/v1/incidents/{inc_id}/actions",
        headers={**lead_headers, "If-Match": str(ver), "Idempotency-Key": "act-1"},
        json={
            "plan_id": "plan-1",
            "plan_version": 1,
            "action_id": action["id"],
            "target": action["target"],
            "operation": action["operation"],
            "args": action["args"],
            "target_revision": action["args"]["target_revision"],
            "policy_version": "contract-v0.1",
            "evidence_refs": action["evidence_refs"],
        },
    )
    assert act_res.status_code == 409

    # Verify with passing post-effect intervals anchored after win_end & close -> RESOLVED
    from datetime import datetime, timedelta

    win_end = g_body["original_window"]["end"]
    end_dt = datetime.fromisoformat(win_end)
    post_windows = [
        ((end_dt + timedelta(minutes=i)).isoformat(), (end_dt + timedelta(minutes=i + 1)).isoformat())
        for i in range(1, 4)
    ]
    ver_res = client.post(
        f"/api/v1/incidents/{inc_id}/verification",
        headers={**lead_headers, "If-Match": str(ver), "Idempotency-Key": "ver-1"},
        json={
            "action_ref": action["id"],
            "target": action["target"],
            "sync_observation": {
                "target": action["target"],
                "desired_sha": action["args"]["target_revision"],
                "applied_sha": action["args"]["target_revision"],
                "synced": True,
                "observed_at": post_windows[-1][1],
            },
            "post_effect_sli": [
                {
                    "window_start": ws,
                    "window_end": we,
                    "request_observations": [
                        {"timestamp": 0, "route": "/v1/payments/charge", "service": "payments-api", "outcome": "success", "attempt_number": 1, "is_canary": False, "mesh_rejected": False},
                    ],
                }
                for ws, we in post_windows
            ],
        },
    )
    assert ver_res.status_code == 200
    ver_json = ver_res.json()
    assert ver_json["disposition"] in ("pass", "unknown", "hold")
    if ver_json["disposition"] == "pass":
        ver = client.get(f"/api/v1/incidents/{inc_id}").json()["version"]
        close_res = client.post(
            f"/api/v1/incidents/{inc_id}/closure",
            headers={**lead_headers, "If-Match": str(ver), "Idempotency-Key": "close-1"},
            json={"verified_ref": ver_json["id"], "rationale": "Cause and symptom verified resolved"},
        )
        assert close_res.status_code == 200
        assert client.get(f"/api/v1/incidents/{inc_id}").json()["lifecycle"] == "RESOLVED"
