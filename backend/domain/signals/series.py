from dataclasses import dataclass
from typing import Any, Iterable, Sequence

Series = Sequence[float | None]
Minutes = list[float | None]

DEFAULT_TIERS: tuple[tuple[str, int, int, float], ...] = (
    ("1h/5m", 60, 5, 14.4),
    ("6h/30m", 360, 30, 6.0),
    ("1d/2h", 1440, 120, 3.0),
    ("3d/6h", 4320, 360, 1.0),
)

def increments(values: Series) -> Minutes:
    out: Minutes = [None]  # point 0 has no previous value
    last: float | None = values[0] if values else None
    for v in values[1:]:
        if v is None:
            out.append(None)
            continue
        if last is None:
            out.append(None)
        else:
            out.append(v - last if v >= last else v)
        last = v
    return out


def add(*series: Minutes) -> Minutes:
    if not series:
        return []
    return [None if any(s[i] is None for s in series) else sum(s[i] for s in series)  # type: ignore[misc]
            for i in range(len(series[0]))]

def select(counters: Iterable[dict[str, Any]], name: str, **labels: str) -> list[dict[str, Any]]:
    return [c for c in counters if c.get("name") == name
            and all(c.get("labels", {}).get(k) == v for k, v in labels.items())]

@dataclass(frozen=True)
class SliMinutes:
    name: str
    good: Minutes
    total: Minutes

@dataclass(frozen=True)
class WindowStat:
    good: float
    total: float
    missing_minutes: int
    minutes: int

    @property
    def bad(self) -> float:
        return self.total - self.good

    @property
    def coverage(self) -> float:
        return 1 - self.missing_minutes / self.minutes if self.minutes else 0.0

def window(sli: SliMinutes, end: int, minutes: int) -> WindowStat:
    start = max(0, end - minutes + 1)
    good = total = 0.0
    missing = 0
    for i in range(start, end + 1):
        g, t = sli.good[i], sli.total[i]
        if g is None or t is None:
            missing += 1
        else:
            good += g
            total += t
    return WindowStat(good, total, missing, end - start + 1)

@dataclass(frozen=True)
class TierResult:
    tier: str
    long_burn: float | None
    short_burn: float | None
    factor: float
    status: str 
    reason: str

def burn(stat: WindowStat, objective: float) -> float | None:
    if stat.total <= 0:
        return None
    return (stat.bad / stat.total) / (1 - objective)

def evaluate_tiers(
    sli: SliMinutes,
    end: int,
    objective: float,
    *,
    tiers: Sequence[tuple[str, int, int, float]] = DEFAULT_TIERS,
    min_coverage: float = 0.95,
    min_short_requests: int = 100,
) -> list[TierResult]:
    results: list[TierResult] = []
    for name, long_min, short_min, factor in tiers:
        if end + 1 < long_min:
            results.append(TierResult(name, None, None, factor, "not_enough_history",f"Needs {long_min} min of data, has {end + 1}."))
            continue
        lw, sw = window(sli, end, long_min), window(sli, end, short_min)
        lb, sb = burn(lw, objective), burn(sw, objective)
        if lw.coverage < min_coverage or sw.coverage < min_coverage:
            status, reason = "no_data", (
                f"Missing {lw.missing_minutes} of {lw.minutes} long and {sw.missing_minutes} of "
                f"{sw.minutes} short minutes; cannot judge.")
        elif sw.total < min_short_requests:
            status, reason = "low_traffic", f"Only {sw.total:.0f} requests in {short_min} min (guard: {min_short_requests})."
        elif lb is not None and sb is not None and lb >= factor and sb >= factor:
            status, reason = "page", f"Both windows burn at or above {factor}x."
        else:
            status, reason = "ok", f"Below {factor}x on at least one window."
        results.append(TierResult(name, lb, sb, factor, status, reason))
    return results

def timeslice_budget(sli: SliMinutes, end: int, minutes: int, objective: float) -> tuple[int, int, int]:
    start = max(0, end - minutes + 1)
    good = bad = unknown = 0
    for i in range(start, end + 1):
        g, t = sli.good[i], sli.total[i]
        if g is None or t is None:
            unknown += 1
        elif t == 0 or g / t >= objective:
            good += 1
        else:
            bad += 1
    return good, bad, unknown
