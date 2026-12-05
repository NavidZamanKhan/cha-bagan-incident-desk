import json
from pathlib import Path
from backend.domain.signals import series_sli as S
from backend.domain.signals.rule_export import prometheus_rules
from backend.domain.signals.series import (
    SliMinutes, evaluate_tiers, increments, select, timeslice_budget, window,
)

ADV = Path(__file__).resolve().parents[2] / "fixtures" / "advanced"
AVAIL, LATENCY = 0.999, 0.99
GAP = (3920, 3921)

def counters(scenario):
    return json.loads((ADV / f"scenario-{scenario}.json").read_text(encoding="utf-8"))["counters"]

def last(c):
    return len(c[0]["values"]) - 1

def statuses(sli, end, objective):
    return {t.tier: t.status for t in evaluate_tiers(sli, end, objective)}

def pages(sli, end, objective):
    return any(t.status == "page" for t in evaluate_tiers(sli, end, objective))

def test_reset_is_not_negative_traffic():
    pod = select(counters("N"), "istio_requests_total", pod="payments-api-7d9f8c6b5-x4k2p")[0]["values"]
    inc = increments(pod)
    assert all(x is None or x >= 0 for x in inc)
    assert inc[3420] == pod[3420] 

def test_gap_stays_unknown_and_nothing_is_lost():
    values = [0, 10, None, None, 40, 45]
    inc = increments(values)
    assert inc == [None, 10, None, None, 30, 5]
    assert sum(x for x in inc if x) == 45

def test_scrape_gap_gives_no_data_not_ok():
    av = S.availability(counters("N"), "payments-api")
    st = statuses(av, GAP[1], AVAIL)
    assert st["1h/5m"] == "no_data" and st["6h/30m"] == "no_data"
    assert "ok" not in (st["1h/5m"], st["6h/30m"])

def test_long_window_needs_full_history():
    av = S.availability(counters("N"), "payments-api")
    assert statuses(av, 1000, AVAIL)["3d/6h"] == "not_enough_history"

def test_all_four_tiers_evaluated_over_72h():
    c = counters("I")
    av = S.availability(c, "payments-api")
    tiers = evaluate_tiers(av, last(c), AVAIL)
    assert [t.tier for t in tiers] == ["1h/5m", "6h/30m", "1d/2h", "3d/6h"]
    assert all(t.status == "ok" for t in tiers)

def test_merchant_failing_inside_a_healthy_total():
    c = counters("N")
    end = last(c)
    assert not pages(S.availability(c, "payments-api"), end, AVAIL)
    merchant = S.merchant(c, "M-1007")
    assert pages(merchant, end, AVAIL)
    w = window(merchant, end, 30)
    assert w.total > 0 and w.bad == w.total 

def test_low_traffic_route_is_guarded_not_paged():
    c = counters("I")
    payout = S.availability(c, "payments-api", route="/v1/payments/payout")
    tiers = evaluate_tiers(payout, last(c), AVAIL)
    assert not any(t.status == "page" for t in tiers)
    assert any(t.status == "low_traffic" for t in tiers)

def test_gray_failure_fires_latency_not_availability():
    c = counters("N")
    end = last(c)
    assert pages(S.latency(c, "payments-api", "/v1/payments/charge", "300"), end, LATENCY)
    assert not pages(S.availability(c, "payments-api"), end, AVAIL)

def test_healthy_latency_does_not_page():
    c = counters("I")
    assert not pages(S.latency(c, "payments-api", "/v1/payments/charge", "300"), last(c), LATENCY)

def test_objective_change_moves_the_decision():
    c = counters("N")
    lat = S.latency(c, "payments-api", "/v1/payments/charge", "300")
    loose = evaluate_tiers(lat, last(c), 0.9)
    strict = evaluate_tiers(lat, last(c), LATENCY)
    assert sum(t.status == "page" for t in strict) >= sum(t.status == "page" for t in loose)
    assert strict[0].short_burn > loose[0].short_burn

def test_timeslices_count_minutes_not_requests():
    sli = SliMinutes("x", good=[None, 100, 0, 50, None], total=[None, 100, 10, 50, None])
    good, bad, unknown = timeslice_budget(sli, 4, 5, 0.99)
    assert (good, bad, unknown) == (2, 1, 2)
    occ = window(sli, 4, 5)
    assert occ.bad == 10 and occ.total == 160 

def test_prometheus_rules_match_the_tier_table():
    text = prometheus_rules(
        "payments-availability", 0.999,
        'sum(rate(istio_requests_total{reporter="destination",response_code!~"5.."}[{w}]))',
        'sum(rate(istio_requests_total{reporter="destination"}[{w}]))',
    )
    for name in ("1h_5m", "6h_30m", "1d_2h", "3d_6h"):
        assert f"alert: SLOBurn_payments-availability_{name}" in text
    assert "14.4 * 0.001" in text and ">= 100" in text
    assert "SLONoData_payments-availability" in text
    assert "{w}" not in text
