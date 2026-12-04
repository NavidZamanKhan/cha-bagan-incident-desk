from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Iterable
from backend.domain.signals.models import RequestObservation

@dataclass(frozen=True)
class ExclusionRule:
    id: str
    match: dict[str, Any]
    enabled: bool = True

    def matches(self, r: RequestObservation) -> bool:
        for key, expected in self.match.items():
            if key.endswith("_gt"):  
                if not getattr(r, key[:-3]) > expected:
                    return False
            elif getattr(r, key) != expected:
                return False
        return True

@dataclass(frozen=True)
class Count:
    bad: int
    total: int

    @property
    def rate(self) -> float | None:
        return self.bad / self.total if self.total else None  

@dataclass(frozen=True)
class ExclusionResult:
    rule_id: str
    removed_total: int
    removed_bad: int
    rate_without_this_rule: float | None

@dataclass(frozen=True)
class SliResult:
    raw: Count 
    user_visible: Count 
    exclusions: list[ExclusionResult]
    objective: float
    burn_rate: float | None 

def _count(requests: Iterable[RequestObservation], rules: list[ExclusionRule]) -> Count:
    kept = [r for r in requests if not any(rule.matches(r) for rule in rules)]
    return Count(bad=sum(r.is_error for r in kept), total=len(kept))

def burn_rate(error_rate: float | None, objective: float) -> float | None:
    if error_rate is None:
        return None
    return error_rate / (1 - objective)

def evaluate_sli(
    requests: list[RequestObservation], rules: list[ExclusionRule], objective: float
) -> SliResult:
    active = [rule for rule in rules if rule.enabled]
    user_visible = _count(requests, active)

    exclusions = []
    for rule in active:
        matched = [r for r in requests if rule.matches(r)]
        others = [o for o in active if o is not rule]
        exclusions.append(
            ExclusionResult(
                rule_id=rule.id,
                removed_total=len(matched),
                removed_bad=sum(r.is_error for r in matched),
                rate_without_this_rule=_count(requests, others).rate,
            )
        )

    return SliResult(
        raw=_count(requests, []),
        user_visible=user_visible,
        exclusions=exclusions,
        objective=objective,
        burn_rate=burn_rate(user_visible.rate, objective),
    )
