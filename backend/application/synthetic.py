"""Run-scoped synthetic incident generation feeding the canonical 240e11a pipeline (G1)."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import threading
from typing import Any
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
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
from backend.application.pipeline import (
    PipelineComponents,
    PipelineOrchestrator,
)
from backend.contracts import (
    Actor,
    AuditStore,
    ClockMode,
    EventEnvelope,
    EventType,
    Queries,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
)


@dataclass(frozen=True)
class StoredSyntheticRun:
    """Immutable run-scoped synthetic telemetry cache entry (non-authoritative)."""

    run_id: str
    telemetry: dict[str, Any]
    source_hash: str
    parameters: dict[str, Any]


class SyntheticRunRegistry:
    """Thread-safe bounded LRU performance cache for generated synthetic telemetry."""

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
    """Generates parameterized synthetic telemetry and feeds 240e11a's canonical pipeline."""

    def __init__(
        self,
        store: AuditStore,
        registry: SyntheticRunRegistry,
        *,
        slo_policy: dict[str, Any] | None = None,
        slo_version: str = "contract-v0.1",
        alert_service: PlatformAlertService | None = None,
        store_mode: str = "non-durable-memory",
    ) -> None:
        self.store = store
        self.registry = registry
        self.slo_policy = dict(slo_policy or {})
        self.slo_version = slo_version
        self.alert_service = alert_service
        self.store_mode = store_mode

    def generate_incident(
        self,
        raw_params: Mapping[str, Any],
        *,
        actor: Actor,
        components: PipelineComponents,
        idempotency_key: str | None = None,
        bind_run_queries: bool = True,
        safety_snapshot_factory: Any = None,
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

        self.registry.put(
            persisted.id,
            generated.telemetry,
            generated.source_hash,
            param_dict,
        )

        run_components = components
        if bind_run_queries:
            base_queries = build_fixture_queries(generated.telemetry, persisted.dataset_ref)
            change_adapter = FixtureChangeEventAdapter.from_fixture_dict(generated.telemetry)
            run_components = replace(
                components,
                queries=Queries(
                    metrics=base_queries.metrics,
                    logs=base_queries.logs,
                    traces=base_queries.traces,
                    changes=change_adapter,
                ),
            )

        rows = None
        if run_components.normalize_requests is not None:
            block = generated.telemetry["request_observations"]
            rows = tuple(dict(zip(block["columns"], row, strict=True)) for row in block["rows"])

        safety_snapshot: SafetySnapshot | None = None
        if safety_snapshot_factory is not None:
            safety_snapshot = safety_snapshot_factory(
                incident_id, persisted, generated.telemetry, self.store.read(incident_id),
            )

        orchestrator = PipelineOrchestrator(
            self.store,
            run_components,
            slo_policy=self.slo_policy,
        )
        progress = orchestrator.run(
            persisted,
            incident_id,
            source_rows=rows,
            safety_snapshot=safety_snapshot,
        )

        if orchestrator.last_sli is not None and self.alert_service is not None:
            intake_events = self.store.read(incident_id)
            ev_refs = intake_events[0].evidence_refs if intake_events else ()
            self.alert_service.evaluate_sli_alert(
                orchestrator.last_sli,
                incident_id=incident_id,
                run_id=persisted.id,
                evidence_refs=ev_refs,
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
