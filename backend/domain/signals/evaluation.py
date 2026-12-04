from datetime import datetime, timezone
from typing import Any
from backend.contracts.common import RunContext, TimeWindow
from backend.contracts.enums import BudgetBasis, DataQuality, SliMethod
from backend.contracts.models import (
    CounterfactualSummary, ErrorBudget, ExclusionSummary, RequestObservation,
    SliEvaluation, SliTierEvaluation,
)
from backend.domain.signals.slo_policy import FIELD_ALIASES, load_slo_policy, to_seconds


def is_bad(obs: RequestObservation) -> bool:
    return obs.status_code >= 500 or obs.status_code == 429

def matches(obs: RequestObservation, match: dict[str, Any]) -> bool:
    for key, expected in match.items():
        greater = key.endswith("_gt")
        name = key[:-3] if greater else key
        value = getattr(obs, FIELD_ALIASES.get(name, name))
        if (greater and not value > expected) or (not greater and value != expected):
            return False
    return True

def count(observations, rules) -> tuple[int, int]:
    kept = [o for o in observations if not any(matches(o, r["match"]) for r in rules)]
    return sum(is_bad(o) for o in kept), len(kept)

def parse_time(text: str) -> datetime:
    dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

def burn(bad: int | None, total: int | None, objective: float) -> float | None:
    if bad is None or not total:
        return None
    return (bad / total) / (1 - objective)

def window_counts(observations, rules, end: datetime, length_s: int, data_s: float):
    if length_s > data_s:
        return None, None, None
    recent = [o for o in observations if (end - parse_time(o.observed_at)).total_seconds() <= length_s]
    bad, total = count(recent, rules)
    return total - bad, bad, total

def evaluate_tier(tier, observations, rules, objective, end, data_s) -> SliTierEvaluation:
    short_s, long_s, threshold = to_seconds(tier["short"]), to_seconds(tier["long"]), float(tier["factor"])
    gs, bs, ts = window_counts(observations, rules, end, short_s, data_s)
    gl, bl, tl = window_counts(observations, rules, end, long_s, data_s)
    b_short, b_long = burn(bs, ts, objective), burn(bl, tl, objective)

    if any(b is not None and b < threshold for b in (b_short, b_long)):
        decision = False
    elif b_short is None or b_long is None:
        decision = None
    else:
        decision = True

    return SliTierEvaluation(
        tier_name=f"tier-{tier['tier']}", short_window_s=short_s, long_window_s=long_s,
        good_short=gs, bad_short=bs, total_short=ts, burn_short=b_short,
        good_long=gl, bad_long=bl, total_long=tl, burn_long=b_long,
        threshold=threshold, page_decision=decision, action=tier.get("action"),
    )


def error_budget(bad: int, total: int, objective: float, horizon_s: int, data_s: float) -> ErrorBudget:
    if not total or data_s <= 0:
        return ErrorBudget(horizon_s, None, None, None, BudgetBasis.PROJECTED)
    allowance = (1 - objective) * (total / data_s) * horizon_s
    return ErrorBudget(horizon_s, allowance, float(bad), allowance - bad, BudgetBasis.PROJECTED)

def evaluate_sli(observations: tuple[RequestObservation, ...], window: TimeWindow,
    policy: dict[str, Any], context: RunContext) -> SliEvaluation:
    slo = load_slo_policy(policy, context.scope.service)
    objective = slo["objective"]
    rules = [r for r in slo["exclusions"] if r.get("enabled", True)]
    start, end = parse_time(window.start), parse_time(window.end)
    data_s = (end - start).total_seconds()

    bad, total = count(observations, rules)

    # What each rule removed
    exclusions = tuple(
        ExclusionSummary(
            rule=r["id"],
            removed_total=sum(matches(o, r["match"]) for o in observations),
            removed_bad=sum(matches(o, r["match"]) and is_bad(o) for o in observations),
        )
        for r in rules
    )

    # What-if numbers
    def what_if(label, used_rules):
        b, t = count(observations, used_rules)
        return CounterfactualSummary(label, t - b, b, t, b / t if t else None)

    counterfactuals = (what_if("no exclusions (dashboard)", []),) + tuple(
        what_if(f"without {r['id']}", [x for x in rules if x is not r]) for r in rules
    )

    tiers = tuple(evaluate_tier(t, observations, rules, objective, end, data_s) for t in slo["ladder"])
    budget = error_budget(bad, total, objective, slo["window_days"] * 86400, data_s)

    return SliEvaluation(
        id=f"sli-{context.run_id}",
        scope=context.scope,
        objective=objective,
        method=SliMethod(slo["method"]),
        window=window,
        good=total - bad if total else None,
        bad=bad if total else None,
        total=total or None,
        unit="requests",
        coverage=1.0 if observations else None,
        quality=DataQuality.MEASURED if total else DataQuality.UNAVAILABLE,
        config_version=slo["config_version"] or context.config_version,
        exclusions=exclusions,
        counterfactuals=counterfactuals,
        tiers=tiers,
        budget=budget,
    )