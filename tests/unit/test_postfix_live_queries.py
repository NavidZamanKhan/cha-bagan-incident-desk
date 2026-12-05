"""Live query adapters preserve run scope and expose source outages as gaps."""

import json
from datetime import UTC, datetime, timedelta

from backend.adapters.verification import live_queries
from backend.contracts import FilterSpec, QuerySpec, RunContext, Scope, TimeWindow


def _query():
    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=2)
    scope = Scope("production", "payments-api")
    return scope, TimeWindow(start.isoformat(), (start + timedelta(minutes=1)).isoformat()), \
        RunContext("run-a", scope, datetime.now(UTC).isoformat(), "v1", "live", "trace-a")


def test_prometheus_requires_run_selector_and_measured_counter(monkeypatch):
    scope, window, context = _query()
    seen = []

    def response(_base, _path, params):
        seen.append(params["query"])
        return {"data": {"resultType": "vector", "result": [{"value": [0, "10"]}]}}

    monkeypatch.setattr(live_queries, "_get_json", response)
    result = live_queries.PrometheusRequestMetricsQuery("http://127.0.0.1:9090").range(
        QuerySpec("http_requests_total", scope, window), context,
    )
    assert result.is_ok and result.value.series[0].points[0].value == 10
    assert 'run_id="run-a"' in seen[0]
    monkeypatch.setattr(live_queries, "_get_json", lambda *_args: {"data": {
        "resultType": "vector", "result": [],
    }})
    assert live_queries.PrometheusRequestMetricsQuery("http://127.0.0.1:9090").range(
        QuerySpec("http_requests_total", scope, window), context,
    ).is_gap


def test_loki_rejects_foreign_run_and_missing_log_fields(monkeypatch):
    scope, window, context = _query()
    timestamp = str(int(datetime.fromisoformat(window.start).timestamp() * 1_000_000_000))
    seen = []

    def response(_base, _path, params):
        seen.append(params["query"])
        return {"data": {"resultType": "streams", "result": [{
            "stream": {"environment": "production", "service": "payments-api", "run_id": "run-b"},
            "values": [[timestamp, json.dumps({"event": "request", "run_id": "run-b",
                                                "service": "payments-api", "route": "/charge",
                                                "request_id": "r1"})]],
        }]}}

    monkeypatch.setattr(live_queries, "_get_json", response)
    adapter = live_queries.LokiRequestLogQuery("http://127.0.0.1:3100")
    assert adapter.search(FilterSpec(scope, query="request_outcome"), window, None, context).is_gap
    assert 'run_id="run-a"' in seen[0]
