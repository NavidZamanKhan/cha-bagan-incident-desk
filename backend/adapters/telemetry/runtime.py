"""Bounded platform telemetry; exporter failures never affect command execution."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import wraps
from socket import create_connection
from time import perf_counter
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

_correlation: ContextVar[str | None] = ContextVar("cha_bagan_correlation", default=None)
_trace_fallback: ContextVar[str | None] = ContextVar("cha_bagan_trace", default=None)
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def current_correlation_id() -> str | None:
    return _correlation.get()


def current_trace_id() -> str | None:
    if _runtime.tracer is None:
        return _trace_fallback.get()
    try:
        from opentelemetry import trace

        span_id = trace.get_current_span().get_span_context().trace_id
        if span_id:
            return f"{span_id:032x}"
    except ImportError:
        pass
    return _trace_fallback.get()


def current_traceparent() -> str | None:
    try:
        from opentelemetry.propagate import inject

        headers: dict[str, str] = {}
        inject(headers)
        return headers.get("traceparent")
    except ImportError:
        return None


@contextmanager
def correlation_scope(value: str | None = None):
    correlation = value if value and _SAFE_ID.fullmatch(value) else f"corr-{uuid4().hex}"
    token = _correlation.set(correlation)
    trace_token = _trace_fallback.set(uuid4().hex)
    try:
        yield correlation
    finally:
        _correlation.reset(token)
        _trace_fallback.reset(trace_token)


class _TrackingSpanExporter:
    def __init__(self, delegate: Any, runtime: TelemetryRuntime) -> None:
        self.delegate = delegate
        self.runtime = runtime

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            outcome = self.delegate.export(spans)
        except Exception:  # noqa: BLE001 - exporters must never fail business operations
            self.runtime.trace_delivery = "failed"
            return SpanExportResult.FAILURE
        self.runtime.trace_delivery = (
            "delivered" if outcome is SpanExportResult.SUCCESS else "failed"
        )
        if outcome is SpanExportResult.SUCCESS:
            self.runtime.last_trace_delivery_at = datetime.now(UTC).isoformat()
        return outcome

    def shutdown(self) -> None:
        self.delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.delegate.force_flush(timeout_millis)


class TelemetryRuntime:
    def __init__(self, endpoint: str | None) -> None:
        self.endpoint = endpoint
        self.trace_delivery = "disabled" if not endpoint else "unverified"
        self.last_trace_delivery_at: str | None = None
        self.tracer = None
        self.meter = None
        self.span_provider = None
        self.metric_provider = None
        self.otlp_counter = None
        self.otlp_duration = None
        self.prom_registry = None
        self.prom_counter = None
        self.prom_duration = None
        try:
            from prometheus_client import CollectorRegistry, Counter, Histogram

            self.prom_registry = CollectorRegistry(auto_describe=True)
            self.prom_counter = Counter(
                "cha_bagan_operations_total", "Platform operations", ("component", "outcome"),
                registry=self.prom_registry,
            )
            self.prom_duration = Histogram(
                "cha_bagan_operation_duration_seconds", "Platform operation duration",
                ("component",), buckets=(.001, .005, .01, .05, .1, .5, 1, 5, 15),
                registry=self.prom_registry,
            )
        except ImportError:
            pass
        if not endpoint:
            return
        parsed = urlparse(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            raise ValueError("OTLP endpoint must be an HTTP(S) URL without URL credentials")
        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
        except ImportError:
            self.trace_delivery = "dependencies_missing"
            return
        resource = Resource.create({"service.name": "cha-bagan-platform"})
        base = endpoint.rstrip("/")
        self.span_provider = TracerProvider(resource=resource)
        exporter = OTLPSpanExporter(endpoint=f"{base}/v1/traces", timeout=2)
        self.span_provider.add_span_processor(BatchSpanProcessor(
            _TrackingSpanExporter(exporter, self), schedule_delay_millis=1000,
            max_queue_size=512, max_export_batch_size=128,
        ))
        self.tracer = self.span_provider.get_tracer("cha-bagan-platform")
        metric_exporter = OTLPMetricExporter(endpoint=f"{base}/v1/metrics", timeout=2)
        self.metric_provider = MeterProvider(resource=resource, metric_readers=[
            PeriodicExportingMetricReader(metric_exporter, export_interval_millis=5000)
        ])
        self.meter = self.metric_provider.get_meter("cha-bagan-platform")
        self.otlp_counter = self.meter.create_counter("cha_bagan_operations")
        self.otlp_duration = self.meter.create_histogram(
            "cha_bagan_operation_duration", unit="s"
        )

    @contextmanager
    def span(self, name: str, traceparent: str | None = None):
        if self.tracer is None:
            yield None
            return
        context = None
        if traceparent:
            from opentelemetry.propagate import extract

            context = extract({"traceparent": traceparent})
        with self.tracer.start_as_current_span(name, context=context) as span:
            correlation = current_correlation_id()
            if correlation:
                span.set_attribute("cha_bagan.correlation_id", correlation)
            yield span

    def record(self, component: str, outcome: str, duration: float) -> None:
        try:
            if self.prom_counter is not None:
                self.prom_counter.labels(component, outcome).inc()
                self.prom_duration.labels(component).observe(duration)
            if self.otlp_counter is not None:
                attrs = {"component": component, "outcome": outcome}
                self.otlp_counter.add(1, attrs)
                self.otlp_duration.record(duration, {"component": component})
        except Exception:  # noqa: BLE001 - telemetry must not fail a business operation
            self.trace_delivery = "failed"

    def metrics_text(self) -> bytes | None:
        if self.prom_registry is None:
            return None
        from prometheus_client import generate_latest

        return generate_latest(self.prom_registry)

    def status(self) -> dict[str, Any]:
        reachable: bool | None = None
        if self.endpoint:
            parsed = urlparse(self.endpoint)
            try:
                with create_connection((parsed.hostname, parsed.port or
                                        (443 if parsed.scheme == "https" else 80)), timeout=.2):
                    reachable = True
            except OSError:
                reachable = False
        return {
            "mode": "disabled" if not self.endpoint else "otlp-http",
            "trace_delivery": self.trace_delivery,
            "last_trace_delivery_at": self.last_trace_delivery_at,
            "collector_reachable": reachable,
            "metrics_endpoint_available": self.prom_registry is not None,
        }

    def flush(self) -> None:
        if self.span_provider is not None:
            self.span_provider.force_flush(timeout_millis=5000)
        if self.metric_provider is not None:
            self.metric_provider.force_flush(timeout_millis=5000)

    def close(self) -> None:
        if self.span_provider is not None:
            self.span_provider.shutdown()
        if self.metric_provider is not None:
            self.metric_provider.shutdown()


_runtime = TelemetryRuntime(None)


def configure_telemetry(endpoint: str | None = None) -> TelemetryRuntime:
    global _runtime
    endpoint = endpoint if endpoint is not None else os.getenv("CHA_BAGAN_OTLP_ENDPOINT")
    if endpoint != _runtime.endpoint:
        _runtime.close()
        _runtime = TelemetryRuntime(endpoint)
    return _runtime


def telemetry() -> TelemetryRuntime:
    return _runtime


def observed(component: str) -> Callable:
    def decorate(fn: Callable) -> Callable:
        @wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            start = perf_counter()
            outcome = "ok"
            with telemetry().span(f"platform.{component}"):
                try:
                    return fn(*args, **kwargs)
                except Exception:
                    outcome = "error"
                    raise
                finally:
                    telemetry().record(component, outcome, perf_counter() - start)
        return wrapped
    return decorate
