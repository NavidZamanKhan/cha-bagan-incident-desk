from typing import Sequence
from backend.domain.signals.series import DEFAULT_TIERS

def _window(minutes: int) -> str:
    return f"{minutes // 1440}d" if minutes % 1440 == 0 else f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"

def prometheus_rules(
    slo_name: str,
    objective: float,
    good_expr: str,
    total_expr: str,
    *,
    tiers: Sequence[tuple[str, int, int, float]] = DEFAULT_TIERS,
    min_short_requests: int = 100,
) -> str:
    budget = round(1 - objective, 10)
    windows = sorted({m for _, long_m, short_m, _ in tiers for m in (long_m, short_m)})
    out = [
        "groups:",
        f"  - name: slo-{slo_name}",
        "    rules:",
    ]
    for m in windows:
        w = _window(m)
        good, total = good_expr.replace("{w}", w), total_expr.replace("{w}", w)
        out += [
            f"      - record: slo:error_ratio:{slo_name}:{w}",
            f"        expr: 1 - ({good}) / ({total})",
            f"      - record: slo:requests:{slo_name}:{w}",
            f"        expr: ({total}) * {m * 60}",
        ]
    for name, long_m, short_m, factor in tiers:
        lw, sw = _window(long_m), _window(short_m)
        out += [
            f"      - alert: SLOBurn_{slo_name}_{lw}_{sw}",
            "        expr: |",
            f"          slo:error_ratio:{slo_name}:{lw} > ({factor} * {budget})",
            f"          and slo:error_ratio:{slo_name}:{sw} > ({factor} * {budget})",
            f"          and slo:requests:{slo_name}:{sw} >= {min_short_requests}",
            "        labels:",
            "          severity: page",
            f"          slo: {slo_name}",
            "        annotations:",
            f"          summary: \"{slo_name} burning at {factor}x over {lw} and {sw} (objective {objective})\"",
        ]
        
    out += [
        f"      - alert: SLONoData_{slo_name}",
        f"        expr: absent_over_time(({total_expr.replace('{w}', '5m')})[5m:1m])",
        "        for: 2m",
        "        labels:",
        "          severity: ticket",
        f"          slo: {slo_name}",
        "        annotations:",
        f"          summary: \"No data for {slo_name}: cannot judge the SLO\"",
    ]
    return "\n".join(out) + "\n"
