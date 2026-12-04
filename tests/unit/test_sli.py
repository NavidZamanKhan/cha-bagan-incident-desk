from pathlib import Path
import pytest
from backend.adapters.telemetry.fixture_loader import load_scenario
from backend.domain.signals.sli import ExclusionRule, evaluate_sli

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"

RULES = [
    ExclusionRule("canary-route", {"is_canary": True}),
    ExclusionRule("mesh-local-rate-limit", {"mesh_rejected": True}),
    ExclusionRule("retried-attempt", {"attempt_number_gt": 1}),
]

def run(scenario: str, objective: float = 0.999):
    data = load_scenario(FIXTURES / f"scenario-{scenario}.compact.json")
    return evaluate_sli(data.requests, RULES, objective)

def removed(result, rule_id: str) -> int:
    return next(e.removed_total for e in result.exclusions if e.rule_id == rule_id)

def test_a_nothing_excluded_burn_142() -> None:
    r = run("A")
    assert (r.user_visible.bad, r.user_visible.total) == (4260, 30000)
    assert r.burn_rate == pytest.approx(142)

def test_b_canary_removed_real_rate_is_tiny() -> None:
    r = run("B")
    assert r.raw.rate == pytest.approx(0.142)
    assert removed(r, "canary-route") == 4242
    assert (r.user_visible.bad, r.user_visible.total) == (18, 25758)
    assert r.burn_rate == pytest.approx(0.7, abs=0.01)
    canary = next(e for e in r.exclusions if e.rule_id == "canary-route")
    assert canary.rate_without_this_rule == pytest.approx(0.142)

def test_c_rate_limited_requests_removed() -> None:
    r = run("C")
    assert removed(r, "mesh-local-rate-limit") == 9000
    assert (r.user_visible.bad, r.user_visible.total) == (105, 21000)

def test_d_retries_counted_once() -> None:
    r = run("D")
    assert removed(r, "retried-attempt") == 2400
    assert (r.user_visible.bad, r.user_visible.total) == (1200, 30000)
    assert r.burn_rate == pytest.approx(40)

def test_e_one_pod_no_real_burn() -> None:
    r = run("E")
    assert (r.user_visible.bad, r.user_visible.total) == (12, 30000)

def test_changing_objective_recomputes() -> None:
    assert run("A", objective=0.99).burn_rate == pytest.approx(14.2)