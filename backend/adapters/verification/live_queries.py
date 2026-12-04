"""Bounded Prometheus and Loki readers implementing the existing query ports."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

from backend.contracts import (
    DataQuality,
    ExemplarSet,
    FilterSpec,
    Gap,
    LogRecord,
    MetricPoint,
    MetricSeries,
    Page,
    QuerySpec,
    Result,
    RunContext,
    SeriesSet,
    TimeWindow,
)


def _base_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("Invalid telemetry endpoint")
    return value.rstrip("/")


def _get_json(base: str, path: str, params: dict[str, str]) -> dict:
    url = f"{base}{path}?{urlencode(params)}"
    with urlopen(url, timeout=3) as response:
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("Telemetry response too large")
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("status") != "success":
        raise ValueError("Telemetry query failed")
    return value


def _labels(scope, run_id: str) -> str:
    if not scope.environment or not scope.service:
        raise ValueError("Environment and service are required")
    labels = {"environment": scope.environment, "service": scope.service, "run_id": run_id}
    if scope.route:
        labels["route"] = scope.route
    return ",".join(f"{key}={json.dumps(value)}" for key, value in labels.items())


class PrometheusRequestMetricsQuery:
    """Read actual one-minute request totals through the MetricsQuery port."""

    def __init__(self, base_url: str):
        self.base_url = _base_url(base_url)

    def range(self, spec: QuerySpec, context: RunContext) -> Result[SeriesSet]:
        if spec.metric_name not in ("http_requests_total", "http_requests_errors_total"):
            return Result(gap=Gap("METRIC_NOT_ALLOWED", "prometheus", False, "Unsupported metric"))
        try:
            selector = _labels(spec.scope, context.run_id)
            end = datetime.fromisoformat(spec.window.end).timestamp()
            response = _get_json(self.base_url, "/api/v1/query", {
                "query": f"sum(increase({spec.metric_name}{{{selector}}}[60s]))",
                "time": str(end),
            })
            data = response["data"]
            if data["resultType"] != "vector" or len(data["result"]) != 1:
                raise ValueError("Request counter unavailable")
            value = float(data["result"][0]["value"][1])
            if not math.isfinite(value) or not 0 <= value < 1_000_000:
                raise ValueError("Request counter is incomplete")
            series = MetricSeries(
                name=spec.metric_name, series_type="counter",
                labels={"environment": spec.scope.environment,
                        "service": spec.scope.service or "", "route": spec.scope.route or "",
                        "run_id": context.run_id},
                points=(MetricPoint(spec.window.end, value),),
                source_grain_s=60, coverage=1.0,
            )
            return Result(value=SeriesSet((series,), spec.window, DataQuality.MEASURED))
        except (KeyError, IndexError, TypeError, ValueError, OSError, TimeoutError):
            return Result(gap=Gap("METRIC_UNAVAILABLE", "prometheus", True, "Counter query failed"))

    def exemplars(self, spec: QuerySpec, context: RunContext) -> Result[ExemplarSet]:
        return Result(gap=Gap("EXEMPLARS_UNAVAILABLE", "prometheus", False, "Not used for SLI"))


class LokiRequestLogQuery:
    """Read individually observed request events through the LogQuery port."""

    def __init__(self, base_url: str):
        self.base_url = _base_url(base_url)

    def search(
        self, spec: FilterSpec, window: TimeWindow, cursor: str | None, context: RunContext,
    ) -> Result[Page[LogRecord]]:
        if cursor is not None or spec.query != "request_outcome":
            return Result(gap=Gap("QUERY_NOT_ALLOWED", "loki", False, "Unsupported query"))
        try:
            if not spec.scope.service or not spec.scope.environment:
                raise ValueError("Environment and service are required")
            selector = f'{{service_name={json.dumps(spec.scope.service)}}}'
            filters = [
                f'environment={json.dumps(spec.scope.environment)}',
                f'service={json.dumps(spec.scope.service)}',
                f'run_id={json.dumps(context.run_id)}',
            ]
            route_filter = f' | route={json.dumps(spec.scope.route)}' if spec.scope.route else ""
            start = int(datetime.fromisoformat(window.start).timestamp() * 1_000_000_000)
            end = int(datetime.fromisoformat(window.end).timestamp() * 1_000_000_000)
            response = _get_json(self.base_url, "/loki/api/v1/query_range", {
                "query": f"{selector} | {' | '.join(filters)} | json | event=\"request\"{route_filter}",
                "start": str(start), "end": str(end),
                "limit": str(spec.limit), "direction": "forward",
            })
            if response["data"]["resultType"] != "streams":
                raise ValueError("Request log stream unavailable")
            records: list[LogRecord] = []
            for stream in response["data"]["result"]:
                labels = stream["stream"]
                if (labels.get("environment") != spec.scope.environment
                        or labels.get("service") != spec.scope.service
                        or labels.get("run_id") != context.run_id):
                    raise ValueError("Log stream scope mismatch")
                for ns, line in stream["values"]:
                    row = json.loads(line)
                    stamp = int(ns)
                    if (not start <= stamp < end or row.get("event") != "request"
                            or row.get("service") != spec.scope.service
                            or row.get("run_id") != context.run_id
                            or not isinstance(row.get("route"), str)
                            or (spec.scope.route and row["route"] != spec.scope.route)
                            or not isinstance(row.get("request_id"), str)):
                        raise ValueError("Log row scope or timestamp mismatch")
                    source_ref = f"loki:{spec.scope.environment}:{spec.scope.service}:{stamp}:{row['request_id']}"
                    records.append(LogRecord(
                        id=f"ev-{context.run_id}-log-{hashlib.sha256(source_ref.encode()).hexdigest()[:16]}",
                        run_id=context.run_id, source_ref=source_ref,
                        observed_at=datetime.fromtimestamp(stamp / 1_000_000_000, UTC).isoformat(),
                        severity=str(row.get("level", "info")), body=line,
                        request_id=row["request_id"], attributes=row,
                    ))
            return Result(value=Page(tuple(records), "truncated" if len(records) >= spec.limit else None))
        except (KeyError, IndexError, TypeError, ValueError, OSError, TimeoutError):
            return Result(gap=Gap("LOG_UNAVAILABLE", "loki", True, "Request log query failed"))
