"""Telemetry is bounded, correlated, and non-fatal when the collector fails."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import socket
from threading import Thread
from typing import ClassVar

from fastapi.testclient import TestClient

from backend.adapters.persistence.authorization import OutboxAdmission
from backend.adapters.telemetry.runtime import (
    configure_telemetry,
    correlation_scope,
    current_traceparent,
)
from backend.api.app import create_app
from backend.application.worker import OutboxWorker


def test_docker_free_metrics_headers_and_honest_health(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.delenv("CHA_BAGAN_OTLP_ENDPOINT", raising=False)
    configure_telemetry()
    client = TestClient(create_app())
    response = client.get("/livez", headers={"X-Correlation-ID": "probe-123"})
    assert response.status_code == 200
    assert response.headers["X-Correlation-ID"] == "probe-123"
    assert len(response.headers["X-Trace-ID"]) == 32
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert b'cha_bagan_operations_total{component="api",outcome="2xx"}' in metrics.content
    platform = client.get("/api/v1/platform").json()
    assert platform["telemetry_mode"] == "disabled"
    assert platform["telemetry"]["trace_delivery"] == "disabled"
    started = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"X-Correlation-ID": "run-correlation"})
    assert started.status_code == 202
    events = client.app.state.audit_store.read(started.json()["incident_id"])
    assert events and all(event.correlation_id == "run-correlation" for event in events)
    assert all(event.payload.get("trace_id") == started.headers["X-Trace-ID"]
               for event in events), [
                   started.headers["X-Trace-ID"],
                   *[(event.event_type.value, event.payload.get("trace_id")) for event in events],
               ]


def test_collector_failure_then_recovery_does_not_break_api(monkeypatch):
    class Collector(BaseHTTPRequestHandler):
        received: ClassVar[list[str]] = []

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.received.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, _format, *_args):
            pass

    with socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    monkeypatch.setenv("CHA_BAGAN_OTLP_ENDPOINT", f"http://127.0.0.1:{port}")
    runtime = configure_telemetry()
    client = TestClient(create_app())
    try:
        with correlation_scope("worker-chain"), runtime.span("source") as parent:
            traceparent = current_traceparent()
            assert traceparent is not None
            admission = OutboxAdmission(
                "admitted", "out-1", run_id="run-1",
                command_payload={"target": "ledger-service"},
                correlation_id="worker-chain", traceparent=traceparent,
            )
            worker = object.__new__(OutboxWorker)
            assert worker._context(admission).correlation_id == "worker-chain"
            with runtime.span("worker.effect", admission.traceparent) as child:
                assert child.get_span_context().trace_id == parent.get_span_context().trace_id
                assert child.parent.span_id == parent.get_span_context().span_id
        assert client.get("/livez").status_code == 200
        runtime.flush()
        assert runtime.status()["trace_delivery"] == "failed"
        assert runtime.status()["collector_reachable"] is False
        assert client.get("/api/v1/platform").json()["status"] == "degraded"
        server = ThreadingHTTPServer(("127.0.0.1", port), Collector)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert client.get("/livez").status_code == 200
            runtime.flush()
            assert runtime.status()["trace_delivery"] == "delivered"
            assert runtime.status()["collector_reachable"] is True
            assert "/v1/traces" in Collector.received
            assert "/v1/metrics" in Collector.received
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    finally:
        monkeypatch.delenv("CHA_BAGAN_OTLP_ENDPOINT", raising=False)
        configure_telemetry()
