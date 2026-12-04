"""Unit tests for parameterized synthetic telemetry generator (G1)."""

from __future__ import annotations

from datetime import datetime
import json
import pytest

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.adapters.telemetry.normalize import normalize_requests
from backend.adapters.telemetry.synthetic_generator import (
    EDGE_SERVICE,
    SUPPORTED_MECHANISMS,
    SUPPORTED_TARGET_SERVICES,
    SyntheticValidationError,
    generate_synthetic_telemetry,
    synthetic_catalog,
    validate_generation_params,
)
from backend.application.agent_bridge import build_fixture_queries
from backend.contracts import RunContext, Scope, Severity
from backend.domain.signals.evaluation import evaluate_sli
from backend.domain.signals.impact import measure_impact
from backend.intelligence.evidence.correlator import correlate


def test_catalog_and_reproducibility() -> None:
    cat = synthetic_catalog()
    assert cat["provenance"] == "synthetic_generated"
    assert len(cat["supported_services"]) == 3
    assert len(cat["mechanisms"]) == 3

    p1 = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=1000,
        failure_rate=0.14,
        duration_s=300,
        seed=4242,
    )
    p2 = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=1000,
        failure_rate=0.14,
        duration_s=300,
        seed=4242,
    )
    g1 = generate_synthetic_telemetry(p1)
    g2 = generate_synthetic_telemetry(p2)
    assert g1.source_hash == g2.source_hash
    assert g1.telemetry == g2.telemetry

    p3 = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=1000,
        failure_rate=0.14,
        duration_s=300,
        seed=9999,
    )
    g3 = generate_synthetic_telemetry(p3)
    assert g3.source_hash != g1.source_hash


@pytest.mark.parametrize(
    "kwargs",
    [
        {"target_service": "unknown-svc", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": 0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "bgp_hijack", "request_volume": 1000, "failure_rate": 0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 50, "failure_rate": 0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 100_000, "failure_rate": 0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": True, "failure_rate": 0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": -0.1, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": 1.2, "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": float("nan"), "duration_s": 300},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": 0.1, "duration_s": 60},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": 0.1, "duration_s": 7200},
        {"target_service": "ledger-service", "mechanism": "connection_pool_exhaustion", "request_volume": 1000, "failure_rate": 0.1, "duration_s": 300, "seed": -1},
    ],
)
def test_parameter_validation_rejects_invalid_inputs(kwargs: dict) -> None:
    with pytest.raises(SyntheticValidationError):
        validate_generation_params(**kwargs)


def test_cross_signal_consistency_and_zero_ground_truth_leakage() -> None:
    for svc in SUPPORTED_TARGET_SERVICES:
        for mech in SUPPORTED_MECHANISMS:
            params = validate_generation_params(
                target_service=svc,
                mechanism=mech,
                request_volume=500,
                failure_rate=0.20,
                duration_s=300,
                seed=1234,
            )
            gen = generate_synthetic_telemetry(params)
            tel = gen.telemetry
            serialized = json.dumps(tel).lower()

            # Zero ground-truth leakage
            assert "ground_truth" not in serialized
            assert "expected_cause" not in serialized
            assert "expected_severity" not in serialized
            assert mech not in serialized

            # Valid UTC RFC3339 timestamps
            win_start = datetime.fromisoformat(tel["window"]["start"])
            win_end = datetime.fromisoformat(tel["window"]["end"])
            assert win_start < win_end
            for log in tel["log_lines"]:
                ts = datetime.fromisoformat(log["timestamp"])
                assert win_start <= ts <= win_end
            for rev in tel["config_revisions"]:
                committed = datetime.fromisoformat(rev["committed_at"])
                assert committed < win_end

            # Trace IDs link logs and spans
            span_traces = {s["trace_id"] for s in tel["trace_spans"]}
            for log in tel["log_lines"]:
                assert log["trace_id"] in span_traces


def test_observation_driven_sli_and_impact_differ_by_mechanism() -> None:
    # 1. Pool exhaustion -> SEV-1 when failure_rate=0.14
    p_pool = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=1000,
        failure_rate=0.14,
        duration_s=300,
        seed=7,
    )
    g_pool = generate_synthetic_telemetry(p_pool)
    ctx = RunContext(
        run_id="run-syn-pool",
        scope=Scope(environment="synthetic-generated", service=EDGE_SERVICE),
        as_of=g_pool.window.end,
        config_version="contract-v0.1",
        adapter_profile="synthetic-generated",
        correlation_id="corr-1",
    )
    rows_pool = tuple(
        dict(zip(g_pool.telemetry["request_observations"]["columns"], r, strict=True))
        for r in g_pool.telemetry["request_observations"]["rows"]
    )
    obs_pool, _ = normalize_requests(rows_pool, g_pool.window, ctx)
    sli_pool = evaluate_sli(obs_pool, g_pool.window, {}, ctx)
    imp_pool = measure_impact((), obs_pool, sli_pool, ctx)
    assert imp_pool.severity is Severity.SEV_1
    assert sli_pool.bad == 140

    # 2. Zero failure rate -> SEV-3 (no predefined outcome!)
    p_ok = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=1000,
        failure_rate=0.0,
        duration_s=300,
        seed=7,
    )
    g_ok = generate_synthetic_telemetry(p_ok)
    rows_ok = tuple(
        dict(zip(g_ok.telemetry["request_observations"]["columns"], r, strict=True))
        for r in g_ok.telemetry["request_observations"]["rows"]
    )
    obs_ok, _ = normalize_requests(rows_ok, g_ok.window, ctx)
    sli_ok = evaluate_sli(obs_ok, g_ok.window, {}, ctx)
    imp_ok = measure_impact((), obs_ok, sli_ok, ctx)
    assert imp_ok.severity is Severity.SEV_3
    assert sli_ok.bad == 0

    # 3. Canary regression -> canary-route exclusion removes canary failures, SEV-2 confined
    p_can = validate_generation_params(
        target_service="kyc-service",
        mechanism="canary_regression",
        request_volume=1000,
        failure_rate=1.0,
        duration_s=300,
        seed=11,
    )
    g_can = generate_synthetic_telemetry(p_can)
    rows_can = tuple(
        dict(zip(g_can.telemetry["request_observations"]["columns"], r, strict=True))
        for r in g_can.telemetry["request_observations"]["rows"]
    )
    obs_can, _ = normalize_requests(rows_can, g_can.window, ctx)
    sli_can = evaluate_sli(obs_can, g_can.window, {}, ctx)
    imp_can = measure_impact((), obs_can, sli_can, ctx)
    canary_ex = next(e for e in sli_can.exclusions if e.rule == "canary-route")
    assert canary_ex.removed_bad > 0
    assert imp_can.severity is Severity.SEV_2

    # 4. Retry amplification -> amplification > 1.0 and correlator links evidence
    p_rtx = validate_generation_params(
        target_service="fx-rates-service",
        mechanism="retry_amplification",
        request_volume=1000,
        failure_rate=0.04,
        duration_s=300,
        seed=21,
    )
    g_rtx = generate_synthetic_telemetry(p_rtx)
    rows_rtx = tuple(
        dict(zip(g_rtx.telemetry["request_observations"]["columns"], r, strict=True))
        for r in g_rtx.telemetry["request_observations"]["rows"]
    )
    obs_rtx, _ = normalize_requests(rows_rtx, g_rtx.window, ctx)
    sli_rtx = evaluate_sli(obs_rtx, g_rtx.window, {}, ctx)
    imp_rtx = measure_impact((), obs_rtx, sli_rtx, ctx)
    assert imp_rtx.impact.amplification is not None and imp_rtx.impact.amplification > 1.0

    # Correlator produces real EvidenceBundle over generated telemetry
    q = build_fixture_queries(g_pool.telemetry, "synthetic/run-syn-pool")
    from backend.contracts import Anomaly, Queries

    bundle = correlate(
        Anomaly(
            id="anom-1",
            run_id=ctx.run_id,
            scope=ctx.scope,
            window=g_pool.window,
            observed_at=g_pool.window.end,
            reason_code="SLI_BAD_REQUESTS",
            quality=sli_pool.quality,
            sli_evaluation=sli_pool,
        ),
        Queries(
            metrics=q.metrics,
            logs=q.logs,
            traces=q.traces,
            changes=FixtureChangeEventAdapter.from_fixture_dict(g_pool.telemetry),
        ),
        ctx,
    )
    assert bundle.run_id == ctx.run_id
    assert len(bundle.evidence) >= 4
