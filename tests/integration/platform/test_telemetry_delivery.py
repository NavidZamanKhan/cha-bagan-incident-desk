"""Optional live probe through the existing collector to Tempo and Prometheus."""

import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest
from fastapi.testclient import TestClient

from backend.adapters.telemetry.runtime import configure_telemetry
from backend.api.app import create_app


@pytest.mark.skipif(os.getenv("CHA_BAGAN_TELEMETRY_LIVE") != "1",
                    reason="Requires the existing local Collector, Tempo and Prometheus stack")
def test_live_otlp_trace_and_metric_delivery(monkeypatch):
    from opentelemetry.trace import Status, StatusCode

    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    runtime = configure_telemetry()
    client = TestClient(create_app())
    try:
        with runtime.span("platform.live_probe") as span:
            response = client.get("/livez", headers={"X-Correlation-ID": "live-otel-probe"})
            assert response.status_code == 200
            assert response.headers["X-Correlation-ID"] == "live-otel-probe"
            trace_id = f"{span.get_span_context().trace_id:032x}"
            assert response.headers["X-Trace-ID"] == trace_id
            span.set_status(Status(StatusCode.ERROR))  # Collector keeps error traces.
        runtime.flush()
        assert runtime.status()["trace_delivery"] == "delivered"

        tempo_found = False
        metric_found = False
        metric_value = None
        deadline = time.monotonic() + 50
        query = urlencode({"query": 'cha_bagan_operations_total{component="api"}'})
        while time.monotonic() < deadline and not (tempo_found and metric_found):
            if not tempo_found:
                try:
                    with urlopen(f"http://127.0.0.1:3200/api/traces/{trace_id}", timeout=3) as got:
                        tempo_found = got.status == 200 and b"platform.live_probe" in got.read()
                except (HTTPError, URLError):
                    pass
            if not metric_found:
                try:
                    with urlopen(f"http://127.0.0.1:9090/api/v1/query?{query}", timeout=3) as got:
                        body = json.load(got)
                        result = body.get("data", {}).get("result", [])
                        metric_found = bool(result)
                        if result:
                            metric_value = result[0]["value"][1]
                except (HTTPError, URLError):
                    pass
            if not (tempo_found and metric_found):
                time.sleep(2)
        assert tempo_found, f"Trace {trace_id} was not found in Tempo"
        assert metric_found, "Platform API counter was not found in Prometheus"
        print(f"TEMPO_TRACE_ID={trace_id} PROMETHEUS_API_COUNTER={metric_value}")
    finally:
        monkeypatch.delenv("CHA_BAGAN_OTLP_ENDPOINT", raising=False)
        configure_telemetry()
