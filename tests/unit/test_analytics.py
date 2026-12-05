"""Unit tests for G6 read-only measured analytics & topology."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backend.adapters.telemetry.synthetic_generator import (
    EDGE_SERVICE,
    generate_synthetic_telemetry,
    validate_generation_params,
)
from backend.application.analytics import build_incident_analytics
from backend.contracts import (
    Actor,
    ActorRole,
    EventEnvelope,
    EventType,
    HumanDecisionState,
    ImpactSummary,
    IncidentView,
    LifecycleState,
    ProcessingStatus,
    Scope,
    Severity,
)


def _make_incident(
    *,
    incident_id: str = "INC-TEST-1",
    run_id: str = "run-test-1",
    service: str = EDGE_SERVICE,
    impact: ImpactSummary | None = None,
    gaps: tuple[str, ...] = (),
) -> IncidentView:
    return IncidentView(
        incident_id=incident_id,
        run_id=run_id,
        as_of="2026-12-03T02:10:00+00:00",
        version=1,
        lifecycle=LifecycleState.ATTRIBUTED,
        processing=ProcessingStatus.COMPLETED,
        decision=HumanDecisionState.PENDING,
        severity=Severity.SEV_1,
        severity_reason="error_rate_exceeded",
        scope=Scope(environment="synthetic-generated", service=service),
        impact=impact,
        gaps=gaps,
    )


def _make_event(
    *,
    event_type: EventType,
    payload: dict,
    version: int = 1,
    incident_id: str = "INC-TEST-1",
    run_id: str = "run-test-1",
) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"evt-{version}",
        stream_id=incident_id,
        stream_version=version,
        event_type=event_type,
        schema_version=1,
        occurred_at="2026-12-03T02:10:00+00:00",
        recorded_at="2026-12-03T02:10:01+00:00",
        actor=Actor(subject="system", role=ActorRole.SYSTEM),
        entity_id=incident_id,
        correlation_id="corr-1",
        run_id=run_id,
        payload=payload,
    )


def test_measured_buckets_and_exact_error_rates_on_synthetic_telemetry() -> None:
    params = validate_generation_params(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        request_volume=600,
        failure_rate=0.15,
        duration_s=300,
        seed=4242,
    )
    gen = generate_synthetic_telemetry(params)
    tel = gen.telemetry
    incident = _make_incident()

    sli_event = _make_event(
        event_type=EventType.INDICATOR_COMPUTED,
        version=1,
        payload={
            "simulated": False,
            "summary": {
                "sli_id": "sli-1",
                "sli": {"error_rate": 0.15, "total_requests": 600, "failed_requests": 90},
            },
        },
    )
    sev_event = _make_event(
        event_type=EventType.SEVERITY_CHANGED,
        version=2,
        payload={
            "severity": "SEV-1",
            "severity_reason": "user_visible_error_rate",
            "affected_routes": ["/v1/payments/charge"],
            "impact": {
                "observed": "90 failed requests",
                "potential": "elevated",
                "users_failed_requests": 90,
                "attempts": 600,
            },
        },
    )

    result = build_incident_analytics(
        incident,
        (sli_event, sev_event),
        tel,
        provenance="synthetic_generated",
    )

    assert result["incident_id"] == "INC-TEST-1"
    assert result["run_id"] == "run-test-1"
    assert result["provenance"] == "synthetic_generated"
    assert result["sli_summary"] == {"error_rate": 0.15, "total_requests": 600, "failed_requests": 90}
    assert result["impact_summary"]["severity"] == "SEV-1"
    assert result["impact_summary"]["users_failed_requests"] == 90
    assert result["impact_summary"]["affected_routes"] == ["/v1/payments/charge"]
    assert "RAW_OBSERVATIONS_UNAVAILABLE" not in result["gaps"]

    # 300s duration with 600 uniform requests -> 5 buckets of 120 requests each
    ts = result["time_series"]
    assert len(ts) == 5
    assert sum(b["total"] for b in ts) == 600
    total_errors = sum(b["errors"] for b in ts)
    assert total_errors == int(round(600 * 0.15))
    for bucket in ts:
        assert bucket["total"] == 120
        assert bucket["error_rate"] == bucket["errors"] / bucket["total"]
        assert isinstance(bucket["p95_latency_ms"], float)
        assert bucket["p95_latency_ms"] > 0


def test_p95_latency_is_none_when_absent_or_null_never_zero() -> None:
    incident = _make_incident()
    win_start = "2026-12-03T02:00:00+00:00"
    win_end = "2026-12-03T02:02:00+00:00"

    # Case 1: latency_ms column completely absent
    payload_no_col = {
        "window": {"start": win_start, "end": win_end},
        "request_observations": {
            "columns": ["timestamp", "route", "service", "outcome"],
            "rows": [
                [10, "/v1/pay", EDGE_SERVICE, "success"],
                [20, "/v1/pay", EDGE_SERVICE, "error"],
            ],
        },
    }
    res1 = build_incident_analytics(incident, (), payload_no_col, provenance="replay")
    assert len(res1["time_series"]) == 1
    assert res1["time_series"][0]["total"] == 2
    assert res1["time_series"][0]["errors"] == 1
    assert res1["time_series"][0]["error_rate"] == 0.5
    assert res1["time_series"][0]["p95_latency_ms"] is None

    # Case 2: latency_ms column present, but bucket 0 has only None and bucket 1 has numeric values
    payload_nulls = {
        "window": {"start": win_start, "end": win_end},
        "request_observations": {
            "columns": ["timestamp", "route", "service", "outcome", "latency_ms"],
            "rows": [
                [10, "/v1/pay", EDGE_SERVICE, "success", None],
                [15, "/v1/pay", EDGE_SERVICE, "error", None],
                [70, "/v1/pay", EDGE_SERVICE, "success", 25.0],
                [80, "/v1/pay", EDGE_SERVICE, "success", 100.0],
            ],
        },
    }
    res2 = build_incident_analytics(incident, (), payload_nulls, provenance="replay")
    assert len(res2["time_series"]) == 2
    assert res2["time_series"][0]["p95_latency_ms"] is None
    assert res2["time_series"][1]["p95_latency_ms"] == 100.0


def test_scaled_buckets_for_long_duration_stay_within_60_buckets() -> None:
    incident = _make_incident()
    start = datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc)
    end = start + timedelta(seconds=7200)
    rows = [[s, "/v1/pay", EDGE_SERVICE, "success", 20] for s in range(0, 7200, 120)]
    payload = {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "request_observations": {
            "columns": ["timestamp", "route", "service", "outcome", "latency_ms"],
            "rows": rows,
        },
    }
    res = build_incident_analytics(incident, (), payload, provenance="replay")
    assert len(res["time_series"]) == 60
    assert all(b["total"] == 1 for b in res["time_series"])


def test_raw_observations_unavailable_when_payload_is_none() -> None:
    incident = _make_incident(impact=None, gaps=("EXISTING_GAP",))
    res = build_incident_analytics(incident, (), None, provenance="replay")
    assert res["sli_summary"] is None
    assert res["impact_summary"] is None
    assert res["time_series"] == []
    assert res["topology"] == {"nodes": [], "edges": []}
    assert res["gaps"] == ["EXISTING_GAP", "RAW_OBSERVATIONS_UNAVAILABLE"]


def test_observed_vs_inferred_topology_and_zero_fabricated_connections() -> None:
    incident = _make_incident(service="checkout-api")

    # Empty spans/metrics/revisions -> zero fabricated connections
    empty_payload = {
        "window": {"start": "2026-12-03T02:00:00+00:00", "end": "2026-12-03T02:05:00+00:00"},
        "request_observations": {"columns": ["timestamp", "outcome"], "rows": [[10, "success"]]},
        "trace_spans": [],
        "metric_series": [],
        "config_revisions": [],
    }
    res_empty = build_incident_analytics(incident, (), empty_payload, provenance="replay")
    assert res_empty["topology"] == {"nodes": [], "edges": []}

    # Real observed + inferred signals
    payload = {
        "window": {"start": "2026-12-03T02:00:00+00:00", "end": "2026-12-03T02:05:00+00:00"},
        "request_observations": {"columns": ["timestamp", "outcome"], "rows": [[10, "success"]]},
        "trace_spans": [
            {
                "id": "SPN-1",
                "trace_id": "tr-1",
                "span_id": "s1",
                "parent_span_id": None,
                "service": "gateway-edge",
                "span_kind": "SERVER",
                "status_code": "ERROR",
                "attributes": {},
            },
            {
                "id": "SPN-2",
                "trace_id": "tr-1",
                "span_id": "s2",
                "parent_span_id": "s1",
                "service": "checkout-api",
                "span_kind": "CLIENT",
                "status_code": "ERROR",
                "attributes": {"server.address": "ledger-service"},
            },
        ],
        "metric_series": [
            {
                "id": "MET-1",
                "name": "istio_requests_total",
                "labels": {
                    "source_workload": "checkout-api",
                    "destination_service": "ledger-service",
                    "response_code": "503",
                },
                "value": 12,
            }
        ],
        "config_revisions": [
            {
                "id": "CFG-1",
                "object_name": "kyc-service",
            },
            {
                # Self-target should not create a self-loop inferred edge
                "id": "CFG-2",
                "object_name": "checkout-api",
            },
        ],
    }

    res = build_incident_analytics(incident, (), payload, provenance="replay")
    topo = res["topology"]
    node_ids = [n["id"] for n in topo["nodes"]]
    assert node_ids == ["checkout-api", "gateway-edge", "kyc-service", "ledger-service"]

    edges = {(e["source"], e["target"], e["observation_type"]): e for e in topo["edges"]}
    assert len(edges) == 3

    # Parent span -> child span observed edge
    e_gw = edges[("gateway-edge", "checkout-api", "observed")]
    assert e_gw["evidence_refs"] == ["SPN-2"]
    assert e_gw["error_count"] == 1

    # CLIENT span + metric_series deduplicated into single observed edge
    e_led = edges[("checkout-api", "ledger-service", "observed")]
    assert e_led["evidence_refs"] == ["MET-1", "SPN-2"]
    assert e_led["error_count"] == 13

    # Config revision inferred edge
    e_inf = edges[("checkout-api", "kyc-service", "inferred")]
    assert e_inf["change_ref"] == "CFG-1"
    assert e_inf["rationale"] == "Inferred from correlated configuration revision target"
