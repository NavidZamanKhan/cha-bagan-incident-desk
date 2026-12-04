"""Parameterized, deterministic synthetic telemetry generator (G1).

Produces internally consistent synthetic request observations, metrics, logs,
trace spans, and config revisions conforming to the approved fixture/query schemas
without leaking generator ground-truth answers into telemetry or RunContext.

Pure stdlib + backend.contracts only (satisfies hexagonal AST boundaries).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import random
from typing import Any

from backend.contracts import TimeWindow, canonical_payload_digest

EDGE_SERVICE = "payments-api"

SUPPORTED_TARGET_SERVICES: tuple[str, ...] = (
    "ledger-service",
    "kyc-service",
    "fx-rates-service",
)

SUPPORTED_MECHANISMS: tuple[str, ...] = (
    "connection_pool_exhaustion",
    "canary_regression",
    "retry_amplification",
)

SUPPORTED_SERVICE_MECHANISMS: dict[str, tuple[str, ...]] = {
    svc: SUPPORTED_MECHANISMS for svc in SUPPORTED_TARGET_SERVICES
}

MECHANISM_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "connection_pool_exhaustion",
        "label": "Connection Pool Exhaustion (503 UO)",
        "description": "Tightened upstream TCP/HTTP pool causing Envoy 503 UO overflow.",
    },
    {
        "id": "canary_regression",
        "label": "Canary-Only Regression",
        "description": "Elevated 503 errors isolated to canary subset traffic with stable baseline.",
    },
    {
        "id": "retry_amplification",
        "label": "Retry Storm / Amplification (URX)",
        "description": "3x attempt retries amplifying upstream failure volume above user-visible rate.",
    },
)

LIMITS: dict[str, dict[str, int | float]] = {
    "request_volume": {"min": 100, "max": 60_000, "default": 10_000},
    "failure_rate": {"min": 0.0, "max": 1.0, "default": 0.14},
    "duration_s": {"min": 300, "max": 3600, "default": 300},
    "seed": {"min": 0, "max": 2_147_483_647},
}

_REQUEST_COLUMNS: list[str] = [
    "timestamp",
    "route",
    "service",
    "outcome",
    "attempt_number",
    "is_canary",
    "mesh_rejected",
    "latency_ms",
]

_SERVICE_ROUTES: dict[str, tuple[tuple[str, float], ...]] = {
    "ledger-service": (
        ("/v1/payments/charge", 0.70),
        ("/v1/payments/status", 0.20),
        ("/v1/payments/refund", 0.10),
    ),
    "kyc-service": (
        ("/v1/kyc/verify", 0.65),
        ("/v1/kyc/status", 0.25),
        ("/v1/kyc/documents", 0.10),
    ),
    "fx-rates-service": (
        ("/v1/fx/quote", 0.70),
        ("/v1/fx/rates", 0.20),
        ("/v1/fx/lock", 0.10),
    ),
}

_BASE_ANCHOR_UTC = datetime(2026, 12, 3, 2, 5, 0, tzinfo=timezone.utc)


class SyntheticValidationError(ValueError):
    """Raised when synthetic generation parameters violate bounds or combinations."""


@dataclass(frozen=True)
class SyntheticGenerationParams:
    """Validated input parameters for synthetic incident generation."""

    target_service: str
    mechanism: str
    request_volume: int
    failure_rate: float
    duration_s: int
    seed: int
    window_end: str | None = None


@dataclass(frozen=True)
class GeneratedTelemetry:
    """Generated observation-only telemetry payload with integrity digest."""

    telemetry: dict[str, Any]
    source_hash: str
    seed: int
    window: TimeWindow
    edge_service: str = EDGE_SERVICE


def synthetic_catalog() -> dict[str, Any]:
    """Return read-only catalog of supported synthetic services, mechanisms, and bounds."""
    return {
        "provenance": "synthetic_generated",
        "supported_services": [
            {
                "id": svc,
                "edge_service": EDGE_SERVICE,
                "mechanisms": list(SUPPORTED_SERVICE_MECHANISMS[svc]),
            }
            for svc in SUPPORTED_TARGET_SERVICES
        ],
        "mechanisms": [dict(item) for item in MECHANISM_CATALOG],
        "limits": {k: dict(v) for k, v in LIMITS.items()},
    }


def _parse_utc_window_end(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SyntheticValidationError(f"Invalid window_end timestamp {raw!r}.") from exc
    if dt.tzinfo is None:
        raise SyntheticValidationError("window_end must include timezone offset or 'Z'.")
    return dt.astimezone(timezone.utc)


def validate_generation_params(
    *,
    target_service: Any,
    mechanism: Any,
    request_volume: Any,
    failure_rate: Any,
    duration_s: Any,
    seed: Any = None,
    window_end: str | None = None,
) -> SyntheticGenerationParams:
    """Validate and normalize synthetic generation parameters fail-closed."""
    if not isinstance(target_service, str) or target_service not in SUPPORTED_TARGET_SERVICES:
        raise SyntheticValidationError(
            f"Unsupported target_service {target_service!r}; "
            f"supported: {list(SUPPORTED_TARGET_SERVICES)}."
        )
    if not isinstance(mechanism, str) or mechanism not in SUPPORTED_MECHANISMS:
        raise SyntheticValidationError(
            f"Unsupported mechanism {mechanism!r}; "
            f"supported: {list(SUPPORTED_MECHANISMS)}."
        )
    if mechanism not in SUPPORTED_SERVICE_MECHANISMS.get(target_service, ()):
        raise SyntheticValidationError(
            f"Unsupported combination ({target_service!r}, {mechanism!r})."
        )

    if isinstance(request_volume, bool) or not isinstance(request_volume, int):
        raise SyntheticValidationError("request_volume must be an integer.")
    vol_min = int(LIMITS["request_volume"]["min"])
    vol_max = int(LIMITS["request_volume"]["max"])
    if not (vol_min <= request_volume <= vol_max):
        raise SyntheticValidationError(
            f"request_volume must be between {vol_min} and {vol_max}."
        )

    if isinstance(failure_rate, bool) or not isinstance(failure_rate, (int, float)):
        raise SyntheticValidationError("failure_rate must be a finite number.")
    rate = float(failure_rate)
    if not math.isfinite(rate) or not (0.0 <= rate <= 1.0):
        raise SyntheticValidationError("failure_rate must be between 0.0 and 1.0.")

    if isinstance(duration_s, bool) or not isinstance(duration_s, int):
        raise SyntheticValidationError("duration_s must be an integer.")
    dur_min = int(LIMITS["duration_s"]["min"])
    dur_max = int(LIMITS["duration_s"]["max"])
    if not (dur_min <= duration_s <= dur_max):
        raise SyntheticValidationError(
            f"duration_s must be between {dur_min} and {dur_max}."
        )

    if seed is None:
        resolved_seed = random.SystemRandom().randint(0, int(LIMITS["seed"]["max"]))
    else:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise SyntheticValidationError("seed must be an integer.")
        seed_max = int(LIMITS["seed"]["max"])
        if not (0 <= seed <= seed_max):
            raise SyntheticValidationError(f"seed must be between 0 and {seed_max}.")
        resolved_seed = seed

    normalized_end: str | None = None
    if window_end is not None:
        if not isinstance(window_end, str) or not window_end.strip():
            raise SyntheticValidationError("window_end must be a non-empty RFC3339 string.")
        normalized_end = _parse_utc_window_end(window_end).isoformat()

    return SyntheticGenerationParams(
        target_service=target_service,
        mechanism=mechanism,
        request_volume=request_volume,
        failure_rate=rate,
        duration_s=duration_s,
        seed=resolved_seed,
        window_end=normalized_end,
    )


def _pick_route(rng: random.Random, service: str) -> str:
    routes = _SERVICE_ROUTES[service]
    r = rng.random()
    acc = 0.0
    for route, weight in routes:
        acc += weight
        if r <= acc:
            return route
    return routes[-1][0]


def _upstream_cluster(service: str) -> str:
    return f"outbound|8080||{service}.payments.svc.cluster.local"


def _sha_hex(rng: random.Random) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(7))


def generate_synthetic_telemetry(params: SyntheticGenerationParams) -> GeneratedTelemetry:
    """Generate internally consistent observation-only telemetry without ground-truth labels."""
    rng = random.Random(params.seed)
    if params.window_end is not None:
        win_end = _parse_utc_window_end(params.window_end)
    else:
        # Deterministic timestamp anchored by seed so identical (params, seed) share source_hash.
        win_end = _BASE_ANCHOR_UTC + timedelta(seconds=(params.seed % 86_400))
    win_start = win_end - timedelta(seconds=params.duration_s)
    win_start_iso = win_start.isoformat()
    win_end_iso = win_end.isoformat()

    def at_offset(offset_s: int) -> str:
        clamped = max(0, min(params.duration_s - 1, offset_s))
        return (win_start + timedelta(seconds=clamped)).isoformat()

    target = params.target_service
    cluster = _upstream_cluster(target)
    primary_route = _SERVICE_ROUTES[target][0][0]
    edge_labels = {"service": EDGE_SERVICE, "source": "gateway-edge"}

    base_rows: list[list[Any]] = []
    for i in range(params.request_volume):
        sec = (i * params.duration_s) // params.request_volume
        base_rows.append([
            sec,
            _pick_route(rng, target),
            EDGE_SERVICE,
            "success",
            1,
            False,
            False,
            max(8, int(rng.gauss(48, 10))),
        ])

    metrics: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []
    spans: list[dict[str, Any]] = []
    revisions: list[dict[str, Any]] = []
    rows: list[list[Any]] = []

    def add_metric(mid: str, name: str, labels: dict[str, str], value: float | int) -> None:
        metrics.append({
            "id": mid,
            "name": name,
            "labels": dict(labels),
            "window_start": win_start_iso,
            "window_end": win_end_iso,
            "value": value,
        })

    def add_log(lid: str, offset_s: int, service: str, level: str, msg_obj: dict[str, Any], trace_id: str) -> None:
        logs.append({
            "id": lid,
            "timestamp": at_offset(offset_s),
            "service": service,
            "level": level,
            "message": json.dumps(msg_obj, sort_keys=True, separators=(",", ":")),
            "trace_id": trace_id,
        })

    def add_span(
        sid: str,
        trace_id: str,
        span_id: str,
        parent_span_id: str | None,
        service: str,
        kind: str,
        status: str,
        offset_s: int,
        duration_ms: float,
        attrs: dict[str, Any],
    ) -> None:
        spans.append({
            "id": sid,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "service": service,
            "span_kind": kind,
            "status_code": status,
            "start_time": at_offset(offset_s),
            "duration_ms": duration_ms,
            "attributes": attrs,
        })

    change_offset = max(30, params.duration_s - 240)
    change_at = (win_start - timedelta(seconds=120)).isoformat()

    if params.mechanism == "connection_pool_exhaustion":
        rows = base_rows
        failed_count = int(round(params.request_volume * params.failure_rate))
        failed_indices = set(rng.sample(range(params.request_volume), failed_count))
        for idx in failed_indices:
            rows[idx][3] = "error"
            rows[idx][7] = max(1, int(rng.gauss(4, 2)))

        overflow_total = failed_count + int(round(failed_count * 0.1)) if failed_count else 0
        add_metric("MET-SYN-1", "http_requests_total", edge_labels, params.request_volume)
        add_metric("MET-SYN-2", "http_requests_errors_total", edge_labels, failed_count)
        add_metric(
            "MET-SYN-3",
            "envoy_cluster_upstream_cx_overflow",
            {"cluster": cluster, "reporter": "source", "workload": EDGE_SERVICE},
            overflow_total,
        )
        add_metric(
            "MET-SYN-4",
            "envoy_cluster_upstream_rq_pending_overflow",
            {"cluster": cluster, "reporter": "source", "workload": EDGE_SERVICE},
            failed_count,
        )
        add_metric(
            "MET-SYN-5",
            "envoy_cluster_upstream_cx_active",
            {"cluster": cluster, "workload": EDGE_SERVICE},
            20 if failed_count > 0 else 120,
        )
        add_metric(
            "MET-SYN-6",
            "envoy_cluster_circuit_breakers_default_cx_open",
            {"cluster": cluster, "workload": EDGE_SERVICE},
            1 if failed_count > 0 else 0,
        )
        add_metric(
            "MET-SYN-7",
            "istio_requests_total",
            {
                "reporter": "source",
                "source_workload": EDGE_SERVICE,
                "destination_service": target,
                "response_code": "503" if failed_count > 0 else "200",
                "response_flags": "UO" if failed_count > 0 else "-",
            },
            failed_count if failed_count > 0 else params.request_volume,
        )
        add_metric(
            "MET-SYN-8",
            "kube_deployment_status_replicas_ready",
            {"deployment": target},
            8,
        )

        tr_err = f"tr-syn-{params.seed}-01"
        tr_ok = f"tr-syn-{params.seed}-02"
        if failed_count > 0:
            add_log(
                "LOG-SYN-1",
                change_offset + 20,
                EDGE_SERVICE,
                "warn",
                {
                    "lib": "envoy-proxy",
                    "msg": "upstream connect error or disconnect/reset before headers. reset reason: overflow",
                    "upstream": target,
                    "code": 503,
                },
                tr_err,
            )
            add_log(
                "LOG-SYN-2",
                change_offset + 25,
                EDGE_SERVICE,
                "warn",
                {
                    "lib": "envoy-proxy",
                    "msg": "upstream_reset_before_response_started{overflow}",
                    "upstream": target,
                    "code": 503,
                },
                tr_err,
            )
            add_span(
                "SPN-SYN-1",
                tr_err,
                "syn-root-1",
                None,
                "gateway-edge",
                "SERVER",
                "ERROR",
                change_offset + 20,
                8.0,
                {"http.route": primary_route, "http.response.status_code": 503},
            )
            add_span(
                "SPN-SYN-2",
                tr_err,
                "syn-api-1",
                "syn-root-1",
                EDGE_SERVICE,
                "SERVER",
                "ERROR",
                change_offset + 20,
                6.0,
                {"http.route": primary_route, "http.response.status_code": 503},
            )
            add_span(
                "SPN-SYN-3",
                tr_err,
                "syn-cli-1",
                "syn-api-1",
                EDGE_SERVICE,
                "CLIENT",
                "ERROR",
                change_offset + 21,
                4.0,
                {
                    "http.response.status_code": 503,
                    "server.address": target,
                    "upstream_cluster": cluster,
                    "response_flags": "UO",
                },
            )
        add_log(
            "LOG-SYN-3",
            change_offset + 35,
            target,
            "info",
            {"msg": "request served", "status": 200, "p99_ms": 41},
            tr_ok,
        )
        add_span(
            "SPN-SYN-4",
            tr_ok,
            "syn-ok-cli",
            None,
            EDGE_SERVICE,
            "CLIENT",
            "OK",
            change_offset + 35,
            41.0,
            {"http.response.status_code": 200, "server.address": target},
        )
        add_span(
            "SPN-SYN-5",
            tr_ok,
            "syn-ok-srv",
            "syn-ok-cli",
            target,
            "SERVER",
            "OK",
            change_offset + 35,
            37.0,
            {"http.response.status_code": 200},
        )
        revisions.append({
            "id": "CFG-SYN-1",
            "repository": "infra/mesh",
            "path": f"destinationrules/{target}.yaml",
            "object_kind": "DestinationRule",
            "object_name": target,
            "field": "trafficPolicy.connectionPool.tcp.maxConnections",
            "previous_value": "200",
            "current_value": "20",
            "commit_sha": _sha_hex(rng),
            "author": "oncall.ops@kolapata.example",
            "committed_at": change_at,
            "message": f"cap {target} upstream connections during freeze",
            "is_emergency": False,
        })

    elif params.mechanism == "canary_regression":
        rows = base_rows
        canary_count = max(1, int(round(params.request_volume * 0.136)))
        canary_indices = set(rng.sample(range(params.request_volume), canary_count))
        canary_failures = int(round(canary_count * params.failure_rate))
        canary_fail_indices = set(rng.sample(sorted(canary_indices), canary_failures))
        stable_indices = [i for i in range(params.request_volume) if i not in canary_indices]
        stable_failures = min(len(stable_indices), max(0, int(round(len(stable_indices) * 0.005))))
        stable_fail_indices = set(rng.sample(stable_indices, stable_failures))

        for idx in canary_indices:
            rows[idx][5] = True
            if idx in canary_fail_indices:
                rows[idx][3] = "error"
                rows[idx][7] = max(1, int(rng.gauss(6, 2)))
        for idx in stable_fail_indices:
            rows[idx][3] = "error"
            rows[idx][7] = max(1, int(rng.gauss(320, 40)))

        stable_count = params.request_volume - canary_count
        total_errors = canary_failures + stable_failures
        canary_weight = round((canary_count / params.request_volume) * 100.0, 2)

        add_metric("MET-SYN-1", "http_requests_total", {**edge_labels, "rollout": "stable"}, stable_count)
        add_metric("MET-SYN-2", "http_requests_total", {**edge_labels, "rollout": "canary"}, canary_count)
        add_metric("MET-SYN-3", "http_requests_errors_total", {**edge_labels, "rollout": "stable"}, stable_failures)
        add_metric("MET-SYN-4", "http_requests_errors_total", {**edge_labels, "rollout": "canary"}, canary_failures)
        add_metric("MET-SYN-5", "http_requests_total", edge_labels, params.request_volume)
        add_metric("MET-SYN-6", "http_requests_errors_total", edge_labels, total_errors)
        add_metric("MET-SYN-7", "rollout_canary_weight_percent", {"rollout": EDGE_SERVICE}, canary_weight)
        add_metric(
            "MET-SYN-8",
            "kube_deployment_status_replicas_ready",
            {"deployment": f"{target}-canary"},
            2,
        )

        tr_can = f"tr-syn-{params.seed}-can"
        add_log(
            "LOG-SYN-1",
            change_offset + 15,
            EDGE_SERVICE,
            "error" if canary_failures > 0 else "info",
            {
                "lib": "envoy-proxy",
                "msg": "upstream returned 503" if canary_failures > 0 else "canary request ok",
                "subset": "canary",
                "upstream": target,
            },
            tr_can,
        )
        add_span(
            "SPN-SYN-1",
            tr_can,
            "syn-can-cli",
            None,
            EDGE_SERVICE,
            "CLIENT",
            "ERROR" if canary_failures > 0 else "OK",
            change_offset + 15,
            12.0,
            {
                "http.response.status_code": 503 if canary_failures > 0 else 200,
                "server.address": target,
                "subset": "canary",
                "response_flags": "-",
            },
        )
        add_span(
            "SPN-SYN-2",
            tr_can,
            "syn-can-srv",
            "syn-can-cli",
            target,
            "SERVER",
            "ERROR" if canary_failures > 0 else "OK",
            change_offset + 15,
            9.0,
            {"http.response.status_code": 503 if canary_failures > 0 else 200, "rollout": "canary"},
        )
        revisions.append({
            "id": "CFG-SYN-1",
            "repository": "infra/mesh",
            "path": f"destinationrules/{target}-canary.yaml",
            "object_kind": "DestinationRule",
            "object_name": f"{target}-canary",
            "field": "subsets[canary].labels.version",
            "previous_value": "v41",
            "current_value": "v42",
            "commit_sha": _sha_hex(rng),
            "author": "ci-bot@kolapata.example",
            "committed_at": change_at,
            "message": f"rollout: {target} v42 canary at {canary_weight}%",
            "is_emergency": False,
        })

    elif params.mechanism == "retry_amplification":
        failed_logical_count = int(round(params.request_volume * params.failure_rate))
        failed_logical_indices = set(rng.sample(range(params.request_volume), failed_logical_count))
        for idx, base in enumerate(base_rows):
            if idx in failed_logical_indices:
                for attempt in (1, 2, 3):
                    attempt_row = list(base)
                    attempt_row[4] = attempt
                    attempt_row[3] = "error"
                    attempt_row[7] = max(5, int(rng.gauss(280, 45)))
                    rows.append(attempt_row)
            else:
                rows.append(base)

        total_attempts = len(rows)
        retry_count = failed_logical_count * 2
        add_metric(
            "MET-SYN-1",
            "envoy_cluster_upstream_rq_total",
            {"cluster": cluster, "workload": EDGE_SERVICE},
            total_attempts,
        )
        add_metric(
            "MET-SYN-2",
            "envoy_cluster_upstream_rq_retry",
            {"cluster": cluster, "workload": EDGE_SERVICE},
            retry_count,
        )
        add_metric(
            "MET-SYN-3",
            "envoy_cluster_upstream_rq_retry_success",
            {"cluster": cluster, "workload": EDGE_SERVICE},
            0,
        )
        add_metric("MET-SYN-4", "http_requests_total", edge_labels, params.request_volume)
        add_metric("MET-SYN-5", "http_requests_errors_total", edge_labels, failed_logical_count)

        tr_rtx = f"tr-syn-{params.seed}-rtx"
        add_log(
            "LOG-SYN-1",
            change_offset + 18,
            EDGE_SERVICE,
            "warn" if failed_logical_count > 0 else "info",
            {
                "lib": "envoy-proxy",
                "msg": "retry exhausted" if failed_logical_count > 0 else "upstream ok",
                "attempts": 3 if failed_logical_count > 0 else 1,
                "upstream": target,
            },
            tr_rtx,
        )
        add_span(
            "SPN-SYN-1",
            tr_rtx,
            "syn-rtx-cli",
            None,
            EDGE_SERVICE,
            "CLIENT",
            "ERROR" if failed_logical_count > 0 else "OK",
            change_offset + 18,
            840.0 if failed_logical_count > 0 else 42.0,
            {
                "http.response.status_code": 503 if failed_logical_count > 0 else 200,
                "server.address": target,
                "response_flags": "URX" if failed_logical_count > 0 else "-",
                "retry_count": 2 if failed_logical_count > 0 else 0,
            },
        )
        add_span(
            "SPN-SYN-2",
            tr_rtx,
            "syn-rtx-srv",
            "syn-rtx-cli",
            target,
            "SERVER",
            "ERROR" if failed_logical_count > 0 else "OK",
            change_offset + 18,
            260.0 if failed_logical_count > 0 else 38.0,
            {"http.response.status_code": 503 if failed_logical_count > 0 else 200},
        )
        revisions.append({
            "id": "CFG-SYN-1",
            "repository": "infra/mesh",
            "path": f"virtualservices/payments-to-{target}.yaml",
            "object_kind": "VirtualService",
            "object_name": target,
            "field": "http[0].retries.attempts",
            "previous_value": "0",
            "current_value": "2",
            "commit_sha": _sha_hex(rng),
            "author": "service.owner@kolapata.example",
            "committed_at": change_at,
            "message": f"retry {target} calls on 5xx",
            "is_emergency": False,
        })

    # Strictly observation-only payload: ZERO ground-truth labels, expected severity, or mechanism hints.
    telemetry: dict[str, Any] = {
        "window": {"start": win_start_iso, "end": win_end_iso},
        "request_observations": {
            "columns": list(_REQUEST_COLUMNS),
            "rows": rows,
        },
        "metric_series": metrics,
        "log_lines": logs,
        "trace_spans": spans,
        "config_revisions": revisions,
        "context": {
            "services": [
                {"id": EDGE_SERVICE, "owner": "TEAM-PAYMENTS", "edge_path": True},
                {"id": target, "owner": "TEAM-CORE", "edge_path": True},
                {"id": "gateway-edge", "owner": "TEAM-PLATFORM", "edge_path": True},
            ]
        },
    }
    source_hash = canonical_payload_digest(telemetry)
    return GeneratedTelemetry(
        telemetry=telemetry,
        source_hash=source_hash,
        seed=params.seed,
        window=TimeWindow(start=win_start_iso, end=win_end_iso),
        edge_service=EDGE_SERVICE,
    )
