"""Server-side post-fix request evidence over the existing MetricsQuery and LogQuery ports."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from backend.application.verification import PostFixEvidence, PostFixSample
from backend.contracts import (
    EventEnvelope,
    EventType,
    FilterSpec,
    LogQuery,
    MetricsQuery,
    QuerySpec,
    Run,
    RunContext,
    Scope,
    TimeWindow,
    canonical_payload_digest,
)


def receipt_binding_digest(event: EventEnvelope) -> str:
    return canonical_payload_digest({
        "event_id": event.event_id, "run_id": event.run_id,
        "effect_key": event.payload.get("effect_key"),
        "target": event.payload.get("target"),
        "provider_ref": event.payload.get("provider_ref"),
        "applied_at": event.payload.get("applied_at"),
    })


class LivePostFixSource:
    """Require complete, matching request logs and counters for three contiguous minutes."""

    def __init__(self, metrics: MetricsQuery, logs: LogQuery):
        self.metrics = metrics
        self.logs = logs

    def __call__(
        self, incident_id: str, run: Run, action: EventEnvelope, scope: Scope,
    ) -> PostFixEvidence | None:
        payload = action.payload
        if (action.event_type is not EventType.ACTION_EXECUTED or action.run_id != run.id
                or payload.get("simulated") is not False
                or payload.get("external_execution") is not True
                or not payload.get("effect_key") or not payload.get("target")
                or not payload.get("provider_ref") or not payload.get("applied_at")
                or not scope.environment or not scope.service):
            return None
        now = datetime.now(UTC)
        try:
            applied_at = datetime.fromisoformat(str(payload["applied_at"]))
            if applied_at.tzinfo is None or applied_at > now:
                return None
        except ValueError:
            return None
        end = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
        start = end - timedelta(minutes=3)
        if applied_at > start or applied_at < now - timedelta(minutes=15):
            return None
        context = RunContext(
            run.id, scope, now.isoformat(), run.config_version,
            "live-postfix", incident_id,
        )
        samples: list[PostFixSample] = []
        counter_rows: list[dict[str, object]] = []
        seen_requests: set[str] = set()
        for minute in range(3):
            minute_start = start + timedelta(minutes=minute)
            minute_end = minute_start + timedelta(minutes=1)
            window = TimeWindow(minute_start.isoformat(), minute_end.isoformat())
            rows: list[dict] = []
            for chunk in range(6):
                chunk_start = minute_start + timedelta(seconds=chunk * 10)
                chunk_window = TimeWindow(
                    chunk_start.isoformat(), (chunk_start + timedelta(seconds=10)).isoformat(),
                )
                result = self.logs.search(
                    FilterSpec(scope, query="request_outcome", limit=5000),
                    chunk_window, None, context,
                )
                if result.gap is not None or result.value is None or result.value.next_cursor:
                    return None
                for record in result.value.items:
                    data = record.attributes
                    request_id = record.request_id
                    if (record.run_id != run.id or not request_id or request_id in seen_requests
                            or data.get("service") != scope.service
                            or (scope.route and data.get("route") != scope.route)
                            or data.get("outcome") not in ("success", "error")
                            or not isinstance(data.get("route"), str)):
                        return None
                    observed = datetime.fromisoformat(record.observed_at)
                    if observed.tzinfo is None or not chunk_start <= observed < chunk_start + timedelta(seconds=10):
                        return None
                    seen_requests.add(request_id)
                    rows.append({
                        "timestamp": int((observed - minute_start).total_seconds()),
                        "route": data["route"], "service": scope.service,
                        "outcome": data["outcome"],
                        "attempt_number": data.get("attempt_number", 1),
                        "is_canary": data.get("is_canary", False),
                        "mesh_rejected": data.get("mesh_rejected", False),
                        "latency_ms": data.get("latency_ms", 0),
                    })
            if len(rows) < 10:
                return None
            totals: dict[str, float] = {}
            for metric in ("http_requests_total", "http_requests_errors_total"):
                result = self.metrics.range(QuerySpec(metric, scope, window), context)
                if (result.gap is not None or result.value is None
                        or len(result.value.series) != 1 or result.value.quality.value != "measured"):
                    return None
                series = result.value.series[0]
                if (series.name != metric or series.labels.get("run_id") != run.id
                        or len(series.points) != 1 or series.points[0].value is None):
                    return None
                totals[metric] = float(series.points[0].value)
                if not 0 <= totals[metric] < 1_000_000:
                    return None
            observed_errors = sum(row["outcome"] == "error" for row in rows)
            # Prometheus increase() extrapolates between scrapes; request logs
            # retain exact individual observations. Bound the scrape error.
            if (abs(totals["http_requests_total"] - len(rows)) > max(1, len(rows) * 0.1)
                    or abs(totals["http_requests_errors_total"] - observed_errors)
                    > max(1, observed_errors * 0.1)
                    or totals["http_requests_errors_total"] > totals["http_requests_total"]):
                return None
            counter_rows.append({"window": asdict(window), "totals": totals})
            samples.append(PostFixSample(window, tuple(rows)))
        return PostFixEvidence(
            run_id=run.id, action_ref=str(payload["effect_key"]),
            source="telemetry",
            source_ref=f"prometheus+loki:{scope.environment}/{scope.service}:{start.isoformat()}/{end.isoformat()}",
            fixture_hash=None, observed_at=now.isoformat(),
            source_digest=canonical_payload_digest({"samples": [
                {"window": asdict(item.window), "rows": item.rows} for item in samples
            ]}),
            samples=tuple(samples), incident_id=incident_id,
            action_event_id=action.event_id,
            action_receipt_digest=receipt_binding_digest(action),
            scope=scope,
            metric_digest=canonical_payload_digest({"counters": counter_rows}),
        )
