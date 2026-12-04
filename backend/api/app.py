"""Local API for durable, provisional fixture replay intake."""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _event_from_json
from backend.application.intake import ReplayIntake, project_incident, run_from_event
from backend.contracts import (
    ClockMode,
    DataQuality,
    EvidenceKind,
    EvidenceRef,
    IdempotencyConflictError,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    Run,
    RunReading,
    RunStatus,
    TimeWindow,
    canonical_payload_digest,
)

_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
_INDEX = _ROOT / "index.json"


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_ref: str
    reading: RunReading = RunReading.CORRECTED


def _catalog() -> dict:
    return json.loads(_INDEX.read_text(encoding="utf-8"))


def _fixture(dataset_ref: str) -> tuple[dict, str]:
    catalog = _catalog()
    allowed = {f"corrected/{item['file']}" for item in catalog["scenarios"]}
    if dataset_ref not in allowed:
        raise HTTPException(400, "Unknown approved corrected fixture")
    path = (_ROOT / dataset_ref.removeprefix("corrected/")).resolve()
    if not path.is_relative_to(_ROOT.resolve()):
        raise HTTPException(400, "Fixture path escapes catalog root")
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _intake_events():
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT body FROM platform_audit.events "
            "WHERE body->>'event_type' = %s AND body->'payload'->>'provisional' = 'true' "
            "ORDER BY body->>'recorded_at' DESC",
            ("incident_detected",),
        )
        return tuple(_event_from_json(row[0]) for row in cur.fetchall())


def _run_event(run_id: str):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT body FROM platform_audit.events WHERE body->>'run_id' = %s "
            "AND body->'payload'->>'provisional' = 'true' LIMIT 1",
            (run_id,),
        )
        row = cur.fetchone()
    return _event_from_json(row[0]) if row else None


def _store() -> PostgresAuditStore:
    return PostgresAuditStore(project_incident)


Store = Annotated[PostgresAuditStore, Depends(_store)]


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM platform_audit.events LIMIT 1")
        yield

    app = FastAPI(title="Cha-Bagan Incident Desk", version="0.1.0", lifespan=lifespan)
    # These shared port doubles are available for integration but never
    # presented as measured telemetry or as a completed investigation.
    app.state.query_doubles = {
        "metrics": InMemoryMetricsQuery(), "logs": InMemoryLogQuery(),
        "traces": InMemoryTraceQuery(), "changes": InMemoryChangeEvent(),
    }
    app.add_middleware(
        CORSMiddleware,
        allow_origins=("http://localhost:5173", "http://127.0.0.1:5173"),
        allow_credentials=False,
        allow_methods=("GET", "POST"),
        allow_headers=("Content-Type", "Idempotency-Key"),
    )

    @app.get("/livez")
    def livez():
        return {"status": "ok", "service": "cha-bagan-incident-desk"}

    @app.get("/readyz")
    def readyz():
        try:
            with _connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1 FROM platform_audit.events LIMIT 1")
            return {"status": "ready", "database": "connected", "mode": "provisional-intake"}
        except (psycopg.Error, OSError, KeyError):
            raise HTTPException(503, "PostgreSQL audit store unavailable") from None

    @app.get("/api/v1/scenarios")
    def scenarios():
        catalog = _catalog()
        return {"reading": "corrected", "scenarios": [
            {"id": item["id"], "title": item["title"],
             "dataset_ref": f"corrected/{item['file']}"}
            for item in catalog["scenarios"]
        ]}

    @app.post("/api/v1/runs", status_code=202)
    def start_run(
        body: ReplayRequest,
        store: Store,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        if body.reading is not RunReading.CORRECTED:
            raise HTTPException(400, "Only corrected fixture replay is available")
        fixture, source_hash = _fixture(body.dataset_ref)
        window = fixture["window"]
        source_window = TimeWindow(start=window["start"], end=window["end"])
        run = Run(
            id=f"run-{uuid4()}", dataset_ref=body.dataset_ref, reading=body.reading,
            source_hash=source_hash, clock_mode=ClockMode.REPLAY,
            original_window=source_window, mapped_window=source_window,
            adapter_profile="fixture-corrected", config_version="contract-v0.1",
            status=RunStatus.DEGRADED, seed=_catalog()["seed"],
        )
        key = idempotency_key or canonical_payload_digest({
            "dataset_ref": body.dataset_ref, "reading": body.reading.value,
            "source_hash": source_hash,
        })
        if len(key) > 256 or not key.strip():
            raise HTTPException(400, "Invalid Idempotency-Key")
        try:
            persisted, incident_id, replayed = ReplayIntake(store).start(
                run, key=key,
                metric_ids=tuple(item["id"] for item in fixture.get("metric_series", ())),
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {**jsonable_encoder(persisted), "incident_id": incident_id,
                "provisional": True, "replayed": replayed,
                "detail": "Intake persisted; signal and investigation engines pending"}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str):
        event = _run_event(run_id)
        if event is None:
            raise HTTPException(404, "Run not found")
        return {**jsonable_encoder(run_from_event(event)),
                "incident_id": event.stream_id, "provisional": True}

    @app.get("/api/v1/incidents")
    def incidents(store: Store):
        return {"items": [jsonable_encoder(store.load_projection(event.stream_id))
                          for event in _intake_events()], "next_cursor": None}

    @app.get("/api/v1/incidents/{incident_id}")
    def incident(incident_id: str, store: Store):
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        return jsonable_encoder(view)

    @app.get("/api/v1/history/{entity_id}")
    def history(entity_id: str, store: Store):
        events = store.read(entity_id)
        if not events:
            raise HTTPException(404, "History not found")
        return {"items": jsonable_encoder(events), "next_cursor": None}

    @app.get("/api/v1/evidence/{ref}")
    def evidence(ref: str):
        if not ref.startswith("ev-") or "-metric-" not in ref:
            raise HTTPException(404, "Evidence not found")
        run_id, metric_id = ref[3:].rsplit("-metric-", 1)
        event = _run_event(run_id)
        if event is None:
            raise HTTPException(404, "Evidence not found")
        run = run_from_event(event)
        fixture, source_hash = _fixture(run.dataset_ref)
        if source_hash != run.source_hash:
            raise HTTPException(409, "Fixture changed since replay intake")
        metric = next((item for item in fixture["metric_series"] if item["id"] == metric_id), None)
        if metric is None:
            raise HTTPException(404, "Evidence not found")
        evidence_ref = EvidenceRef(
            id=ref, run_id=run_id, kind=EvidenceKind.METRIC,
            entity_ref=metric["labels"].get("service", metric["name"]),
            source_ref=f"fixture:{run.dataset_ref}#metric_series/{metric_id}",
            raw_digest=canonical_payload_digest(metric), adapter="fixture-corrected",
            quality=DataQuality.MEASURED,
            window=TimeWindow(metric["window_start"], metric["window_end"]),
        )
        return {**jsonable_encoder(evidence_ref), "raw": metric, "provenance": "fixture"}

    return app


app = create_app()
