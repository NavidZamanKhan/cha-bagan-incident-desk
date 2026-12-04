from datetime import datetime, timedelta, timezone
from typing import Any
from backend.contracts.common import RunContext, TimeWindow
from backend.contracts.models import RequestObservation

REQUIRED = ("timestamp", "route", "service", "outcome", "attempt_number", "is_canary", "mesh_rejected")

def status_for(row: dict[str, Any]) -> int:
    if row["outcome"] == "success":
        return 200
    return 429 if row["mesh_rejected"] else 503

def normalize_requests(rows: tuple[dict[str, Any], ...], window: TimeWindow,
    context: RunContext) -> tuple[tuple[RequestObservation, ...], tuple[str, ...]]:
    start = datetime.fromisoformat(window.start.replace("Z", "+00:00")).astimezone(timezone.utc)
    observations, gaps = [], []
    for n, row in enumerate(rows, start=1):
        req_id = f"REQ-{n:05d}"
        missing = [k for k in REQUIRED if row.get(k) is None]
        if missing:
            gaps.append(f"MISSING_FIELD:{req_id}:{','.join(missing)}")  
            continue
        at = start + timedelta(seconds=int(row["timestamp"]))
        observations.append(RequestObservation(
            id=req_id, run_id=context.run_id, source_ref=f"{context.run_id}/{req_id}",
            offset_s=int(row["timestamp"]), observed_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            service=row["service"], route=row["route"], status_code=status_for(row),
            latency_ms=float(row.get("latency_ms") or 0), attempt=int(row["attempt_number"]),
            is_canary=bool(row["is_canary"]), mesh_rejected=bool(row["mesh_rejected"]),
        ))
    return tuple(observations), tuple(gaps)