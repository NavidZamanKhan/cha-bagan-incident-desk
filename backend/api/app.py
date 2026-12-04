"""Local API for durable, provisional fixture replay intake."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from backend.adapters.persistence._postgres import PostgresAuditStore
from backend.adapters.persistence.memory import MemoryAuditStore
from backend.application.intake import ReplayIntake, project_incident, run_from_event
from backend.application.pipeline import PipelineComponents, PipelineOrchestrator, pipeline_progress
from backend.contracts import (
    ClockMode,
    DataQuality,
    ErrorCode,
    EvidenceKind,
    EvidenceRef,
    IdempotencyConflictError,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    Queries,
    Run,
    RunReading,
    RunStatus,
    StaleVersionError,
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


def _store(request: Request) -> PostgresAuditStore | MemoryAuditStore:
    return request.app.state.audit_store


Store = Annotated[PostgresAuditStore | MemoryAuditStore, Depends(_store)]


def create_app(pipeline_profiles: Mapping[str, PipelineComponents] | None = None) -> FastAPI:
    configured_pg = "CHA_BAGAN_PG_PASSWORD_FILE" in os.environ
    backend = os.getenv("CHA_BAGAN_STORE_BACKEND") or ("postgres" if configured_pg else "memory")
    if backend not in ("postgres", "memory"):
        raise ValueError(f"Unknown audit store backend: {backend}")
    if backend == "postgres" and not configured_pg:
        raise ValueError("PostgreSQL mode requires CHA_BAGAN_PG_PASSWORD_FILE")
    audit_store = (PostgresAuditStore(project_incident) if backend == "postgres"
                   else MemoryAuditStore(project_incident))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if backend == "postgres":
            audit_store.check_ready()
        yield

    app = FastAPI(title="Cha-Bagan Incident Desk", version="0.1.0", lifespan=lifespan)
    app.state.audit_store = audit_store
    app.state.store_mode = "postgres" if backend == "postgres" else "non-durable-memory"

    def error_response(status: int, code: ErrorCode | str, message: str, detail: str):
        return JSONResponse(status_code=status, content={
            "error": str(code.value if isinstance(code, ErrorCode) else code),
            "message": message, "detail": detail,
        })

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_request: Request, exc: StarletteHTTPException):
        if isinstance(exc.detail, dict) and {"error", "message", "detail"} <= exc.detail.keys():
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        code = (ErrorCode.UNKNOWN_ENTITY if exc.status_code == 404 else
                ErrorCode.INVALID_FIELD if exc.status_code in (400, 422) else
                ErrorCode.IDEMPOTENCY_CONFLICT if exc.status_code == 409 else
                ErrorCode.STORE_UNAVAILABLE if exc.status_code == 503 else "HTTP_ERROR")
        return error_response(exc.status_code, code, str(exc.detail), str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError):
        fields = ", ".join(".".join(map(str, item["loc"])) for item in exc.errors())
        return error_response(422, ErrorCode.INVALID_FIELD, "Request validation failed", fields)

    @app.exception_handler(IdempotencyConflictError)
    async def idempotency_error(_request: Request, _exc: IdempotencyConflictError):
        return error_response(409, ErrorCode.IDEMPOTENCY_CONFLICT,
                              "Idempotency key conflict", "Key was used with a different payload")

    @app.exception_handler(StaleVersionError)
    async def stale_error(_request: Request, _exc: StaleVersionError):
        return error_response(409, ErrorCode.STALE_VERSION,
                              "Incident version conflict", "Reload the incident and retry")

    @app.exception_handler(psycopg.Error)
    async def store_error(_request: Request, _exc: psycopg.Error):
        return error_response(503, ErrorCode.STORE_UNAVAILABLE,
                              "Audit store unavailable", "PostgreSQL operation failed")

    @app.exception_handler(Exception)
    async def application_error(_request: Request, _exc: Exception):
        return error_response(500, "INTERNAL_ERROR",
                              "Application error", "Unhandled application failure")
    # These shared port doubles are available for integration but never
    # presented as measured telemetry or as a completed investigation.
    app.state.query_doubles = {
        "metrics": InMemoryMetricsQuery(), "logs": InMemoryLogQuery(),
        "traces": InMemoryTraceQuery(), "changes": InMemoryChangeEvent(),
    }
    doubles = app.state.query_doubles
    profiles = pipeline_profiles or {
        "contract_double": PipelineComponents(
            queries=Queries(doubles["metrics"], doubles["logs"], doubles["traces"],
                            doubles["changes"]),
        ),
    }
    selected_profile = os.getenv("CHA_BAGAN_PIPELINE_PROFILE", "contract_double")
    if selected_profile not in profiles:
        raise ValueError(f"Unknown pipeline profile: {selected_profile}")
    app.state.pipeline_profile = selected_profile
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
        if backend == "postgres":
            try:
                audit_store.check_ready()
            except (psycopg.Error, OSError, KeyError):
                raise HTTPException(503, {
                    "error": ErrorCode.STORE_UNAVAILABLE.value,
                    "message": "Audit store unavailable",
                    "detail": "Configured PostgreSQL is not ready",
                }) from None
            return {"status": "ready", "database": "connected", "mode": "postgres"}
        return {"status": "ready", "database": "not-configured",
                "mode": "non-durable-memory"}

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
        persisted, incident_id, replayed = ReplayIntake(store).start(
            run, key=key,
            metric_ids=tuple(item["id"] for item in fixture.get("metric_series", ())),
        )
        components = profiles[selected_profile]
        rows = None
        if components.normalize_requests is not None:
            block = fixture["request_observations"]
            rows = tuple(dict(zip(block["columns"], row, strict=True))
                         for row in block["rows"])
        progress = PipelineOrchestrator(store, components).run(
            persisted, incident_id, source_rows=rows,
        )
        return {**jsonable_encoder(persisted), "incident_id": incident_id,
                "provisional": True, "replayed": replayed,
                "detail": "Intake persisted; signal and investigation engines pending",
                "pipeline": progress, "store_mode": app.state.store_mode}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str, store: Store):
        event = store.find_run_event(run_id)
        if event is None:
            raise HTTPException(404, "Run not found")
        return {**jsonable_encoder(run_from_event(event)),
                "incident_id": event.stream_id, "provisional": True,
                "pipeline": pipeline_progress(store.read(event.stream_id)),
                "store_mode": app.state.store_mode}

    @app.get("/api/v1/incidents")
    def incidents(store: Store):
        return {"items": [jsonable_encoder(store.load_projection(event.stream_id))
                          for event in store.list_intake_events()], "next_cursor": None}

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
    def evidence(ref: str, store: Store):
        if not ref.startswith("ev-") or "-metric-" not in ref:
            raise HTTPException(404, "Evidence not found")
        run_id, metric_id = ref[3:].rsplit("-metric-", 1)
        event = store.find_run_event(run_id)
        if event is None:
            raise HTTPException(404, "Evidence not found")
        run = run_from_event(event)
        fixture, source_hash = _fixture(run.dataset_ref)
        if source_hash != run.source_hash:
            raise HTTPException(409, {"error": ErrorCode.SOURCE_UNAVAILABLE.value,
                                      "message": "Fixture changed since replay intake",
                                      "detail": "Source hash differs from the persisted run"})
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
