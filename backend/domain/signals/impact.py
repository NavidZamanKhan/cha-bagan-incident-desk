from backend.contracts.common import RunContext
from backend.contracts.enums import DataQuality, Severity
from backend.contracts.models import ImpactAssessment, ImpactSummary, RequestObservation, SliEvaluation

SUBSET_PREFIXES = ("pod:", "replica:", "subset:", "canary:")

def is_bad(obs: RequestObservation) -> bool:
    return obs.status_code >= 500 or obs.status_code == 429

def pct(x: float | None) -> str:
    return "unknown" if x is None else f"{x:.2%}"

def internal_rate(observations) -> tuple[int, int]:
    return sum(is_bad(o) for o in observations), len(observations)

def amplification(observations, user_failed: int | None) -> float | None:
    if not user_failed:
        return None
    retried_failures = sum(is_bad(o) for o in observations if not o.is_canary and not o.mesh_rejected)
    return retried_failures / user_failed


def split_affected(affected: tuple[str, ...], observations, sli: SliEvaluation):
    subsets = [a for a in affected if a.startswith(SUBSET_PREFIXES)]
    routes = [a for a in affected if not a.startswith(SUBSET_PREFIXES)]
    if not routes:
        routes = sorted({o.route for o in observations if is_bad(o)})
    canary_bad = sum(e.removed_bad for e in sli.exclusions if "canary" in e.rule)
    if canary_bad and not any(s.startswith("canary:") for s in subsets):
        subsets.append(f"canary:{canary_bad} failing requests excluded")
    return tuple(routes), tuple(subsets)


def page_tier(sli: SliEvaluation):
    for t in sli.tiers:
        if t.burn_short is not None and t.burn_short >= t.threshold:
            return t
    return None


def decide_severity(sli: SliEvaluation, subsets: tuple[str, ...]) -> tuple[Severity, str]:
    if sli.quality is DataQuality.UNAVAILABLE or sli.total is None or sli.bad is None:
        return Severity.UNATTRIBUTED, "SLI not measurable; user impact unknown."

    tier = page_tier(sli)
    if tier is not None and tier.page_decision is not False:
        sure = "both windows" if tier.page_decision else "short window; long window unknown"
        return Severity.SEV_1, (f"User-visible burn {tier.burn_short:.1f}x >= page threshold " f"{tier.threshold}x ({tier.tier_name}, {sure}).")

    if sli.bad == 0 and not subsets:
        return Severity.SEV_3, "No user-visible failures measured."

    where = ", ".join(subsets) if subsets else "below the page threshold"
    burn = sli.tiers[0].burn_short if sli.tiers else None
    burn_txt = "unknown" if burn is None else f"{burn:.1f}x"
    return Severity.SEV_2, (f"Degradation confined: {sli.bad} user-visible failures, burn {burn_txt}; " f"limited to {where}.")


def measure_impact(affected_routes: tuple[str, ...], observations: tuple[RequestObservation, ...], sli: SliEvaluation, context: RunContext) -> ImpactAssessment:
    failed_attempts, attempts = internal_rate(observations)
    user_rate = sli.bad / sli.total if sli.total else None
    routes, subsets = split_affected(affected_routes, observations, sli)
    severity, reason = decide_severity(sli, subsets)

    merchants = {o.merchant for o in observations if o.merchant and is_bad(o)}
    burn = sli.tiers[0].burn_short if sli.tiers else None
    days_left = f"30-day budget gone in about {30 / burn:.1f} days at this rate" if burn else "budget burn unknown"

    impact = ImpactSummary(
        observed=(f"Internal {failed_attempts}/{attempts} attempts failed ({pct(failed_attempts / attempts if attempts else None)}); " f"user-visible {sli.bad}/{sli.total} ({pct(user_rate)})."),
        potential=days_left,
        users_failed_requests=sli.bad,
        attempts=attempts,
        merchant_count=len(merchants) if merchants else None,
        amplification=amplification(observations, sli.bad),
    )
    return ImpactAssessment(severity=severity, severity_reason=reason, impact=impact, affected_routes=routes + subsets)