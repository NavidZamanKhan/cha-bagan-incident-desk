import json
from pathlib import Path
import pytest
from backend.adapters.telemetry.normalize import normalize_requests
from backend.contracts.common import RunContext, Scope, TimeWindow
from backend.domain.signals.evaluation import evaluate_sli

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"

def run(scenario: str, policy: dict | None = None):
    data = json.loads((FIXTURES / f"scenario-{scenario}.compact.json").read_text(encoding="utf-8"))
    block = data["request_observations"]
    rows = tuple(dict(zip(block["columns"], r)) for r in block["rows"])
    window = TimeWindow(data["window"]["start"], data["window"]["end"])
    ctx = RunContext(f"run-{scenario}", Scope("fixture", service="payments-api"),
    data["window"]["end"], "cfg-1", "fixture", f"corr-{scenario}")
    obs, gaps = normalize_requests(rows, window, ctx)
    assert gaps == ()
    return evaluate_sli(obs, window, policy or {}, ctx)

def removed(sli, rule):
    return next(e.removed_total for e in sli.exclusions if e.rule == rule)

def what_if(sli, label):
    return next(c for c in sli.counterfactuals if c.label == label)

def tier(sli, n):
    return sli.tiers[n - 1]

def test_a_real_burn_142_but_long_window_unknown():
    sli = run("A")
    assert (sli.bad, sli.total) == (4260, 30000)
    t1 = tier(sli, 1)
    assert t1.burn_short == pytest.approx(142)
    assert t1.burn_long is None 
    assert t1.page_decision is None 

def test_b_dashboard_142_but_real_0_07_percent():
    sli = run("B")
    assert what_if(sli, "no exclusions (dashboard)").rate == pytest.approx(0.142)
    assert removed(sli, "canary-route") == 4242
    assert (sli.bad, sli.total) == (18, 25758)
    assert tier(sli, 1).burn_short == pytest.approx(0.7, abs=0.01)
    assert tier(sli, 1).page_decision is False 

def test_c_rate_limited_removed_and_counted():
    assert removed(run("C"), "mesh-local-rate-limit") == 9000

def test_d_retries_removed():
    sli = run("D")
    assert removed(sli, "retried-attempt") == 2400
    assert sli.bad == 1200

def test_e_only_12_real_failures():
    assert run("E").bad == 12

def test_objective_from_config_changes_burn():
    sli = run("A", {"objective": 0.99})
    assert tier(sli, 1).burn_short == pytest.approx(14.2)

def test_all_four_tiers_present_and_untestable_windows_unknown():
    sli = run("A")
    assert [t.tier_name for t in sli.tiers] == ["tier-1", "tier-2", "tier-3", "tier-4"]
    assert all(t.burn_short is None for t in sli.tiers[1:])

def test_budget_projected_for_30_days():
    b = run("A").budget
    assert b.horizon_s == 30 * 86400
    assert b.allowance == pytest.approx(259200) 
    assert b.spent == 4260