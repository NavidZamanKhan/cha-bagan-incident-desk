from typing import Any, Iterable
from backend.domain.signals.series import Minutes, SliMinutes, add, increments, select

Counters = list[dict[str, Any]]

def _sum_increments(series: Iterable[dict[str, Any]], length: int) -> Minutes:
    parts = [increments(s["values"]) for s in series]
    return add(*parts) if parts else [0.0] * length

def _length(counters: Counters) -> int:
    return len(counters[0]["values"]) if counters else 0

def _is_5xx(code: str | None) -> bool:
    return bool(code) and str(code).startswith("5")

def availability(counters: Counters, service: str, route: str | None = None) -> SliMinutes:
    n = _length(counters)
    rows = [c for c in select(counters, "istio_requests_total", reporter="destination", destination_service=service)
            if "pod" not in c["labels"] and c["labels"].get("route") == route]
    total = _sum_increments(rows, n)
    bad = _sum_increments([c for c in rows if _is_5xx(c["labels"].get("response_code"))], n)
    good = [None if t is None or b is None else t - b for t, b in zip(total, bad)]
    label = f"availability {service}" + (f" {route}" if route else "")
    return SliMinutes(label, good, total)

def latency(counters: Counters, service: str, route: str, threshold_ms: str) -> SliMinutes:
    n = _length(counters)
    labels = {"reporter": "destination", "destination_service": service, "route": route}
    bucket = select(counters, "istio_request_duration_milliseconds_bucket", le=threshold_ms, **labels)
    count = select(counters, "istio_request_duration_milliseconds_count", **labels)
    if not bucket or not count:
        raise ValueError(f"No latency histogram for {service} {route} le={threshold_ms}")
    return SliMinutes(f"latency {route} < {threshold_ms} ms", _sum_increments(bucket, n), _sum_increments(count, n))

def merchant(counters: Counters, merchant_id: str) -> SliMinutes:
    n = _length(counters)
    ok = _sum_increments(select(counters, "payments_requests_total", merchant=merchant_id, outcome="success"), n)
    err = _sum_increments(select(counters, "payments_requests_total", merchant=merchant_id, outcome="error"), n)
    total = add(ok, err)
    return SliMinutes(f"merchant {merchant_id}", ok, total)
