"""Local API for durable, provisional fixture replay intake."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Annotated, Any, Literal
from uuid import uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.adapters.notification.local import LocalSinkNotification
from backend.adapters.persistence._postgres import PostgresAuditStore
from backend.adapters.persistence.authorization import (
    MemoryAuthorization,
    PostgresAuthorization,
    configure_trace_hooks,
)
from backend.adapters.persistence.memory import MemoryAuditStore
from backend.adapters.persistence.notifications import (
    MemoryAlertNotificationStore,
    PostgresAlertNotificationStore,
)
from backend.adapters.telemetry.runtime import (
    configure_telemetry,
    correlation_scope,
    current_correlation_id,
    current_trace_id,
    current_traceparent,
)
from backend.adapters.telemetry.synthetic_generator import (
    SyntheticValidationError,
    synthetic_catalog,
)
from backend.adapters.verification.live_queries import (
    LokiRequestLogQuery,
    PrometheusRequestMetricsQuery,
)
from backend.api.auth import BearerIdentities
from backend.api.cors import allowed_origins
from backend.api.demo import COOKIE, DemoSessions
from backend.application.agent_bridge import (
    AgentInvestigationService,
    AgentRunnerFn,
    build_deterministic_agent_runner,
    build_fixture_queries,
)
from backend.application.alerts import AlertPolicy, PlatformAlertService
from backend.application.analytics import build_incident_analytics
from backend.application.commands import PlatformIncidentCommand
from backend.application.corrections import correction_from_event
from backend.application.intake import (
    ReplayIntake,
    infer_edge_service,
    latest_sli_summary,
    project_incident,
    run_from_event,
)
from backend.application.learning import InvalidCorrection, LearningService, latest_review
from backend.application.pipeline import PipelineComponents, PipelineOrchestrator, pipeline_progress
from backend.application.postfix_live import LivePostFixSource, receipt_binding_digest
from backend.application.safety_context import build_safety_snapshot, planned_action_from_command
from backend.application.sli_bridge import build_signals_sli_callables
from backend.application.slo_config import load_raw_slo_config
from backend.application.synthetic import SyntheticIncidentService, SyntheticRunRegistry
from backend.application.verification import (
    HoldPolicy,
    PostFixEvidence,
    RecoveryVerificationService,
)
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    ClockMode,
    CommandRequest,
    DataQuality,
    EffectReceipt,
    ErrorCode,
    EventEnvelope,
    EventType,
    EvidenceKind,
    EvidenceRef,
    IdempotencyConflictError,
    IncidentClosure,
    InMemoryChangeEvent,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryNotification,
    InMemoryTraceQuery,
    LifecycleState,
    Notification,
    Outcome,
    Queries,
    ReceiptStatus,
    Run,
    RunContext,
    RunReading,
    RunStatus,
    SafetySnapshot,
    Scope,
    StaleVersionError,
    SyncObservation,
    TimeWindow,
    VerifyRecoveryFn,
    canonical_payload_digest,
)
from backend.domain.safety import evaluate_guards
from backend.domain.safety.plan import plan_recovery
from backend.domain.signals.impact import measure_impact
from backend.intelligence.agent.brief import build_incident_brief
from backend.intelligence.agent.pir import format_pir_markdown
from backend.intelligence.agent.recommendations import (
    build_candidate_actions,
    format_recommendation_item,
)
from backend.intelligence.evidence.correlator import correlate
from backend.intelligence.evidence.attribution import attribute

_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "corrected"
_INDEX = _ROOT / "index.json"


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_ref: str
    reading: RunReading = RunReading.CORRECTED


class DemoSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: ActorRole


class SyntheticIncidentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_service: str = Field(min_length=1, max_length=128)
    mechanism: str = Field(min_length=1, max_length=128)
    request_volume: int
    failure_rate: float
    duration_s: int
    seed: int | None = None


class InvestigateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str | None = Field(default=None, max_length=500)
    focus: Literal["all", "metrics", "logs", "traces", "changes"] = "all"


class ReviewCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    before_ref: str = Field(min_length=1, max_length=256)
    after_ref: str = Field(min_length=1, max_length=256)
    rationale: str = Field(min_length=1, max_length=2000)
    evidence_refs: tuple[str, ...] = Field(min_length=1, max_length=100)
    supersedes: str | None = Field(default=None, min_length=1, max_length=256)


class EvaluationLabel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cause_key: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    should_abstain: bool | None = None

    @field_validator("should_abstain")
    @classmethod
    def valid_label(cls, value: bool | None, info):
        if value is True and info.data.get("cause_key") is not None:
            raise ValueError("A case labelled for abstention cannot also name an expected cause")
        return value


class EvaluationDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    dataset_version: str = Field(min_length=1)
    labels: dict[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], EvaluationLabel]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject", "edit", "correct"]
    action_digest: str = Field(min_length=1)
    plan_version: int = Field(gt=0)
    rationale: str = ""
    expires_at: str | None = None

    @field_validator("expires_at")
    @classmethod
    def valid_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("expires_at must be a timezone-aware timestamp") from exc
        if parsed.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return parsed.astimezone(UTC).isoformat()


class ProposalCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_ref: str = Field(min_length=1)
    after: dict = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)
    rationale: str = Field(min_length=1)
    before: dict | None = None
    feature_signature: str | None = None
    supersedes: str | None = None


class KillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    rationale: str = ""


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: AutonomyLevel


class TransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lifecycle: LifecycleState
    rationale: str = ""


class SliSampleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window_start: str
    window_end: str
    request_observations: list[dict]


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str
    desired_sha: str
    applied_sha: str | None = None
    synced: bool | None = None
    observed_at: str | None = None
    detail: str | None = None


class VerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_ref: str = Field(min_length=1)
    target: str = "unknown"
    provider_ref: str | None = None
    sync_observation: SyncInput | None = None
    post_effect_sli: list[SliSampleInput] = Field(default_factory=list)
    min_intervals: int | None = None
    min_hold_seconds: int | None = None
    min_coverage: float | None = None
    require_sync: bool | None = None


class ClosureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verified_ref: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    config_version: str = Field(default="contract-v0.1", min_length=1)
    incident_budget: dict | None = None


class ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str
    plan_version: int
    action_id: str
    target: str
    operation: str
    args: dict
    target_revision: str
    policy_version: str
    evidence_refs: list[str]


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


def create_app(
    pipeline_profiles: Mapping[str, PipelineComponents] | None = None,
    actor_provider: Callable[[Request], Actor | None] | None = None,
    trusted_subjects: frozenset[str] = frozenset(),
    agent_runner: AgentRunnerFn | None = None,
    verify_recovery: VerifyRecoveryFn | None = None,
    hold_policy: HoldPolicy | None = None,
    notification_port: Notification | None = None,
    alert_policy: AlertPolicy | None = None,
    post_fix_source: Callable[[str, Run, str], PostFixEvidence | None] | None = None,
    live_post_fix_source: Callable[[str, Run, EventEnvelope, Scope], PostFixEvidence | None] | None = None,
    trusted_sync_source: Callable[[str, Run, EventEnvelope], SyncObservation | None] | None = None,
) -> FastAPI:
    configured_pg = bool(os.getenv("CHA_BAGAN_PG_PASSWORD_FILE") or os.getenv("CHA_BAGAN_PG_DSN"))
    backend = os.getenv("CHA_BAGAN_STORE_BACKEND") or ("postgres" if configured_pg else "memory")
    if backend not in ("postgres", "memory"):
        raise ValueError(f"Unknown audit store backend: {backend}")
    if backend == "postgres" and not configured_pg:
        raise ValueError("PostgreSQL mode requires CHA_BAGAN_PG_PASSWORD_FILE or CHA_BAGAN_PG_DSN")
    if (os.getenv("CHA_BAGAN_DEPLOYMENT_MODE") in ("render", "isolated-demo")
            or os.getenv("RENDER") == "true") and backend != "postgres":
        raise ValueError("Deployed platform requires PostgreSQL")
    if os.getenv("CHA_BAGAN_DEPLOYMENT_MODE") not in (None, "local", "render", "isolated-demo"):
        raise ValueError("Unknown deployment mode")
    audit_store = (PostgresAuditStore(project_incident) if backend == "postgres"
                   else MemoryAuditStore(project_incident))
    live_metrics_url = os.getenv("CHA_BAGAN_POSTFIX_PROMETHEUS_URL")
    live_logs_url = os.getenv("CHA_BAGAN_POSTFIX_LOKI_URL")
    if live_post_fix_source is None and live_metrics_url and live_logs_url:
        live_post_fix_source = LivePostFixSource(
            PrometheusRequestMetricsQuery(live_metrics_url),
            LokiRequestLogQuery(live_logs_url),
        )
    auth_file = os.getenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE")
    identities = BearerIdentities(auth_file) if auth_file else None
    demo = DemoSessions(identities, backend)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if backend == "postgres":
            audit_store.check_ready()
            demo.check_ready()
        yield

    app = FastAPI(title="Cha-Bagan Incident Desk", version="0.1.0", lifespan=lifespan)
    app.state.telemetry = configure_telemetry()
    configure_trace_hooks(current_correlation_id, current_trace_id, current_traceparent)
    app.state.audit_store = audit_store
    app.state.demo_sessions = demo
    label_file = os.getenv("CHA_BAGAN_EVALUATION_LABELS_FILE")
    evaluation = (EvaluationDataset.model_validate_json(Path(label_file).read_bytes())
                  if label_file else None)
    held_out = frozenset(evaluation.labels) if evaluation else frozenset()
    learning = LearningService(audit_store, audit_store.list_intake_events, held_out)
    app.state.store_mode = "postgres" if backend == "postgres" else "non-durable-memory"

    @app.middleware("http")
    async def observe_request(request: Request, call_next):
        started = perf_counter()
        outcome = "5xx"
        with correlation_scope(request.headers.get("X-Correlation-ID")) as correlation_id, \
                app.state.telemetry.span("platform.api") as span:
            try:
                response = await call_next(request)
                outcome = f"{response.status_code // 100}xx"
                if span is not None:
                    route = request.scope.get("route")
                    span.set_attribute("http.route", getattr(route, "path", "unmatched"))
                    span.set_attribute("http.response.status_code", response.status_code)
                response.headers["X-Correlation-ID"] = correlation_id
                response.headers["X-Trace-ID"] = current_trace_id() or ""
                return response
            finally:
                app.state.telemetry.record("api", outcome, perf_counter() - started)
    app.state.auth_ledger = (PostgresAuthorization() if backend == "postgres"
                             else MemoryAuthorization(audit_store))
    app.state.alert_store = (PostgresAlertNotificationStore() if backend == "postgres"
                             else MemoryAlertNotificationStore(audit_store))
    app.state.notification_port = (
        notification_port
        if notification_port is not None
        else (LocalSinkNotification() if backend == "postgres" else InMemoryNotification())
    )
    app.state.alert_service = PlatformAlertService(
        app.state.alert_store,
        app.state.notification_port,
        policy=alert_policy,
    )
    resolved_agent_runner = (
        agent_runner if agent_runner is not None else build_deterministic_agent_runner()
    )
    effective_subjects = trusted_subjects | (identities.subjects if identities else frozenset())
    if resolved_agent_runner is not None:
        effective_subjects |= frozenset({"agent-local"})
    def _resolve_run_payload(
        run: Run,
        intake_event: EventEnvelope | None = None,
    ) -> tuple[dict[str, Any], str, str, str]:
        if run.adapter_profile == "synthetic-generated":
            event_obj = intake_event or audit_store.find_run_event(run.id)
            if event_obj is None:
                raise HTTPException(404, {
                    "error": ErrorCode.SOURCE_UNAVAILABLE.value,
                    "message": "Synthetic run intake event unavailable",
                    "detail": f"Run {run.id} intake event was not found in AuditStore",
                })
            try:
                telemetry, src_hash = app.state.synthetic_service.resolve_telemetry(run, event_obj)
            except LookupError as exc:
                raise HTTPException(404, {
                    "error": ErrorCode.SOURCE_UNAVAILABLE.value,
                    "message": "Synthetic run telemetry unavailable",
                    "detail": str(exc),
                }) from exc
            except ValueError as exc:
                raise HTTPException(409, {
                    "error": ErrorCode.SOURCE_UNAVAILABLE.value,
                    "message": "Synthetic telemetry hash mismatch",
                    "detail": str(exc),
                }) from exc
            return telemetry, src_hash, "synthetic_generated", "synthetic-generated"
        fixture_data, src_hash = _fixture(run.dataset_ref)
        return fixture_data, src_hash, "fixture", "fixture-corrected"

    def snapshot_for_action(command: CommandRequest, actor: Actor):
        events = audit_store.read(command.incident_id or "")
        if not events:
            return None
        try:
            run = run_from_event(events[0])
            fixture, source_hash, _, _ = _resolve_run_payload(run, events[0])
            if source_hash != run.source_hash:
                return None
            approvals, recent = (
                app.state.auth_ledger.safety_evidence(
                    command.incident_id or "", canonical_payload_digest(command.payload),
                    command.payload.get("plan_version"),
                ) if backend == "postgres" else ((), 0)
            )
            return build_safety_snapshot(
                command, actor, run, events, fixture,
                app.state.auth_ledger.get_autonomy_level(command.incident_id or ""),
                app.state.auth_ledger.get_kill_state(), approvals, recent,
            )
        except (KeyError, TypeError, ValueError, OSError, HTTPException):
            return None

    app.state.command_service = PlatformIncidentCommand(
        audit_store,
        app.state.auth_ledger,
        effective_subjects,
        evaluate_guards=evaluate_guards,
        snapshot_provider=snapshot_for_action,
        action_provider=planned_action_from_command,
        authoritative_guard=True,
        max_actions_per_hour=3,
        may_access_scope=(identities.may_access if identities else None),
    )
    app.state.agent_service = AgentInvestigationService(
        app.state.command_service,
        app.state.auth_ledger,
        agent_runner=resolved_agent_runner,
        agent_actor=Actor("agent-local", ActorRole.AGENT),
    )
    app.state.verification_service = RecoveryVerificationService(
        app.state.command_service,
        verify_recovery=verify_recovery,
        default_hold_policy=hold_policy,
    )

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
    default_profiles: dict[str, PipelineComponents] = {
        "contract_double": PipelineComponents(
            queries=Queries(doubles["metrics"], doubles["logs"], doubles["traces"],
                            doubles["changes"]),
        ),
    }
    slo_policy, slo_version = load_raw_slo_config()
    signals_sli = build_signals_sli_callables()
    if signals_sli is not None:
        default_profiles["signals_real"] = PipelineComponents(
            queries=Queries(doubles["metrics"], doubles["logs"], doubles["traces"],
                            doubles["changes"]),
            mode="integrated",
            normalize_requests=signals_sli[0],
            evaluate_sli=signals_sli[1],
            correlate=correlate,
            attribute=attribute,
            measure_impact=measure_impact,
            plan_recovery=plan_recovery,
        )
    profiles = pipeline_profiles or default_profiles
    selected_profile = os.getenv("CHA_BAGAN_PIPELINE_PROFILE", "contract_double")
    if selected_profile not in profiles:
        raise ValueError(f"Unknown pipeline profile: {selected_profile}")
    app.state.pipeline_profile = selected_profile
    app.state.synthetic_registry = SyntheticRunRegistry()
    app.state.synthetic_service = SyntheticIncidentService(
        audit_store,
        app.state.synthetic_registry,
        slo_policy=slo_policy,
        slo_version=slo_version,
        alert_service=app.state.alert_service,
        learning=learning,
        store_mode=app.state.store_mode,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins(os.getenv("CHA_BAGAN_CORS_ORIGINS")),
        allow_credentials=False,
        allow_methods=("GET", "POST", "PATCH", "PUT"),
        allow_headers=("Authorization", "Content-Type", "Idempotency-Key", "If-Match"),
    )

    @app.get("/livez")
    def livez():
        return {"status": "ok", "service": "cha-bagan-incident-desk"}

    @app.get("/metrics")
    def metrics():
        content = app.state.telemetry.metrics_text()
        if content is None:
            raise HTTPException(503, "Prometheus metrics dependency unavailable")
        return Response(content, media_type="text/plain; version=0.0.4; charset=utf-8")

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

    @app.get("/api/v1/synthetic/catalog")
    def get_synthetic_catalog():
        return synthetic_catalog()

    @app.post(
        "/api/v1/synthetic/incidents",
        status_code=202,
        dependencies=[Depends(HTTPBearer(auto_error=False))],
        responses={
            403: {"description": "Trusted actor required"},
            409: {"description": "Idempotency conflict"},
            422: {"description": "Invalid synthetic parameters"},
        },
    )
    def generate_synthetic_incident(
        body: SyntheticIncidentRequest,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        actor = trusted_actor(request)
        require_scope(actor, Scope(environment="synthetic-generated", service="payments-api"))
        if idempotency_key is not None and (not idempotency_key.strip() or len(idempotency_key) > 256):
            return error_response(
                422,
                ErrorCode.INVALID_FIELD,
                "Invalid Idempotency-Key",
                "Idempotency-Key must be a non-empty string up to 256 characters",
            )

        def _snapshot_for_pipeline(
            inc_id: str,
            run_obj: Run,
            telemetry_dict: dict[str, Any],
            ev_tuple: tuple[EventEnvelope, ...],
        ):
            revs = telemetry_dict.get("config_revisions") or ()
            dated_revs = [item for item in revs if isinstance(item, dict)
                          and item.get("object_name") and item.get("committed_at")]
            rev = max(dated_revs, key=lambda item: item["committed_at"], default=None)
            if rev is None or not ev_tuple:
                return None
            cmd = CommandRequest(
                command_type="open_revert_pr",
                incident_id=inc_id,
                run_id=run_obj.id,
                payload={
                    "target": (f"{rev['object_kind']}/{rev['object_name']}"
                               if rev.get("object_kind") and rev.get("object_name")
                               else rev.get("object_name") or rev.get("target")),
                    "target_revision": rev.get("commit_sha") or rev.get("revision"),
                    "evidence_refs": list(ev_tuple[0].evidence_refs[:1]),
                },
            )
            return build_safety_snapshot(
                cmd,
                actor,
                run_obj,
                ev_tuple,
                telemetry_dict,
                app.state.auth_ledger.get_autonomy_level(inc_id),
                app.state.auth_ledger.get_kill_state(),
            )

        syn_components = (
            profiles[selected_profile]
            if pipeline_profiles is not None
            else None
        )
        try:
            return app.state.synthetic_service.generate_incident(
                body.model_dump(),
                actor=actor,
                components=syn_components,
                idempotency_key=idempotency_key,
                safety_snapshot_factory=_snapshot_for_pipeline,
            )
        except SyntheticValidationError as exc:
            return error_response(
                422,
                ErrorCode.INVALID_FIELD,
                "Invalid synthetic generation parameters",
                str(exc),
            )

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
            adapter_profile="fixture-corrected", config_version=slo_version,
            status=RunStatus.DEGRADED, seed=_catalog()["seed"],
        )
        key = idempotency_key or canonical_payload_digest({
            "dataset_ref": body.dataset_ref, "reading": body.reading.value,
            "source_hash": source_hash, "config_version": slo_version,
        })
        if len(key) > 256 or not key.strip():
            raise HTTPException(400, "Invalid Idempotency-Key")
        persisted, incident_id, replayed = ReplayIntake(store).start(
            run, key=key,
            metric_ids=tuple(item["id"] for item in fixture.get("metric_series", ())),
            service=infer_edge_service(fixture),
        )
        components = profiles[selected_profile]
        if pipeline_profiles is None and selected_profile == "signals_real":
            fixture_queries = build_fixture_queries(fixture, persisted.dataset_ref)
            components = replace(
                components,
                queries=Queries(
                    fixture_queries.metrics, fixture_queries.logs, fixture_queries.traces,
                    FixtureChangeEventAdapter.from_fixture_dict(fixture),
                ),
            )
        rows = None
        if components.normalize_requests is not None:
            block = fixture["request_observations"]
            rows = tuple(dict(zip(block["columns"], row, strict=True))
                         for row in block["rows"])
        orchestrator = PipelineOrchestrator(store, components, slo_policy=slo_policy, learning=learning)
        run_snapshot: SafetySnapshot | None = None
        if components.plan_recovery is not None:
            revs = fixture.get("config_revisions") or ()
            dated_revs = [item for item in revs if isinstance(item, dict)
                          and item.get("object_name") and item.get("committed_at")]
            rev = max(dated_revs, key=lambda item: item["committed_at"], default=None)
            ev_tuple = store.read(incident_id)
            if rev is not None and ev_tuple:
                cmd = CommandRequest(
                    command_type="open_revert_pr",
                    incident_id=incident_id,
                    run_id=persisted.id,
                    payload={
                    "target": (f"{rev['object_kind']}/{rev['object_name']}"
                               if rev.get("object_kind") and rev.get("object_name")
                               else rev.get("object_name") or rev.get("target")),
                        "target_revision": rev.get("commit_sha") or rev.get("revision"),
                        "evidence_refs": list(ev_tuple[0].evidence_refs[:1]),
                    },
                )
                run_snapshot = build_safety_snapshot(
                    cmd,
                    Actor(subject="pipeline", role=ActorRole.SYSTEM),
                    persisted,
                    ev_tuple,
                    fixture,
                    app.state.auth_ledger.get_autonomy_level(incident_id),
                    app.state.auth_ledger.get_kill_state(),
                )
        progress = orchestrator.run(
            persisted, incident_id, source_rows=rows, safety_snapshot=run_snapshot,
        )
        if orchestrator.last_sli is not None:
            intake_events = store.read(incident_id)
            ev_refs = intake_events[0].evidence_refs if intake_events else ()
            app.state.alert_service.evaluate_sli_alert(
                orchestrator.last_sli,
                incident_id=incident_id,
                run_id=persisted.id,
                evidence_refs=ev_refs,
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
                "provenance": event.payload.get("provenance", "fixture"),
                "pipeline": pipeline_progress(store.read(event.stream_id)),
                "store_mode": app.state.store_mode}

    @app.get("/api/v1/incidents")
    def incidents(request: Request, store: Store):
        return {"items": [jsonable_encoder(visible_view(store.load_projection(event.stream_id), request))
                          for event in store.list_intake_events()], "next_cursor": None}

    @app.get("/api/v1/incidents/{incident_id}")
    def incident(incident_id: str, request: Request, store: Store):
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        visible = visible_view(view, request)
        graph = None
        try:
            require_scope(trusted_actor(request), view.scope)
            graph = next((event.payload["dependency_graph"] for event in reversed(store.read(incident_id))
                          if event.event_type is EventType.EVIDENCE_LINKED
                          and isinstance(event.payload.get("dependency_graph"), dict)), None)
        except HTTPException:
            pass
        return {**jsonable_encoder(visible), "dependency_graph": graph}

    @app.get("/api/v1/history/{entity_id}")
    def history(entity_id: str, request: Request, store: Store):
        actor = trusted_actor(request)
        view = store.load_projection(entity_id)
        if view is not None:
            require_scope(actor, view.scope)
        elif actor.role not in (ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD):
            raise HTTPException(403, "Incident-scoped read required")
        events = store.read(entity_id)
        if not events:
            raise HTTPException(404, "History not found")
        return {"items": jsonable_encoder(events), "next_cursor": None}

    @app.get("/api/v1/incidents/{incident_id}/slo")
    def incident_slo(incident_id: str, request: Request, store: Store):
        actor = trusted_actor(request)
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        require_scope(actor, view.scope)
        sli = latest_sli_summary(events)
        gaps = tuple(dict.fromkeys(
            gap for event in events if event.payload.get("stage") in ("observe", "correlate")
            for gap in event.payload.get("gaps", ()) if isinstance(gap, str)
        ))
        return {
            "incident_id": incident_id,
            "run_id": events[0].run_id,
            "status": ("measured" if sli and sli.get("quality") == "measured" else
                       "insufficient_data" if sli else "unavailable"),
            "sli": sli,
            "gaps": gaps if sli is not None else tuple(dict.fromkeys((*gaps, "SLI_UNAVAILABLE"))),
        }

    @app.get("/api/v1/incidents/{incident_id}/trajectory")
    def trajectory(incident_id: str, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        steps = [
            {"event_id": e.event_id, "stream_version": e.stream_version,
             "recorded_at": e.recorded_at, **e.payload}
            for e in events if e.event_type is EventType.AGENT_STEP_RECORDED
        ]
        return {"items": jsonable_encoder(steps), "next_cursor": None}

    @app.get("/api/v1/incidents/{incident_id}/proposals")
    def proposals(incident_id: str, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        proposal_types = (
            EventType.PLAN_PROPOSED,
            EventType.CAUSE_ATTRIBUTED,
            EventType.APPROVAL_REQUESTED,
        )
        items = [
            {"event_id": e.event_id, "event_type": e.event_type.value,
             "stream_version": e.stream_version, "recorded_at": e.recorded_at,
             "actor": jsonable_encoder(e.actor), "payload": e.payload}
            for e in events if e.event_type in proposal_types
        ]
        return {"items": jsonable_encoder(items), "next_cursor": None}

    @app.post(
        "/api/v1/incidents/{incident_id}/investigate",
        dependencies=[Depends(HTTPBearer(auto_error=False))],
        responses={403: {"description": "Trusted operator required"}},
    )
    def investigate(
        incident_id: str,
        request: Request,
        store: Store,
        body: InvestigateRequest | None = None,
    ):
        actor = trusted_actor(request)
        if actor.role not in (
            ActorRole.SRE_ON_CALL,
            ActorRole.SRE_LEAD,
            ActorRole.MESH_OWNER,
            ActorRole.SERVICE_OWNER,
            ActorRole.MANAGER,
        ):
            raise HTTPException(403, {
                "error": ErrorCode.FORBIDDEN.value,
                "message": "Operator role required",
                "detail": f"Actor role {actor.role.value} cannot invoke AI investigation",
            })
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        run = run_from_event(events[0])
        payload, source_hash, provenance, _ = _resolve_run_payload(run, events[0])
        if source_hash != run.source_hash:
            raise HTTPException(409, {"error": ErrorCode.SOURCE_UNAVAILABLE.value,
                                      "message": "Telemetry source changed since replay intake",
                                      "detail": "Source hash differs from the persisted run"})
        base_queries = build_fixture_queries(payload, run.dataset_ref)
        queries = Queries(
            metrics=base_queries.metrics,
            logs=base_queries.logs,
            traces=base_queries.traces,
            changes=FixtureChangeEventAdapter.from_fixture_dict(payload),
        )
        env_name = "synthetic-generated" if provenance == "synthetic_generated" else "fixture-replay"
        run_context = RunContext(
            run_id=run.id,
            scope=Scope(environment=env_name, service=events[0].payload.get("service")),
            as_of=run.original_window.end,
            config_version=run.config_version,
            adapter_profile=run.adapter_profile,
            correlation_id=incident_id,
        )
        try:
            result = app.state.agent_service.investigate(
                incident_id,
                run_context,
                queries,
                question=body.question if body is not None else None,
                focus=body.focus if body is not None else "all",
                requester=actor,
            )
        except LookupError:
            raise HTTPException(503, {
                "error": ErrorCode.SOURCE_UNAVAILABLE.value,
                "message": "AgentLoop unavailable",
                "detail": "Bounded AgentLoop runner is not configured in this runtime",
            }) from None
        return jsonable_encoder({**result, "learning_review": latest_review(store.read(incident_id))})

    @app.get("/api/v1/incidents/{incident_id}/brief")
    def get_incident_brief(incident_id: str, request: Request, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        view = visible_view(store.load_projection(incident_id), request)
        if view is None:
            raise HTTPException(404, "Incident not found")
        provenance = str(events[0].payload.get("provenance") or "fixture")
        return jsonable_encoder(
            build_incident_brief(
                view,
                events,
                provenance=provenance,
                sli_summary=latest_sli_summary(events),
                learning_review=latest_review(events),
            )
        )

    @app.get("/api/v1/incidents/{incident_id}/recommendations")
    def get_incident_recommendations(incident_id: str, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        run = run_from_event(events[0])
        payload, source_hash, provenance, _ = _resolve_run_payload(run, events[0])
        if source_hash != run.source_hash:
            raise HTTPException(409, {"error": ErrorCode.SOURCE_UNAVAILABLE.value,
                                      "message": "Telemetry source changed since replay intake",
                                      "detail": "Source hash differs from the persisted run"})
        persisted_refs = tuple(dict.fromkeys(
            ref for ev in events if ev.run_id == run.id
            for ref in (*ev.evidence_refs, *(ev.payload.get("evidence_refs") or ()))
            if isinstance(ref, str) and ref.strip()
        ))
        actions = build_candidate_actions(
            view,
            payload.get("config_revisions") or (),
            evidence_refs=persisted_refs,
        )
        kill_state = app.state.auth_ledger.get_kill_state()
        kill_active = bool(kill_state.get("kill_enabled", True))
        autonomy = app.state.auth_ledger.get_autonomy_level(incident_id)
        preview_actor = Actor("policy-preview", ActorRole.SRE_ON_CALL)
        revs = payload.get("config_revisions") or ()
        items = []
        for action in actions:
            rev_sha = action.args.get("revision") or next(
                (r.get("commit_sha") for r in revs if r.get("object_name") == action.target),
                None,
            )
            cmd = CommandRequest(
                command_type="open_revert_pr",
                incident_id=incident_id,
                run_id=run.id,
                payload={
                    "target": action.target,
                    "target_revision": rev_sha,
                    "evidence_refs": list(action.evidence_refs),
                },
            )
            snapshot = build_safety_snapshot(
                cmd, preview_actor, run, events, payload, autonomy, kill_state,
            )
            if snapshot is None:
                snapshot = SafetySnapshot(
                    incident_id=incident_id,
                    incident_version=events[-1].stream_version,
                    target=action.target,
                    target_revision=str(rev_sha or "unknown"),
                    controller_state=None,
                    sync_window=None,
                    human_change=None,
                    autonomy_level=autonomy,
                    kill_switch_active=kill_active,
                    approval_refs=(),
                    recent_actions=0,
                    max_actions_per_hour=3,
                    evidence_refs=action.evidence_refs,
                )
            trace = evaluate_guards(action, snapshot, slo_policy)
            items.append(
                format_recommendation_item(
                    action,
                    trace,
                    kill_switch_active=kill_active,
                    autonomy_level=autonomy,
                )
            )
        return jsonable_encoder({
            "incident_id": incident_id,
            "run_id": run.id,
            "provenance": provenance,
            "real_remediation_enabled": False,
            "kill_switch_active": kill_active,
            "autonomy_level": autonomy.value,
            "recommendations": items,
        })

    @app.get("/api/v1/incidents/{incident_id}/analytics")
    def get_incident_analytics(incident_id: str, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        run = run_from_event(events[0])
        payload, source_hash, provenance, _ = _resolve_run_payload(run, events[0])
        if source_hash != run.source_hash:
            raise HTTPException(409, {"error": ErrorCode.SOURCE_UNAVAILABLE.value,
                                      "message": "Telemetry source changed since replay intake",
                                      "detail": "Source hash differs from the persisted run"})
        return jsonable_encoder(
            build_incident_analytics(view, events, payload, provenance=provenance)
        )

    @app.get("/api/v1/evidence/{ref}")
    def evidence(ref: str, store: Store):
        if not ref.startswith("ev-") or "-metric-" not in ref:
            raise HTTPException(404, "Evidence not found")
        run_id, metric_id = ref[3:].rsplit("-metric-", 1)
        event = store.find_run_event(run_id)
        if event is None:
            raise HTTPException(404, "Evidence not found")
        run = run_from_event(event)
        payload, source_hash, provenance, adapter_name = _resolve_run_payload(run, event)
        if source_hash != run.source_hash:
            raise HTTPException(409, {"error": ErrorCode.SOURCE_UNAVAILABLE.value,
                                      "message": "Telemetry source changed since replay intake",
                                      "detail": "Source hash differs from the persisted run"})
        metric = next((item for item in payload["metric_series"] if item["id"] == metric_id), None)
        if metric is None:
            raise HTTPException(404, "Evidence not found")
        evidence_ref = EvidenceRef(
            id=ref, run_id=run_id, kind=EvidenceKind.METRIC,
            entity_ref=metric["labels"].get("service", metric["name"]),
            source_ref=f"{provenance}:{run.dataset_ref}#metric_series/{metric_id}",
            raw_digest=canonical_payload_digest(metric), adapter=adapter_name,
            quality=DataQuality.MEASURED,
            window=TimeWindow(metric["window_start"], metric["window_end"]),
        )
        return {**jsonable_encoder(evidence_ref), "raw": metric, "provenance": provenance}

    def trusted_actor(request: Request) -> Actor:
        actor = actor_provider(request) if actor_provider else None
        if not isinstance(actor, Actor) or actor.subject not in trusted_subjects:
            actor = (identities.authenticate(request.headers.get("Authorization"))
                     if identities is not None else None)
        if actor is None:
            actor = demo.authenticate(request)
        if not isinstance(actor, Actor):
            raise HTTPException(403, {"error": ErrorCode.FORBIDDEN.value,
                                      "message": "Trusted actor required",
                                      "detail": "No verified server-side identity was supplied"})
        return actor

    def require_scope(actor: Actor, scope: Scope) -> None:
        allowed = (identities.may_access(actor, scope) if identities else
                   actor.role in (ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD))
        if not allowed:
            raise HTTPException(403, "Actor is not authorized for this incident scope")

    def visible_view(view, request: Request):
        if view is None or (view.attribution is None and not view.plans):
            return view
        try:
            require_scope(trusted_actor(request), view.scope)
        except HTTPException:
            return replace(view, attribution=None, plans=())
        return view

    @app.post(
        "/api/v1/session",
        dependencies=[Depends(HTTPBearer(auto_error=False))],
        responses={403: {"description": "Trusted actor required"}},
    )
    def session(request: Request) -> Actor:
        return trusted_actor(request)

    @app.post("/api/v1/session/demo")
    def create_demo_session(body: DemoSessionRequest, request: Request, response: Response) -> Actor:
        actor, token = demo.create(request, body.role)
        response.set_cookie(COOKIE, token, max_age=900, httponly=True, secure=True,
                            samesite="lax", path="/api/v1")
        return actor

    @app.delete("/api/v1/session/demo", status_code=204)
    def revoke_demo_session(request: Request, response: Response) -> None:
        demo.revoke(request)
        response.delete_cookie(COOKIE, path="/api/v1", secure=True, httponly=True,
                               samesite="lax")

    def _handle_review_correction(
        incident_id: str,
        body: ReviewCorrectionRequest,
        actor: Actor,
        if_match: int | None,
        idempotency_key: str | None,
    ) -> JSONResponse:
        if if_match is None or if_match < 1:
            raise HTTPException(422, "If-Match header >= 1 is required")
        if not idempotency_key or len(idempotency_key) > 256:
            raise HTTPException(422, "Idempotency-Key header (1..256 chars) is required")
        try:
            correction = app.state.command_service.correct_review(
                incident_id, actor, if_match, idempotency_key, **body.model_dump(),
            )
        except PermissionError as exc:
            raise HTTPException(403, {"error": ErrorCode.FORBIDDEN.value,
                                      "message": "Correction refused", "detail": str(exc)}) from exc
        except LookupError as exc:
            raise HTTPException(404, "Incident not found") from exc
        except (InvalidCorrection, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return JSONResponse(status_code=201, content=jsonable_encoder(correction))

    @app.post("/api/v1/incidents/{incident_id}/learning/corrections", status_code=201,
              dependencies=[Depends(HTTPBearer(auto_error=False))])
    def correct_review_alias(
        incident_id: str, body: ReviewCorrectionRequest, request: Request,
        if_match: int = Header(alias="If-Match", ge=1),
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=256),
    ):
        actor = trusted_actor(request)
        return _handle_review_correction(incident_id, body, actor, if_match, idempotency_key)

    @app.get("/api/v1/incidents/{incident_id}/learning")
    def learning_decision(incident_id: str, store: Store):
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        return {"incident_id": incident_id, "run_id": events[0].run_id,
                "incident_version": events[-1].stream_version,
                "learning_review": latest_review(events)}

    @app.get("/api/v1/incidents/{incident_id}/review")
    def review(incident_id: str, include_markdown: bool = False):
        try:
            pir_doc = learning.review(incident_id)
        except LookupError as exc:
            raise HTTPException(404, "Incident not found") from exc
        if include_markdown:
            return {**jsonable_encoder(pir_doc), "markdown": format_pir_markdown(pir_doc)}
        return pir_doc

    @app.get("/api/v1/evaluation")
    def calibration(dataset_version: str | None = None):
        version = evaluation.dataset_version if evaluation else None
        if dataset_version is not None and dataset_version != version:
            raise HTTPException(404, "Evaluation dataset version unavailable")
        labels = ({digest: label.model_dump() for digest, label in evaluation.labels.items()}
                  if evaluation else {})
        metrics = learning.evaluation(labels)
        return {"dataset_version": version,
                "labelled_runs": metrics["total_runs"] - metrics["unlabelled_runs"], "metrics": metrics}

    def command_response(outcome: Outcome):
        if outcome.status is not ReceiptStatus.REFUSED:
            return jsonable_encoder(outcome)
        status = (403 if outcome.error == "FORBIDDEN" else
                  404 if outcome.error == "UNKNOWN_ENTITY" else
                  400 if outcome.error == "INVALID_FIELD" else 409)
        raise HTTPException(status, {
            "error": outcome.error or ErrorCode.FORBIDDEN.value,
            "message": "Command refused",
            "detail": outcome.detail or "Safety or version precondition failed",
        })

    @app.post("/api/v1/incidents/{incident_id}/approvals")
    def decide(incident_id: str, body: DecisionRequest, request: Request,
               if_match: int | None = Header(default=None, alias="If-Match"),
               idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        command = CommandRequest("decision", incident_id, None, payload=body.model_dump())
        return command_response(app.state.command_service.handle(
            command, actor, if_match, idempotency_key or ""))

    @app.post("/api/v1/incidents/{incident_id}/corrections",
              dependencies=[Depends(HTTPBearer(auto_error=False))])
    def record_correction(incident_id: str, body: dict[str, Any], request: Request,
                          if_match: int | None = Header(default=None, alias="If-Match"),
                          idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        if "proposal_ref" in body or "after" in body:
            try:
                parsed = ProposalCorrectionRequest.model_validate(body)
            except ValidationError as exc:
                raise RequestValidationError(exc.errors()) from exc
            command = CommandRequest("record_correction", incident_id, None,
                                     payload=parsed.model_dump())
            return command_response(app.state.command_service.handle(
                command, actor, if_match, idempotency_key or ""))
        try:
            parsed_review = ReviewCorrectionRequest.model_validate(body)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        return _handle_review_correction(incident_id, parsed_review, actor, if_match, idempotency_key)

    @app.get("/api/v1/incidents/{incident_id}/corrections")
    def corrections(incident_id: str, request: Request, store: Store):
        actor = trusted_actor(request)
        view = store.load_projection(incident_id)
        if view is None:
            raise HTTPException(404, "Incident not found")
        require_scope(actor, view.scope)
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        items = []
        for event in events:
            if event.event_type is not EventType.ATTRIBUTION_CORRECTED:
                continue
            try:
                correction = correction_from_event(event)
            except (TypeError, ValueError):
                continue
            items.append({"event_id": event.event_id, "run_id": event.run_id,
                          "recorded_at": event.recorded_at, "actor": jsonable_encoder(event.actor),
                          "proposal_ref": event.payload["proposal_ref"],
                          "correction": jsonable_encoder(correction),
                          "evidence_refs": event.evidence_refs})
        return {"items": jsonable_encoder(items), "next_cursor": None}

    @app.post("/api/v1/incidents/{incident_id}/control")
    def control(incident_id: str, body: ControlRequest, request: Request,
                if_match: int | None = Header(default=None, alias="If-Match"),
                idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        command = CommandRequest("control", incident_id, None,
                                 payload={"level": body.level.value})
        return command_response(app.state.command_service.handle(
            command, actor, if_match, idempotency_key or ""))

    @app.patch("/api/v1/incidents/{incident_id}")
    def transition(incident_id: str, body: TransitionRequest, request: Request,
                   if_match: int | None = Header(default=None, alias="If-Match"),
                   idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        command = CommandRequest("transition", incident_id, None,
                                 payload={"lifecycle": body.lifecycle.value,
                                          "rationale": body.rationale})
        return command_response(app.state.command_service.handle(
            command, actor, if_match, idempotency_key or ""))

    @app.post("/api/v1/incidents/{incident_id}/verification")
    def request_verification(
        incident_id: str,
        body: VerificationRequest,
        request: Request,
        store: Store,
        if_match: int | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        actor = trusted_actor(request)
        events = store.read(incident_id)
        if not events:
            raise HTTPException(404, "Incident not found")
        expected = if_match if if_match is not None else events[-1].stream_version
        key = idempotency_key or f"verify-{uuid4()}"
        receipt = EffectReceipt(
            command_id=f"ver-cmd-{incident_id}-{canonical_payload_digest(key)[:12]}",
            status=ReceiptStatus.APPLIED,
            effect_key=body.action_ref,
            target=body.target,
            provider_ref=body.provider_ref,
        )
        sync_obs = (
            SyncObservation(
                target=body.sync_observation.target,
                desired_sha=body.sync_observation.desired_sha,
                applied_sha=body.sync_observation.applied_sha,
                synced=body.sync_observation.synced,
                observed_at=body.sync_observation.observed_at or datetime.now(UTC).isoformat(),
                detail=body.sync_observation.detail,
            )
            if body.sync_observation is not None else None
        )
        samples = []
        provenance = None
        run = run_from_event(events[0])
        action_events = tuple(
            event for event in events
            if event.event_type is EventType.ACTION_EXECUTED
            and event.payload.get("effect_key") == body.action_ref
        )
        action_event = action_events[-1] if action_events else None
        incident_scope = store.load_projection(incident_id).scope
        try:
            evidence = (
                post_fix_source(incident_id, run, body.action_ref)
                if post_fix_source is not None and action_event is not None else
                live_post_fix_source(incident_id, run, action_event, incident_scope)
                if live_post_fix_source is not None and action_event is not None else None
            )
        except Exception:  # noqa: BLE001 - a failed telemetry adapter cannot authorize closure
            evidence = None
        if not isinstance(evidence, PostFixEvidence):
            evidence = None
        if evidence is not None and evidence.source == "telemetry":
            action_payload = action_event.payload if action_event is not None else {}
            if (action_event is None or evidence.incident_id != incident_id
                    or evidence.scope != incident_scope
                    or evidence.action_event_id != action_event.event_id
                    or evidence.action_receipt_digest != receipt_binding_digest(action_event)
                    or not evidence.metric_digest
                    or action_payload.get("simulated") is not False
                    or action_payload.get("external_execution") is not True
                    or not action_payload.get("target")
                    or not action_payload.get("provider_ref")
                    or not action_payload.get("applied_at")):
                evidence = None
            else:
                receipt = EffectReceipt(
                    command_id=f"ver-cmd-{incident_id}-{canonical_payload_digest(key)[:12]}",
                    status=ReceiptStatus.APPLIED,
                    effect_key=body.action_ref,
                    target=str(action_payload["target"]),
                    provider_ref=str(action_payload["provider_ref"]),
                    applied_at=str(action_payload["applied_at"]),
                )
                try:
                    trusted_sync = (trusted_sync_source(incident_id, run, action_event)
                                    if trusted_sync_source is not None else None)
                    sync_at = (datetime.fromisoformat(trusted_sync.observed_at)
                               if trusted_sync is not None else None)
                    if (not isinstance(trusted_sync, SyncObservation)
                            or trusted_sync.target != receipt.target
                            or not action_payload.get("desired_sha")
                            or trusted_sync.desired_sha != action_payload["desired_sha"]
                            or trusted_sync.applied_sha != trusted_sync.desired_sha
                            or sync_at < datetime.fromisoformat(str(action_payload["applied_at"]))
                            or sync_at is None or sync_at.tzinfo is None
                            or not 0 <= (datetime.now(UTC) - sync_at).total_seconds() <= 300):
                        trusted_sync = None
                    sync_obs = trusted_sync
                except (TypeError, ValueError, OSError):
                    sync_obs = None
        if signals_sli is not None and evidence is not None:
            now = datetime.now(UTC)
            try:
                observed_at = datetime.fromisoformat(evidence.observed_at)
                replay_end = datetime.fromisoformat(run.original_window.end)
                action_at = datetime.fromisoformat(
                    str(action_event.payload["applied_at"])
                    if evidence.source == "telemetry" else action_events[-1].occurred_at
                )
                if any(value.tzinfo is None for value in (observed_at, replay_end, action_at)):
                    raise ValueError("Provenance timestamps require a timezone")
                if (evidence.run_id != run.id or evidence.action_ref != body.action_ref
                        or evidence.source not in ("telemetry", "fixture-replay")
                        or not evidence.source_ref or not evidence.samples
                        or not 0 <= (now - observed_at).total_seconds() <= 300):
                    raise ValueError("Post-fix evidence is missing, stale, or mismatched")
                if evidence.source == "fixture-replay":
                    if (run.adapter_profile != "fixture-corrected"
                            or evidence.fixture_hash != run.source_hash
                            or evidence.source_ref != f"fixture:{run.dataset_ref}:post-fix"):
                        raise ValueError("Fixture replay provenance does not match intake")
                elif evidence.fixture_hash is not None:
                    raise ValueError("Telemetry must not carry fixture provenance")
                if len(evidence.samples) < 3:
                    raise ValueError("Three contiguous post-fix samples are required")
                source_rows = [
                    {"window": asdict(item.window), "rows": item.rows}
                    for item in evidence.samples
                ]
                if canonical_payload_digest({"samples": source_rows}) != evidence.source_digest:
                    raise ValueError("Post-fix evidence digest does not match source rows")
                previous_end = None
                for item in evidence.samples:
                    start = datetime.fromisoformat(item.window.start)
                    end = datetime.fromisoformat(item.window.end)
                    window_floor = replay_end if evidence.source == "fixture-replay" else action_at
                    if (start.tzinfo is None or end.tzinfo is None
                            or end - start != timedelta(minutes=1)
                            or start < window_floor
                            or (evidence.source == "fixture-replay"
                                and end > replay_end + timedelta(minutes=15))
                            or (evidence.source == "telemetry"
                                and end < now - timedelta(minutes=15))
                            or (evidence.source == "telemetry" and end > observed_at)):
                        raise ValueError("Post-fix sample is outside its trusted window")
                    if previous_end is not None and start != previous_end:
                        raise ValueError("Post-fix samples are not contiguous")
                    previous_end = end
            except (TypeError, ValueError, OverflowError):
                evidence = None
        if signals_sli is not None and evidence is not None:
            context = RunContext(
                run.id, Scope(environment="post-effect", service=events[0].payload.get("service")),
                datetime.now(UTC).isoformat(), run.config_version, run.adapter_profile, run.id,
            )
            for index, item in enumerate(evidence.samples, start=1):
                window = item.window
                try:
                    observations, gaps = signals_sli[0](
                        item.rows, window, context,
                    )
                    if any(not 0 <= observation.offset_s < 60 for observation in observations):
                        raise ValueError("Observation falls outside post-effect window")
                except (KeyError, TypeError, ValueError) as exc:
                    raise HTTPException(422, f"Invalid post-effect observations: {exc}") from exc
                if gaps:
                    continue
                sample = signals_sli[1](observations, window, slo_policy, context)
                samples.append(replace(sample, id=f"{sample.id}-post-{index}"))
            if len(samples) == len(evidence.samples):
                provenance = {
                    "source": evidence.source,
                    "source_ref": evidence.source_ref,
                    "source_digest": evidence.source_digest,
                    "observed_at": evidence.observed_at,
                    "fixture_hash": evidence.fixture_hash,
                    "sample_refs": [sample.id for sample in samples],
                }
                if evidence.source == "telemetry":
                    provenance.update({
                        "incident_id": incident_id,
                        "action_event_id": evidence.action_event_id,
                        "action_receipt_digest": evidence.action_receipt_digest,
                        "scope": asdict(incident_scope),
                        "metric_digest": evidence.metric_digest,
                    })
        base_policy = app.state.verification_service.default_hold_policy
        override_policy = HoldPolicy(
            min_intervals=(body.min_intervals if body.min_intervals is not None
                           else base_policy.min_intervals),
            min_hold_seconds=(body.min_hold_seconds if body.min_hold_seconds is not None
                              else base_policy.min_hold_seconds),
            min_coverage=(body.min_coverage if body.min_coverage is not None
                          else base_policy.min_coverage),
            require_sync=(body.require_sync if body.require_sync is not None
                          else base_policy.require_sync),
            policy_version=base_policy.policy_version,
        )
        if evidence is not None and evidence.source == "telemetry":
            override_policy = replace(
                override_policy,
                min_intervals=max(3, override_policy.min_intervals),
                min_hold_seconds=max(180, override_policy.min_hold_seconds),
                min_coverage=max(0.95, override_policy.min_coverage),
                require_sync=True,
            )
        verification, outcome = app.state.verification_service.verify_and_record(
            incident_id,
            events[0].run_id,
            actor,
            receipt,
            sync_obs,
            tuple(samples),
            expected_version=expected,
            idempotency_key=key,
            hold_policy=override_policy,
            provenance=provenance,
        )
        if outcome.status is ReceiptStatus.REFUSED:
            command_response(outcome)
        app.state.alert_service.evaluate_verification_alerts(
            incident_id, events[0].run_id, verification, sync_obs,
        )
        return jsonable_encoder(verification)

    @app.post("/api/v1/incidents/{incident_id}/closure")
    def close_incident(
        incident_id: str,
        body: ClosureRequest,
        request: Request,
        if_match: int | None = Header(default=None, alias="If-Match"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        actor = trusted_actor(request)
        command = CommandRequest(
            "close_incident",
            incident_id,
            None,
            payload=body.model_dump(),
        )
        outcome = app.state.command_service.handle(command, actor, if_match, idempotency_key or "")
        if outcome.status is ReceiptStatus.REFUSED:
            command_response(outcome)
        app.state.alert_service.clear_incident_alerts_on_closure(incident_id, body.verified_ref)
        closure = IncidentClosure(
            verified_ref=body.verified_ref,
            actor=actor,
            at=outcome.detail or datetime.now(UTC).isoformat(),
            rationale=body.rationale,
            incident_budget=None,
            config_version=body.config_version,
        )
        return jsonable_encoder(closure)

    @app.get("/api/v1/controls/kill-switch")
    def get_kill_switch():
        return {**app.state.auth_ledger.get_kill_state(),
                "store_mode": app.state.store_mode}

    @app.get("/api/v1/alerts")
    def list_alerts(
        status: Literal["active", "cleared", "all"] = "all",
        incident_id: str | None = None,
        limit: int = 100,
    ):
        bounded_limit = max(1, min(limit, 500))
        items = app.state.alert_store.list_alerts(
            status=status, incident_id=incident_id, limit=bounded_limit,
        )
        deliveries = app.state.alert_store.list_deliveries(
            incident_id=incident_id, limit=bounded_limit,
        )
        return {
            "items": jsonable_encoder(items),
            "deliveries": jsonable_encoder(deliveries),
            "summary": app.state.alert_store.get_alert_summary(),
            "store_mode": app.state.store_mode,
        }

    @app.post("/api/v1/platform/alerts/evaluate")
    def evaluate_platform_alerts(request: Request):
        _ = trusted_actor(request)
        worker_health = app.state.auth_ledger.get_worker_health(
            app.state.alert_service.policy.worker_stale_seconds,
        )
        report = app.state.alert_service.evaluate_platform_health(worker_health)
        return {**jsonable_encoder(report), "store_mode": app.state.store_mode}

    @app.get("/api/v1/platform")
    def platform_health():
        kill_state = app.state.auth_ledger.get_kill_state()
        worker_health = app.state.auth_ledger.get_worker_health(
            app.state.alert_service.policy.worker_stale_seconds,
        )
        telemetry_health = app.state.telemetry.status()
        alert_report = app.state.alert_service.evaluate_platform_health(worker_health)
        alerts: list[dict[str, object]] = list(alert_report["active_alerts"])
        active_codes = {str(a.get("code")) for a in alerts}
        if (
            backend == "postgres"
            and worker_health["outbox_pending"] > 0
            and worker_health["workers_active"] == 0
            and "WORKER_UNAVAILABLE" not in active_codes
        ):
            alerts.append({
                "code": "WORKER_UNAVAILABLE",
                "severity": "warning",
                "detail": "Pending outbox work with no active worker heartbeat",
            })
        if backend == "postgres" and worker_health["outbox_ambiguous"] > 0:
            alerts.append({
                "code": "AMBIGUOUS_OUTBOX_EFFECTS",
                "severity": "critical",
                "detail": "One or more outbox executions require operator reconciliation",
            })
        if (telemetry_health["trace_delivery"] in ("failed", "dependencies_missing")
                or telemetry_health["collector_reachable"] is False):
            alerts.append({
                "code": "TELEMETRY_UNAVAILABLE", "severity": "warning",
                "detail": "OpenTelemetry export is not currently verified",
            })
        status = ("ready" if backend == "postgres" and not alerts else "degraded")
        return {
            "status": status,
            "durable_store": backend == "postgres",
            "telemetry_mode": telemetry_health["mode"],
            "telemetry": telemetry_health,
            "kill_switch_enabled": kill_state["kill_enabled"],
            "kill_version": kill_state["version"],
            "store_mode": app.state.store_mode,
            "alerts": alerts,
            "alert_summary": alert_report["alert_summary"],
            "deadman": alert_report["deadman"],
            "platform_slo": alert_report["platform_slo"],
            **worker_health,
        }

    @app.put("/api/v1/controls/kill-switch")
    def kill(body: KillRequest, request: Request,
             if_match: int | None = Header(default=None, alias="If-Match"),
             idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        command = CommandRequest("kill", None, None, payload=body.model_dump())
        return command_response(app.state.command_service.handle(
            command, actor, if_match, idempotency_key or ""))

    @app.post("/api/v1/incidents/{incident_id}/actions")
    def reserve_action(incident_id: str, body: ActionRequest, request: Request,
                       if_match: int | None = Header(default=None, alias="If-Match"),
                       idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        actor = trusted_actor(request)
        command = CommandRequest("reserve_action", incident_id, None,
                                 payload=body.model_dump())
        outcome = app.state.command_service.handle(
            command, actor, if_match, idempotency_key or "",
        )
        if outcome.guard_trace is not None:
            app.state.alert_service.evaluate_self_heal_guard(
                incident_id, None, body.target, outcome.guard_trace,
                evidence_refs=tuple(body.evidence_refs),
            )
        return command_response(outcome)

    return app


app = create_app()
