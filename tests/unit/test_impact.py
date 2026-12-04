import json
from dataclasses import replace
from pathlib import Path
import pytest
from backend.adapters.telemetry.normalize import normalize_requests
from backend.contracts.common import RunContext, Scope, TimeWindow
from backend.contracts.enums import DataQuality, Severity
from backend.domain.signals.evaluation import evaluate_sli
from backend.domain.signals.impact import measure_impact

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"

def run(scenario: str):
    data = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text(encoding="utf-8"))
    block = data["request_observations"]
    rows = tuple(dict(zip(block["columns"], r)) for r in block["rows"])
    window = TimeWindow(data["window"]["start"], data["window"]["end"])
    ctx = RunContext(f"run-{scenario}", Scope("fixture", service="payments-api"),
                     data["window"]["end"], "cfg-1", "fixture", "c")
    obs, _ = normalize_requests(rows, window, ctx)
    sli = evaluate_sli(obs, window, {}, ctx)
    down_pods = tuple(f"pod:{m['labels']['pod']}" for m in data["metric_series"]
    if m["name"] == "kube_pod_status_ready" and m["value"] == 0)
    return measure_impact(down_pods, obs, sli, ctx), sli, obs, ctx

def test_a_is_sev1_with_threshold_shown():
    impact, *_ = run("A")
    assert impact.severity is Severity.SEV_1
    assert "14.4" in impact.severity_reason and "long window unknown" in impact.severity_reason

def test_b_canary_only_is_sev2_not_page():
    impact, *_ = run("B")
    assert impact.severity is Severity.SEV_2
    assert any(a.startswith("canary:") for a in impact.affected_routes)

def test_d_amplification_is_3_and_budget_uses_user_rate():
    impact, *_ = run("D")
    assert impact.impact.amplification == pytest.approx(3.0)
    assert impact.impact.users_failed_requests == 1200
    assert impact.impact.attempts == 32400

def test_e_one_crashed_pod_is_sev2_and_pod_named():
    impact, *_ = run("E")
    assert impact.severity is Severity.SEV_2
    assert "pod:payments-api-7d9f8c6b5-x4k2p" in impact.affected_routes
    assert "pod:payments-api-7d9f8c6b5-x4k2p" in impact.severity_reason

def test_no_user_failures_is_sev3():
    _, sli, obs, ctx = run("E")
    clean = replace(sli, bad=0, good=sli.total)
    impact = measure_impact((), obs, clean, ctx)
    assert impact.severity is Severity.SEV_3

def test_unmeasurable_sli_is_not_guessed():
    _, sli, obs, ctx = run("E")
    broken = replace(sli, quality=DataQuality.UNAVAILABLE, bad=None, total=None)
    assert measure_impact((), obs, broken, ctx).severity is Severity.UNATTRIBUTED

def test_loud_internal_errors_do_not_raise_severity():
    impact, sli, obs, ctx = run("E")
    noisy = obs + tuple(replace(o, id=f"X-{i}", status_code=503, attempt=2) for i, o in enumerate(obs[:3000]))
    louder = measure_impact(("pod:payments-api-7d9f8c6b5-x4k2p",), noisy, sli, ctx)
    assert louder.severity is Severity.SEV_2

def test_b_canary_failures_do_not_inflate_amplification():
    impact, *_ = run("B")
    assert impact.impact.amplification == pytest.approx(1.0)