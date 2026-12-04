"""Run-scoped synthetic incident generation and pipeline intake service (G1/G3)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from typing import Any
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.adapters.telemetry.normalize import normalize_requests
from backend.adapters.telemetry.runtime import current_correlation_id, current_trace_id
from backend.adapters.telemetry.synthetic_generator import (
    EDGE_SERVICE,
    GeneratedTelemetry,
    SyntheticGenerationParams,
    generate_synthetic_telemetry,
    validate_generation_params,
)
from backend.application.agent_bridge import build_fixture_queries
from backend.application.alerts import PlatformAlertService
from backend.application.intake import ReplayIntake, latest_sli_summary
from backend.application.learning import LearningService, latest_review
from backend.application.pipeline import (
    PipelineComponents,
    PipelineOrchestrator,
    pipeline_progress,
)
from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    ClockMode,
    CommandReservation,
    EventEnvelope,
    EventType,
    ImpactAssessment,
    Queries,
    Run,
    RunContext,
    RunReading,
    RunStatus,
    Scope,
    StaleVersionError,
    SystemClock,
    TimeWindow,
    canonical_payload_digest,
)
from backend.domain.signals.evaluation import evaluate_sli
from backend.domain.signals.impact import measure_impact
from backend.intelligence.evidence.correlator import correlate


@dataclass(frozen=True)
class StoredSyntheticRun:
    """Immutable run-scoped synthetic telemetry record."""

    run_id: str
    telemetry: dict[str, Any]
    source_hash: str
    parameters: dict[str, Any]


class SyntheticRunRegistry:
    """Thread-safe bounded LRU registry for generated synthetic telemetry."""

    def __init__(
        self,
        *,
        max_runs: int = 64,
        cache_dir: Path | str | None = None,
    ) -> None:
        if max_runs < 1:
            raise ValueError("max_runs must be >= 1")
        self._max_runs = max_runs
        self._lock = threading.Lock()
        self._runs: OrderedDict[str, StoredSyntheticRun] = OrderedDict()
        env_dir = os.getenv("CHA_BAGAN_SYNTHETIC_DIR")
        resolved = cache_dir if cache_dir is not None else env_dir
        self._cache_dir = Path(resolved) if resolved else None
        if self._cache_dir is not None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)

    def put(
        self,
        run_id: str,
        telemetry: dict[str, Any],
        source_hash: str,
        parameters: dict[str, Any],
    ) -> StoredSyntheticRun:
        record = StoredSyntheticRun(
            run_id=run_id,
            telemetry=telemetry,
            source_hash=source_hash,
            parameters=dict(parameters),
        )
        with self._lock:
            self._runs[run_id] = record
            self._runs.move_to_end(run_id)
            while len(self._runs) > self._max_runs:
                self._runs.popitem(last=False)
        if self._cache_dir is not None:
            target = self._cache_dir / f"{run_id}.json"
            payload = {
                "run_id": run_id,
                "source_hash": source_hash,
                "parameters": dict(parameters),
                "telemetry": telemetry,
            }
            target.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        return record

    def get(self, run_id: str) -> StoredSyntheticRun | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is not None:
                self._runs.move_to_end(run_id)
                return record
        if self._cache_dir is not None:
            target = self._cache_dir / f"{run_id}.json"
            if target.is_file():
                raw = json.loads(target.read_text(encoding="utf-8"))
                record = StoredSyntheticRun(
                    run_id=str(raw["run_id"]),
                    telemetry=dict(raw["telemetry"]),
                    source_hash=str(raw["source_hash"]),
                    parameters=dict(raw.get("parameters") or {}),
                )
                with self._lock:
                    self._runs[run_id] = record
                    self._runs.move_to_end(run_id)
                    while len(self._runs) > self._max_runs:
                        self._runs.popitem(last=False)
                return record
        return None


def _extract_impact_summary(events: tuple[EventEnvelope, ...]) -> dict[str, Any] | None:
    for event in reversed(events):
        if event.event_type is EventType.SEVERITY_CHANGED and "impact" in event.payload:
            impact_dict = dict(event.payload["impact"])
            return {
                "severity": event.payload.get("severity"),
                "severity_reason": event.payload.get("severity_reason"),
                **impact_dict,
                "affected_routes": list(event.payload.get("affected_routes") or ()),
            }
    return None


class SyntheticIncidentService:
    """Generates parameterized synthetic telemetry and runs it through the real pipeline."""

    def __init__(
        self,
        store: AuditStore,
        registry: SyntheticRunRegistry,
        *,
        slo_policy: dict[str, Any] | None = None,
        slo_version: str = "contract-v0.1",
        alert_service: PlatformAlertService | None = None,
        learning: LearningService | None = None,
        store_mode: str = "non-durable-memory",
    ) -> None:
        self.store = store
        self.registry = registry
        self.slo_policy = dict(slo_policy or {})
        self.slo_version = slo_version
        self.alert_service = alert_service
        self.learning = learning
        self.store_mode = store_mode
        self.clock = SystemClock()

    def _record_impact_once(
        self,
        incident_id: str,
        run: Run,
        impact: ImpactAssessment,
        sli_id: str,
        evidence_refs: tuple[str, ...],
    ) -> None:
        scope_key = f"synthetic-impact:{incident_id}"
        idem_key = f"{run.id}:impact"
        if self.store.lookup_command(scope_key, idem_key) is not None:
            return
        digest = canonical_payload_digest({
            "run_id": run.id,
            "severity": impact.severity.value,
            "sli_id": sli_id,
        })
        for _ in range(3):
            events = self.store.read(incident_id)
            if not events:
                return
            version = events[-1].stream_version
            now = self.clock.now_utc()
            payload = {
                "stage": "impact",
                "stage_status": "complete",
                "source": "integrated",
                "simulated": False,
                "severity": impact.severity.value,
                "severity_reason": impact.severity_reason,
                "impact": asdict(impact.impact),
                "affected_routes": list(impact.affected_routes),
                "sli_ref": sli_id,
                "trace_id": current_trace_id(),
            }
            event = EventEnvelope(
                event_id=f"evt-{uuid4()}",
                stream_id=incident_id,
                stream_version=version + 1,
                event_type=EventType.SEVERITY_CHANGED,
                schema_version=1,
                occurred_at=run.original_window.end,
                recorded_at=now,
                actor=Actor(subject="signal-impact", role=ActorRole.SYSTEM),
                entity_id=incident_id,
                correlation_id=current_correlation_id() or run.id,
                run_id=run.id,
                payload=payload,
                evidence_refs=evidence_refs,
            )
            reservation = CommandReservation(
                scope_key=scope_key,
                idempotency_key=idem_key,
                payload_digest=digest,
                command_id=f"cmd-{uuid4()}",
                status="applied",
                outcome_payload={"event_id": event.event_id},
            )
            try:
                self.store.commit(incident_id, version, (event,), (reservation,))
                return
            except StaleVersionError:
                continue

    def generate_incident(
        self,
        raw_params: Mapping[str, Any],
        *,
        actor: Actor,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        params: SyntheticGenerationParams = validate_generation_params(
            target_service=raw_params.get("target_service"),
            mechanism=raw_params.get("mechanism"),
            request_volume=raw_params.get("request_volume"),
            failure_rate=raw_params.get("failure_rate"),
            duration_s=raw_params.get("duration_s"),
            seed=raw_params.get("seed"),
            window_end=raw_params.get("window_end"),
        )
        generated: GeneratedTelemetry = generate_synthetic_telemetry(params)
        run_id = f"run-syn-{uuid4()}"
        dataset_ref = f"synthetic/{run_id}"

        run = Run(
            id=run_id,
            dataset_ref=dataset_ref,
            reading=RunReading.SUPPLEMENT,
            source_hash=generated.source_hash,
            clock_mode=ClockMode.REPLAY,
            original_window=generated.window,
            mapped_window=generated.window,
            adapter_profile="synthetic-generated",
            config_version=self.slo_version,
            status=RunStatus.DEGRADED,
            seed=generated.seed,
        )

        # Scope default key by unique run_id when caller omits Idempotency-Key so each click creates a new run.
        param_dict = {
            "target_service": params.target_service,
            "edge_service": EDGE_SERVICE,
            "mechanism": params.mechanism,
            "request_volume": params.request_volume,
            "failure_rate": params.failure_rate,
            "duration_s": params.duration_s,
            "seed": generated.seed,
        }
        effective_key = (
            idempotency_key.strip()
            if isinstance(idempotency_key, str) and idempotency_key.strip()
            else f"syn:{run_id}"
        )
        # Ensure ReplayIntake idempotency check covers exact synthetic parameters (dataset_ref uses unique run_id,
        # so tie ReplayIntake's key to a parameter-bound digest when caller supplies an explicit Idempotency-Key).
        # Persist validated generation parameters (including exact window_end & seed)
        # inside AuditStore so any API replica or restarted process can deterministically
        # reconstruct identical telemetry and verify source_hash without relying on LRU cache.
        durable_params = {
            "target_service": params.target_service,
            "mechanism": params.mechanism,
            "request_volume": params.request_volume,
            "failure_rate": params.failure_rate,
            "duration_s": params.duration_s,
            "seed": generated.seed,
            "window_end": generated.window.end,
        }
        persisted, incident_id, replayed = ReplayIntake(self.store).start(
            run,
            key=effective_key,
            metric_ids=tuple(item["id"] for item in generated.telemetry.get("metric_series", ())),
            service=EDGE_SERVICE,
            provenance="synthetic_generated",
            idempotency_payload={
                "kind": "synthetic_generated",
                "parameters": param_dict,
                "source_hash": generated.source_hash,
                "config_version": self.slo_version,
                "actor": actor.subject,
            },
            synthetic_params=durable_params,
        )

        # Register telemetry under the persisted run_id (handles idempotent replay cleanly).
        self.registry.put(
            persisted.id,
            generated.telemetry,
            generated.source_hash,
            param_dict,
        )

        base_queries = build_fixture_queries(generated.telemetry, persisted.dataset_ref)
        change_adapter = FixtureChangeEventAdapter.from_fixture_dict(generated.telemetry)
        queries = Queries(
            metrics=base_queries.metrics,
            logs=base_queries.logs,
            traces=base_queries.traces,
            changes=change_adapter,
        )
        components = PipelineComponents(
            queries=queries,
            mode="integrated",
            normalize_requests=normalize_requests,
            evaluate_sli=evaluate_sli,
            correlate=correlate,
        )

        block = generated.telemetry["request_observations"]
        rows = tuple(dict(zip(block["columns"], row, strict=True)) for row in block["rows"])
        orchestrator = PipelineOrchestrator(
            self.store,
            components,
            slo_policy=self.slo_policy,
            learning=self.learning,
        )
        progress = orchestrator.run(persisted, incident_id, source_rows=rows)

        if orchestrator.last_sli is not None and not replayed:
            run_context = RunContext(
                run_id=persisted.id,
                scope=Scope(environment="synthetic-generated", service=EDGE_SERVICE),
                as_of=persisted.original_window.end,
                config_version=persisted.config_version,
                adapter_profile=persisted.adapter_profile,
                correlation_id=incident_id,
            )
            observations, _ = normalize_requests(rows, persisted.original_window, run_context)
            impact = measure_impact((), observations, orchestrator.last_sli, run_context)
            events_now = self.store.read(incident_id)
            ev_refs = events_now[-1].evidence_refs if events_now else ()
            self._record_impact_once(
                incident_id,
                persisted,
                impact,
                orchestrator.last_sli.id,
                ev_refs,
            )
            if self.alert_service is not None:
                intake_refs = events_now[0].evidence_refs if events_now else ()
                self.alert_service.evaluate_sli_alert(
                    orchestrator.last_sli,
                    incident_id=incident_id,
                    run_id=persisted.id,
                    evidence_refs=intake_refs,
                )

        events_after = self.store.read(incident_id)
        return {
            **jsonable_encoder(persisted),
            "incident_id": incident_id,
            "provenance": "synthetic_generated",
            "telemetry_source": "synthetic_generated",
            "provisional": True,
            "replayed": replayed,
            "parameters": param_dict,
            "sli_summary": latest_sli_summary(events_after),
            "impact_summary": _extract_impact_summary(events_after),
            "pipeline": progress,
            "learning_review": latest_review(events_after),
            "store_mode": self.store_mode,
        }

    def resolve_telemetry(self, run: Run, intake_event: EventEnvelope) -> tuple[dict[str, Any], str]:
        """Resolve synthetic telemetry from LRU cache or deterministically reconstruct from AuditStore."""
        cached = self.registry.get(run.id)
        if cached is not None:
            return cached.telemetry, cached.source_hash
        raw_params = intake_event.payload.get("synthetic_params")
        if not isinstance(raw_params, Mapping):
            raise LookupError(f"Synthetic parameters absent from durable intake event for run {run.id}")
        params = validate_generation_params(
            target_service=raw_params.get("target_service"),
            mechanism=raw_params.get("mechanism"),
            request_volume=raw_params.get("request_volume"),
            failure_rate=raw_params.get("failure_rate"),
            duration_s=raw_params.get("duration_s"),
            seed=raw_params.get("seed"),
            window_end=raw_params.get("window_end"),
        )
        reconstructed = generate_synthetic_telemetry(params)
        if reconstructed.source_hash != run.source_hash:
            raise ValueError("SOURCE_HASH_MISMATCH")
        self.registry.put(
            run.id,
            reconstructed.telemetry,
            reconstructed.source_hash,
            {
                "target_service": params.target_service,
                "edge_service": EDGE_SERVICE,
                "mechanism": params.mechanism,
                "request_volume": params.request_volume,
                "failure_rate": params.failure_rate,
                "duration_s": params.duration_s,
                "seed": reconstructed.seed,
            },
        )
        return reconstructed.telemetry, reconstructed.source_hash
