"""Integration tests for G7 R14 learning/supersession/reuse and G8 grounded PIR markdown."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.api.app import create_app
from backend.application.agent_bridge import build_fixture_queries
from backend.application.pipeline import PipelineComponents
from backend.application.sli_bridge import build_signals_sli_callables
from backend.contracts import (
    BudgetBasis,
    Contradiction,
    Correction,
    EffectReceipt,
    ErrorBudget,
    EvidenceGap,
    ImpactSummary,
    PostIncidentReview,
    Queries,
    ReceiptStatus,
    Scope,
    Verification,
    VerificationDisposition,
)
from backend.intelligence.agent.pir import format_pir_markdown, generate_post_incident_review
from backend.intelligence.evidence.correlator import correlate


DATASET = "corrected/scenario-A.compact.json"


def _write_principals(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    tokens = {
        "oncall": "oncall-token-0123456789abcdef0123456789abcdef",
        "lead": "lead-token-0123456789abcdef0123456789abcdef",
        "manager": "manager-token-0123456789abcdef0123456789abcdef",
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
                "subject": "observer-1",
                "role": "manager",
                "token_sha256": hashlib.sha256(tokens["manager"].encode("utf-8")).hexdigest(),
            },
        ]
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    auth_file = tmp_path / "principals.json"
    auth_file.write_text(json.dumps(principals), encoding="utf-8")
    return auth_file, tokens


def _build_fixture_app(tmp_path: Path, monkeypatch: Any, *, labels_file: Path | None = None) -> tuple[TestClient, dict[str, str]]:
    auth_file, tokens = _write_principals(tmp_path)
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(auth_file))
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_SYNTHETIC_DIR", str(tmp_path / "syn_cache"))
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    if labels_file is not None:
        monkeypatch.setenv("CHA_BAGAN_EVALUATION_LABELS_FILE", str(labels_file))
    else:
        monkeypatch.delenv("CHA_BAGAN_EVALUATION_LABELS_FILE", raising=False)

    fixture = json.loads((Path("fixtures") / DATASET).read_text(encoding="utf-8"))
    source = build_fixture_queries(fixture, DATASET)
    normalize, evaluate = build_signals_sli_callables()
    app = create_app(
        {
            "signals_real": PipelineComponents(
                queries=Queries(
                    source.metrics,
                    source.logs,
                    source.traces,
                    FixtureChangeEventAdapter.from_fixture_dict(fixture),
                ),
                mode="integrated",
                normalize_requests=normalize,
                evaluate_sli=evaluate,
                correlate=correlate,
            )
        }
    )
    return TestClient(app), tokens


def _pir_from_api_payload(payload: dict[str, Any]) -> PostIncidentReview:
    """Reconstruct a PostIncidentReview contract DTO from GET /review JSON."""
    impact_raw = payload.get("impact")
    impact = ImpactSummary(**impact_raw) if impact_raw is not None else None

    budget_raw = payload.get("budget")
    budget = (
        ErrorBudget(
            horizon_s=budget_raw["horizon_s"],
            allowance=budget_raw["allowance"],
            spent=budget_raw["spent"],
            remaining=budget_raw["remaining"],
            basis=BudgetBasis(budget_raw["basis"]),
        )
        if budget_raw is not None
        else None
    )

    actions = tuple(
        EffectReceipt(
            command_id=item["command_id"],
            status=ReceiptStatus(item["status"]),
            effect_key=item["effect_key"],
            target=item["target"],
            before=item.get("before"),
            after=item.get("after"),
            provider_ref=item.get("provider_ref"),
            applied_at=item.get("applied_at"),
            evidence_refs=tuple(item.get("evidence_refs", ())),
        )
        for item in payload.get("actions", ())
    )

    ver_raw = payload.get("verification")
    verification = (
        Verification(
            id=ver_raw["id"],
            action_ref=ver_raw["action_ref"],
            cause_removed=ver_raw["cause_removed"],
            symptom_resolved=ver_raw["symptom_resolved"],
            hold_start=ver_raw["hold_start"],
            hold_end=ver_raw["hold_end"],
            coverage=ver_raw["coverage"],
            sli_refs=tuple(ver_raw.get("sli_refs", ())),
            disposition=VerificationDisposition(ver_raw["disposition"]),
            sync_ref=ver_raw.get("sync_ref"),
            remaining_gap=ver_raw.get("remaining_gap"),
        )
        if ver_raw is not None
        else None
    )

    corrections = tuple(
        Correction(
            id=item["id"],
            scope=Scope(**item["scope"]),
            before=dict(item["before"]),
            after=dict(item["after"]),
            evidence_refs=tuple(item.get("evidence_refs", ())),
            reviewer=item["reviewer"],
            rationale=item["rationale"],
            feature_signature=item["feature_signature"],
            version=item["version"],
            valid_from=item["valid_from"],
            supersedes=item.get("supersedes"),
        )
        for item in payload.get("corrections", ())
    )

    return PostIncidentReview(
        incident_id=payload["incident_id"],
        run_id=payload["run_id"],
        timeline_event_ids=tuple(payload.get("timeline_event_ids", ())),
        impact=impact,
        budget=budget,
        causal_narrative=payload["causal_narrative"],
        gaps=tuple(payload.get("gaps", ())),
        actions=actions,
        verification=verification,
        corrections=corrections,
        evidence_refs=tuple(payload.get("evidence_refs", ())),
    )


def test_r14_correction_supersession_and_calibration_exclusion(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify R14 auth, If-Match, Idempotency-Key, supersession, and calibration exclusions."""
    client, tokens = _build_fixture_app(tmp_path, monkeypatch)

    # 1. Start first fixture run
    run1 = client.post(
        "/api/v1/runs",
        json={"dataset_ref": DATASET},
        headers={"Idempotency-Key": f"r14-run1-{uuid4()}"},
    )
    assert run1.status_code == 202, run1.text
    inc1 = run1.json()["incident_id"]

    lr1 = client.get(f"/api/v1/incidents/{inc1}/learning").json()
    review1 = lr1["learning_review"]
    assert review1["evidence_path_valid"] is True
    baseline = next(opt for opt in review1["options"] if opt["ref"] == review1["baseline_ref"])
    preferred = next(opt for opt in review1["options"] if opt["gap"] == "TRACE_NOT_FOUND")
    assert preferred["ref"] != baseline["ref"]

    # 2. Enforce RBAC, If-Match, and Idempotency-Key on POST /corrections
    body = {
        "before_ref": baseline["ref"],
        "after_ref": preferred["ref"],
        "rationale": "Missing trace leaves mechanism unresolved.",
        "evidence_refs": preferred["evidence_refs"],
    }
    oncall_headers = {
        "Authorization": f"Bearer {tokens['oncall']}",
        "If-Match": str(lr1["incident_version"]),
        "Idempotency-Key": f"corr-key-{uuid4()}",
    }
    assert (
        client.post(
            f"/api/v1/incidents/{inc1}/corrections",
            json=body,
            headers={**oncall_headers, "Authorization": ""},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/incidents/{inc1}/corrections",
            json=body,
            headers={**oncall_headers, "Authorization": f"Bearer {tokens['manager']}"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/incidents/{inc1}/corrections",
            json=body,
            headers={**oncall_headers, "If-Match": "999"},
        ).status_code
        == 409
    )

    created = client.post(
        f"/api/v1/incidents/{inc1}/corrections",
        json=body,
        headers=oncall_headers,
    )
    assert created.status_code == 201, created.text
    corr1 = created.json()

    # Idempotent replay returns identical correction; conflicting payload returns 409
    replay_corr = client.post(
        f"/api/v1/incidents/{inc1}/corrections",
        json=body,
        headers=oncall_headers,
    )
    assert replay_corr.status_code == 201 and replay_corr.json() == corr1
    assert (
        client.post(
            f"/api/v1/incidents/{inc1}/corrections",
            json={**body, "rationale": "Altered rationale"},
            headers=oncall_headers,
        ).status_code
        == 409
    )

    # 3. Second run with matching scope reuses corr1
    run2 = client.post(
        "/api/v1/runs",
        json={"dataset_ref": DATASET},
        headers={"Idempotency-Key": f"r14-run2-{uuid4()}"},
    )
    assert run2.status_code == 202
    inc2 = run2.json()["incident_id"]
    lr2 = client.get(f"/api/v1/incidents/{inc2}/learning").json()["learning_review"]
    assert lr2["correction_ref"] == corr1["id"]
    assert lr2["selected_ref"] != lr2["baseline_ref"]

    # 4. Held-out evaluation without labels file reports None metrics
    eval_res = client.get("/api/v1/evaluation")
    assert eval_res.status_code == 200
    eval_metrics = eval_res.json()["metrics"]
    assert eval_metrics["attribution_precision"] is None
    assert eval_metrics["correct_abstention_rate"] is None

    # 5. Supersession by sre_lead restores baseline on subsequent runs
    latest_ver = client.get(f"/api/v1/incidents/{inc1}/learning").json()["incident_version"]
    sup_res = client.post(
        f"/api/v1/incidents/{inc1}/corrections",
        json={
            "before_ref": preferred["ref"],
            "after_ref": baseline["ref"],
            "rationale": "Restore baseline priority.",
            "evidence_refs": baseline["evidence_refs"],
            "supersedes": corr1["id"],
        },
        headers={
            "Authorization": f"Bearer {tokens['lead']}",
            "If-Match": str(latest_ver),
            "Idempotency-Key": f"corr-sup-{uuid4()}",
        },
    )
    assert sup_res.status_code == 201, sup_res.text
    corr2 = sup_res.json()
    assert corr2["supersedes"] == corr1["id"]

    # G8: Verify PIR markdown on inc1 preserves both corrections in history order & None fields
    pir_resp = client.get(f"/api/v1/incidents/{inc1}/review")
    assert pir_resp.status_code == 200
    pir_dto = _pir_from_api_payload(pir_resp.json())
    assert pir_dto.verification is None
    assert [c.id for c in pir_dto.corrections] == [corr1["id"], corr2["id"]]

    md = format_pir_markdown(pir_dto)
    assert f"# Post-Incident Review: {pir_dto.incident_id}" in md
    assert pir_dto.run_id in md
    assert "Unknown" in md
    assert f"`{corr1['before']['ref']}` -> `{corr1['after']['ref']}`" in md
    assert f"`{corr2['before']['ref']}` -> `{corr2['after']['ref']}`" in md
    assert f"supersedes: `{corr1['id']}`" in md
    # History order check: corr1 appears before corr2
    assert md.index(corr1["id"]) < md.index(corr2["id"])

    run3 = client.post(
        "/api/v1/runs",
        json={"dataset_ref": DATASET},
        headers={"Idempotency-Key": f"r14-run3-{uuid4()}"},
    )
    assert run3.status_code == 202
    inc3 = run3.json()["incident_id"]
    lr3 = client.get(f"/api/v1/incidents/{inc3}/learning").json()["learning_review"]
    assert lr3["selected_ref"] == lr3["baseline_ref"]
    assert lr3["correction_ref"] is None


def test_r14_synthetic_scope_reuse_and_non_override(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify R14 correction creation, scope-matched reuse, and non-override across synthetic runs."""
    mode = {"gaps": "both"}

    def _correlate_with_synthetic_gaps(anomaly, queries, context):
        bundle = correlate(anomaly, queries, context)
        if mode["gaps"] == "none" or len(bundle.evidence) < 2:
            return bundle
        ev0, ev1 = bundle.evidence[0], bundle.evidence[1]
        if mode["gaps"] == "single":
            missing = (
                EvidenceGap("SPAN_TIMING_UNMEASURED", "trace", "Timing gap", False, (ev0.id,)),
            )
            return replace(bundle, missing=missing)

        missing = (
            EvidenceGap("SPAN_TIMING_UNMEASURED", "trace", "Timing gap", False, (ev0.id,)),
            EvidenceGap("TRACE_NOT_FOUND", "trace", "Missing trace", False, (ev1.id,)),
        )
        contradictions = (
            (Contradiction("c1", "Conflicting span evidence", (ev1.id,), "Disputed"),)
            if mode["gaps"] == "contradicted"
            else ()
        )
        return replace(bundle, missing=missing, contradictions=contradictions)

    monkeypatch.setattr("backend.application.synthetic.correlate", _correlate_with_synthetic_gaps)
    client, tokens = _build_fixture_app(tmp_path, monkeypatch)
    oncall_auth = {"Authorization": f"Bearer {tokens['oncall']}"}

    def _create_synthetic(seed: int) -> dict[str, Any]:
        resp = client.post(
            "/api/v1/synthetic/incidents",
            headers={**oncall_auth, "Idempotency-Key": f"syn-{seed}-{uuid4()}"},
            json={
                "target_service": "ledger-service",
                "mechanism": "connection_pool_exhaustion",
                "request_volume": 400,
                "failure_rate": 0.15,
                "duration_s": 300,
                "seed": seed,
            },
        )
        assert resp.status_code == 202, resp.text
        return resp.json()

    # 1. First synthetic run (payments-api / /v1/payments/charge) + correction
    syn1 = _create_synthetic(seed=42)
    inc1 = syn1["incident_id"]
    lr1 = client.get(f"/api/v1/incidents/{inc1}/learning").json()
    rev1 = lr1["learning_review"]
    assert rev1["scope"]["environment"] == "synthetic-generated"
    assert rev1["scope"]["service"] == "payments-api"
    assert rev1["scope"]["route"] == "/v1/payments/charge"

    baseline = next(opt for opt in rev1["options"] if opt["ref"] == rev1["baseline_ref"])
    preferred = next(opt for opt in rev1["options"] if opt["gap"] == "TRACE_NOT_FOUND")
    corr_resp = client.post(
        f"/api/v1/incidents/{inc1}/corrections",
        json={
            "before_ref": baseline["ref"],
            "after_ref": preferred["ref"],
            "rationale": "Prefer trace gap on synthetic payments-api charge route.",
            "evidence_refs": preferred["evidence_refs"],
        },
        headers={
            **oncall_auth,
            "If-Match": str(lr1["incident_version"]),
            "Idempotency-Key": f"syn-corr-{uuid4()}",
        },
    )
    assert corr_resp.status_code == 201, corr_resp.text
    corr_id = corr_resp.json()["id"]

    # 2. Second synthetic run with different seed, same scope -> reuses correction
    syn2 = _create_synthetic(seed=99)
    inc2 = syn2["incident_id"]
    lr2 = client.get(f"/api/v1/incidents/{inc2}/learning").json()["learning_review"]
    assert lr2["correction_ref"] == corr_id
    assert lr2["selected_ref"] != lr2["baseline_ref"]
    assert next(opt for opt in lr2["options"] if opt["ref"] == lr2["selected_ref"])["gap"] == "TRACE_NOT_FOUND"

    # 3. Non-override when current evidence lacks preferred option
    mode["gaps"] = "single"
    syn3 = _create_synthetic(seed=101)
    lr3 = client.get(f"/api/v1/incidents/{syn3['incident_id']}/learning").json()["learning_review"]
    assert lr3["selected_ref"] == lr3["baseline_ref"]
    assert lr3["correction_ref"] is None

    # 4. Non-override when current evidence contradicts the option
    mode["gaps"] = "contradicted"
    syn4 = _create_synthetic(seed=102)
    lr4 = client.get(f"/api/v1/incidents/{syn4['incident_id']}/learning").json()["learning_review"]
    assert lr4["selected_ref"] == lr4["baseline_ref"]
    assert lr4["correction_ref"] is None

    # 5. G8 PIR markdown on synthetic run: grounded citations & Unknown for None fields
    pir_syn = client.get(f"/api/v1/incidents/{inc1}/review")
    assert pir_syn.status_code == 200
    pir_dto = _pir_from_api_payload(pir_syn.json())
    md = format_pir_markdown(pir_dto)
    assert f"# Post-Incident Review: {pir_dto.incident_id}" in md
    assert pir_dto.run_id in md
    assert corr_id in md
    assert "Unknown" in md
    assert "ev-ungrounded-fake" not in md


def test_format_pir_markdown_preserves_none_and_never_invents_citations() -> None:
    """Verify format_pir_markdown renders Unknown for None fields and never coerces None to 0."""
    review = PostIncidentReview(
        incident_id="inc-g8-none",
        run_id="run-g8-none",
        timeline_event_ids=("evt-1",),
        impact=ImpactSummary(
            observed="Elevated 5xx on /payments",
            potential="Checkout degradation",
            users_failed_requests=None,
            attempts=None,
            merchant_count=None,
            amplification=None,
        ),
        budget=ErrorBudget(
            horizon_s=3600,
            allowance=None,
            spent=None,
            remaining=None,
            basis=BudgetBasis.MEASURED,
        ),
        causal_narrative="Incident inc-g8-none observed 5xx spike.",
        gaps=("MISSING_VERIFICATION",),
        actions=(),
        verification=None,
        corrections=(),
        evidence_refs=("ev-verified-1",),
    )

    md = format_pir_markdown(review)
    assert "**Users / Failed Requests:** Unknown" in md
    assert "**Attempts:** Unknown" in md
    assert "**Merchant Count:** Unknown" in md
    assert "**Amplification:** Unknown" in md
    assert "**Allowance:** Unknown" in md
    assert "**Spent:** Unknown" in md
    assert "**Remaining:** Unknown" in md
    assert "**Cause Removed:** Unknown" in md
    assert "**Symptom Resolved:** Unknown" in md
    assert "**Disposition:** Unknown" in md
    assert "**Remaining Gap:** Unknown" in md
    assert "- `ev-verified-1`" in md
    assert "Users / Failed Requests:** 0" not in md
    assert "Remaining:** 0" not in md


def test_r14_evaluation_labels_exclude_corrected_and_reused_runs(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify CHA_BAGAN_EVALUATION_LABELS_FILE excludes corrected/reused runs from metrics."""
    # First obtain the deterministic source_hash of a synthetic run
    probe_client, probe_tokens = _build_fixture_app(tmp_path / "probe", monkeypatch)
    syn_probe = probe_client.post(
        "/api/v1/synthetic/incidents",
        headers={
            "Authorization": f"Bearer {probe_tokens['oncall']}",
            "Idempotency-Key": f"probe-{uuid4()}",
        },
        json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 400,
            "failure_rate": 0.15,
            "duration_s": 300,
            "seed": 42,
        },
    )
    assert syn_probe.status_code == 202
    syn_hash = syn_probe.json()["source_hash"]
    fixture_hash = hashlib.sha256((Path("fixtures") / DATASET).read_bytes()).hexdigest()

    labels_file = tmp_path / "eval_labels.json"
    labels_file.write_text(
        json.dumps(
            {
                "dataset_version": "r14-heldout-v1",
                "labels": {
                    fixture_hash: {"cause_key": "0" * 64, "should_abstain": False},
                    syn_hash: {"cause_key": "0" * 64, "should_abstain": False},
                },
            }
        ),
        encoding="utf-8",
    )

    client, tokens = _build_fixture_app(tmp_path / "eval", monkeypatch, labels_file=labels_file)

    # Run fixture and record a correction on it -> excluded by learning
    r_fix = client.post(
        "/api/v1/runs",
        json={"dataset_ref": DATASET},
        headers={"Idempotency-Key": f"eval-fix-{uuid4()}"},
    )
    assert r_fix.status_code == 202
    inc_fix = r_fix.json()["incident_id"]
    lr_fix = client.get(f"/api/v1/incidents/{inc_fix}/learning").json()
    rev_fix = lr_fix["learning_review"]
    baseline = next(opt for opt in rev_fix["options"] if opt["ref"] == rev_fix["baseline_ref"])
    preferred = next(opt for opt in rev_fix["options"] if opt["gap"] == "TRACE_NOT_FOUND")
    corr = client.post(
        f"/api/v1/incidents/{inc_fix}/corrections",
        json={
            "before_ref": baseline["ref"],
            "after_ref": preferred["ref"],
            "rationale": "Exclude corrected run from held-out calibration.",
            "evidence_refs": preferred["evidence_refs"],
        },
        headers={
            "Authorization": f"Bearer {tokens['oncall']}",
            "If-Match": str(lr_fix["incident_version"]),
            "Idempotency-Key": f"eval-corr-{uuid4()}",
        },
    )
    assert corr.status_code == 201

    # Run uncorrected synthetic incident -> included in held-out evaluation
    r_syn = client.post(
        "/api/v1/synthetic/incidents",
        headers={
            "Authorization": f"Bearer {tokens['oncall']}",
            "Idempotency-Key": f"eval-syn-{uuid4()}",
        },
        json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 400,
            "failure_rate": 0.15,
            "duration_s": 300,
            "seed": 42,
        },
    )
    assert r_syn.status_code == 202

    eval_res = client.get("/api/v1/evaluation")
    assert eval_res.status_code == 200
    payload = eval_res.json()
    assert payload["dataset_version"] == "r14-heldout-v1"
    metrics = payload["metrics"]
    assert metrics["labelled_runs_excluded_by_learning"] == 1
    assert metrics["total_runs"] == 2

