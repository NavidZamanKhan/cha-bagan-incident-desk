from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from backend.domain.signals.models import RequestObservation, ScenarioData, Window

REQUIRED_COLUMNS = (
    "timestamp",
    "route",
    "service",
    "outcome",
    "attempt_number",
    "is_canary",
    "mesh_rejected",
)

def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without UTC offset: {value!r}")
    return parsed.astimezone(timezone.utc)

def load_scenario(path: str | Path) -> ScenarioData:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)

    window = Window(
        start=_parse_time(data["window"]["start"]),
        end=_parse_time(data["window"]["end"]),
    )

    block = data["request_observations"]
    columns = block["columns"]
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise ValueError(f"fixture is missing request columns: {missing}")
    col = {name: i for i, name in enumerate(columns)}
    has_latency = "latency_ms" in col

    requests = [
        RequestObservation(
            id=f"REQ-{n:05d}",
            timestamp=window.start + timedelta(seconds=row[col["timestamp"]]),
            route=row[col["route"]],
            service=row[col["service"]],
            outcome=row[col["outcome"]],
            attempt_number=int(row[col["attempt_number"]]),
            is_canary=bool(row[col["is_canary"]]),
            mesh_rejected=bool(row[col["mesh_rejected"]]),
            latency_ms=row[col["latency_ms"]] if has_latency else None,
        )
        for n, row in enumerate(block["rows"], start=1)
    ]

    return ScenarioData(
        scenario=data.get("scenario", ""),
        title=data.get("title", ""),
        reading=data.get("reading", "part1"),
        window=window,
        requests=requests,
        metric_series=data.get("metric_series", []),
        log_lines=data.get("log_lines", []),
        trace_spans=data.get("trace_spans", []),
        config_revisions=data.get("config_revisions", []),
        context=data.get("context", {}),
    )
