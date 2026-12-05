"""Read-only measured analytics and topology builder (G6)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import math
from typing import Any

from backend.application.intake import latest_sli_summary
from backend.contracts import EventEnvelope, EventType, IncidentView


def _parse_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_impact_summary(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
) -> dict[str, Any] | None:
    """Extract latest SEVERITY_CHANGED impact + metadata, or fall back to incident.impact."""
    for event in reversed(events):
        if event.event_type is EventType.SEVERITY_CHANGED and isinstance(event.payload.get("impact"), dict):
            impact_dict = dict(event.payload["impact"])
            return {
                "severity": event.payload.get("severity"),
                "severity_reason": event.payload.get("severity_reason"),
                **impact_dict,
                "affected_routes": list(event.payload.get("affected_routes") or ()),
            }
    if incident.impact is not None:
        return {
            "severity": incident.severity.value,
            "severity_reason": incident.severity_reason,
            **asdict(incident.impact),
            "affected_routes": [],
        }
    return None


def _percentile_95(values: list[float]) -> float | None:
    """Compute 95th percentile strictly from observed numeric latencies."""
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return float(ordered[idx])


def _is_error_row(row_map: dict[str, Any]) -> bool:
    if "outcome" in row_map and row_map["outcome"] is not None:
        return str(row_map["outcome"]).strip().lower() not in ("success", "ok")
    if "status_code" in row_map and row_map["status_code"] is not None:
        try:
            return int(row_map["status_code"]) >= 400
        except (TypeError, ValueError):
            return False
    return False


def _parse_offset_seconds(raw_ts: Any, win_start: datetime) -> float | None:
    if isinstance(raw_ts, bool) or raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        return val if math.isfinite(val) else None
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return None
        try:
            val = float(text)
            return val if math.isfinite(val) else None
        except ValueError:
            pass
        try:
            dt = _parse_utc(text)
            return (dt - win_start).total_seconds()
        except ValueError:
            return None
    return None


def _build_time_series(payload: dict[str, Any] | None) -> tuple[list[dict[str, Any]], bool]:
    """Bucket request_observations into 60s (or scaled <= 60 buckets) time series."""
    if not isinstance(payload, dict):
        return [], False
    window = payload.get("window")
    obs = payload.get("request_observations")
    if not isinstance(window, dict) or not isinstance(obs, dict):
        return [], False
    start_raw = window.get("start")
    end_raw = window.get("end")
    columns = obs.get("columns")
    rows = obs.get("rows")
    if (
        not isinstance(start_raw, str)
        or not isinstance(end_raw, str)
        or not isinstance(columns, (list, tuple))
        or not isinstance(rows, (list, tuple))
    ):
        return [], False

    try:
        win_start = _parse_utc(start_raw)
        win_end = _parse_utc(end_raw)
    except ValueError:
        return [], False

    duration_s = (win_end - win_start).total_seconds()
    if duration_s <= 0:
        return [], False

    step_s = 60 if duration_s <= 3600 else math.ceil(duration_s / 60)
    col_names = [str(c) for c in columns]

    buckets: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        row_map = {col_names[i]: row[i] for i in range(min(len(col_names), len(row)))}
        offset_s = _parse_offset_seconds(row_map.get("timestamp"), win_start)
        if offset_s is None or offset_s < 0 or offset_s > duration_s:
            continue
        if offset_s == duration_s:
            bucket_idx = max(0, int((duration_s - 1e-9) // step_s))
        else:
            bucket_idx = int(offset_s // step_s)

        bucket = buckets.get(bucket_idx)
        if bucket is None:
            bucket = {"total": 0, "errors": 0, "latencies": []}
            buckets[bucket_idx] = bucket

        bucket["total"] += 1
        if _is_error_row(row_map):
            bucket["errors"] += 1

        raw_lat = row_map.get("latency_ms")
        if raw_lat is not None and not isinstance(raw_lat, bool) and isinstance(raw_lat, (int, float)):
            lat_f = float(raw_lat)
            if math.isfinite(lat_f):
                bucket["latencies"].append(lat_f)

    series: list[dict[str, Any]] = []
    for bucket_idx in sorted(buckets):
        b = buckets[bucket_idx]
        total = b["total"]
        errors = b["errors"]
        bucket_ts = (win_start + timedelta(seconds=bucket_idx * step_s)).isoformat()
        series.append({
            "timestamp": bucket_ts,
            "total": total,
            "errors": errors,
            "error_rate": (errors / total) if total > 0 else None,
            "p95_latency_ms": _percentile_95(b["latencies"]),
        })
    return series, True


def _is_span_error(span: dict[str, Any]) -> bool:
    status = span.get("status_code")
    if isinstance(status, str) and status.strip().upper() == "ERROR":
        return True
    attrs = span.get("attributes")
    if isinstance(attrs, dict):
        code = attrs.get("http.response.status_code")
        if isinstance(code, (int, float)) and not isinstance(code, bool) and code >= 400:
            return True
    return False


def _is_metric_error(metric: dict[str, Any]) -> int:
    labels = metric.get("labels")
    if not isinstance(labels, dict):
        return 0
    raw_code = labels.get("response_code")
    if raw_code is None:
        return 0
    try:
        code = int(str(raw_code).strip())
    except ValueError:
        return 0
    if code < 400:
        return 0
    val = metric.get("value")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return max(0, int(round(float(val))))
    return 1


def _build_topology(
    incident: IncidentView,
    payload: dict[str, Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Build observed and inferred topology strictly from persisted payload signals."""
    if not isinstance(payload, dict):
        return {"nodes": [], "edges": []}

    nodes_set: set[str] = set()
    observed_edges: dict[tuple[str, str], dict[str, Any]] = {}
    inferred_edges: dict[tuple[str, str], dict[str, Any]] = {}

    def record_observed(src: str, dst: str, ref: str | None, error_inc: int) -> None:
        if not src or not dst or src == dst:
            return
        nodes_set.add(src)
        nodes_set.add(dst)
        key = (src, dst)
        entry = observed_edges.get(key)
        if entry is None:
            entry = {
                "source": src,
                "target": dst,
                "observation_type": "observed",
                "evidence_refs": set(),
                "error_count": 0,
            }
            observed_edges[key] = entry
        if ref:
            entry["evidence_refs"].add(ref)
        entry["error_count"] += error_inc

    spans = payload.get("trace_spans") or ()
    if isinstance(spans, (list, tuple)):
        span_by_trace_and_id: dict[tuple[str, str], dict[str, Any]] = {}
        span_by_id: dict[str, dict[str, Any]] = {}
        for span in spans:
            if not isinstance(span, dict):
                continue
            sid = span.get("span_id")
            if isinstance(sid, str) and sid:
                tid = str(span.get("trace_id") or "")
                span_by_trace_and_id[(tid, sid)] = span
                span_by_id[sid] = span

        for span in spans:
            if not isinstance(span, dict):
                continue
            svc = span.get("service")
            if not isinstance(svc, str) or not svc.strip():
                continue
            svc = svc.strip()
            nodes_set.add(svc)
            ref = span.get("source_ref") or span.get("id")
            ref_str = str(ref) if ref else None
            err_inc = 1 if _is_span_error(span) else 0

            parent_id = span.get("parent_span_id")
            if isinstance(parent_id, str) and parent_id:
                tid = str(span.get("trace_id") or "")
                parent = span_by_trace_and_id.get((tid, parent_id)) or span_by_id.get(parent_id)
                if isinstance(parent, dict):
                    parent_svc = parent.get("service")
                    if isinstance(parent_svc, str) and parent_svc.strip():
                        record_observed(parent_svc.strip(), svc, ref_str, err_inc)

            kind = span.get("span_kind") or span.get("kind")
            attrs = span.get("attributes")
            if (
                isinstance(kind, str)
                and kind.strip().upper() == "CLIENT"
                and isinstance(attrs, dict)
            ):
                server_addr = attrs.get("server.address")
                if isinstance(server_addr, str) and server_addr.strip():
                    record_observed(svc, server_addr.strip(), ref_str, err_inc)

    metrics = payload.get("metric_series") or ()
    if isinstance(metrics, (list, tuple)):
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            labels = metric.get("labels")
            if not isinstance(labels, dict):
                continue
            src = labels.get("source_workload")
            dst = labels.get("destination_service")
            if isinstance(src, str) and src.strip() and isinstance(dst, str) and dst.strip():
                ref = metric.get("source_ref") or metric.get("id")
                ref_str = str(ref) if ref else None
                record_observed(src.strip(), dst.strip(), ref_str, _is_metric_error(metric))

    revisions = payload.get("config_revisions") or ()
    scope_svc = incident.scope.service.strip() if isinstance(incident.scope.service, str) else ""
    if scope_svc and isinstance(revisions, (list, tuple)):
        for rev in revisions:
            if not isinstance(rev, dict):
                continue
            obj_name = rev.get("object_name")
            if not isinstance(obj_name, str) or not obj_name.strip():
                continue
            target_name = obj_name.strip()
            if target_name == scope_svc:
                continue
            nodes_set.add(scope_svc)
            nodes_set.add(target_name)
            change_ref = str(rev.get("source_ref") or rev.get("id") or rev.get("commit_sha") or "")
            key = (scope_svc, target_name)
            entry = inferred_edges.get(key)
            if entry is None:
                entry = {
                    "source": scope_svc,
                    "target": target_name,
                    "observation_type": "inferred",
                    "change_refs": set(),
                    "rationale": "Inferred from correlated configuration revision target",
                }
                inferred_edges[key] = entry
            if change_ref:
                entry["change_refs"].add(change_ref)

    edges: list[dict[str, Any]] = []
    for key in sorted(observed_edges):
        raw = observed_edges[key]
        edges.append({
            "source": raw["source"],
            "target": raw["target"],
            "observation_type": "observed",
            "evidence_refs": sorted(raw["evidence_refs"]),
            "error_count": raw["error_count"],
        })
    for key in sorted(inferred_edges):
        raw = inferred_edges[key]
        sorted_refs = sorted(raw["change_refs"])
        edges.append({
            "source": raw["source"],
            "target": raw["target"],
            "observation_type": "inferred",
            "change_ref": sorted_refs[0] if sorted_refs else None,
            "evidence_refs": sorted_refs,
            "rationale": raw["rationale"],
        })

    nodes = [
        {
            "id": node_id,
            "label": node_id,
            "role": "edge" if node_id == scope_svc else "service",
        }
        for node_id in sorted(nodes_set)
    ]
    return {"nodes": nodes, "edges": edges}


def build_incident_analytics(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
    payload: dict[str, Any] | None,
    *,
    provenance: str,
) -> dict[str, Any]:
    """Compute strictly read-only measured analytics & topology from events and run payload."""
    sli_summary = latest_sli_summary(events)
    impact_summary = _extract_impact_summary(incident, events)
    time_series, has_observations = _build_time_series(payload)
    topology = _build_topology(incident, payload)

    gaps: list[str] = []
    for g in incident.gaps:
        if g not in gaps:
            gaps.append(g)
    if not has_observations and "RAW_OBSERVATIONS_UNAVAILABLE" not in gaps:
        gaps.append("RAW_OBSERVATIONS_UNAVAILABLE")

    return {
        "incident_id": incident.incident_id,
        "run_id": incident.run_id,
        "provenance": provenance,
        "sli_summary": sli_summary,
        "impact_summary": impact_summary,
        "time_series": time_series,
        "topology": topology,
        "gaps": gaps,
    }
