"""Minimal backend bridge for bounded agent (A1-A4) read-only investigation and proposals.

Provides fixture-backed read-only `Queries` preserving source provenance and explicit gaps,
plus `AgentInvestigationService` that invokes an injected `AgentLoop` runner without
duplicating the agent or allowing proposals to bypass `PlatformIncidentCommand`.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any
from uuid import uuid4

from backend.adapters.persistence.authorization import MemoryAuthorization, PostgresAuthorization
from backend.adapters.telemetry.runtime import observed
from backend.application.commands import PlatformIncidentCommand
from backend.contracts import (
    Actor,
    ActorRole,
    AgentBudget,
    AutonomyLevel,
    ChangeEffectKind,
    ChangePageWithSourceReceipts,
    ChangeRecord,
    ChangeSource,
    Clock,
    CommandRequest,
    DataQuality,
    EventEnvelope,
    ExemplarSet,
    FilterSpec,
    Gap,
    LogRecord,
    MetricPoint,
    MetricSeries,
    ObservationDigest,
    Page,
    Queries,
    QuerySpec,
    Result,
    Revision,
    RunContext,
    SeriesSet,
    SimulationClock,
    SourceReceipt,
    SpanRecord,
    SystemClock,
    TimeWindow,
    TraceGraph,
    TraceRef,
    TraceSpec,
    TrajectoryStep,
)


class FixtureMetricsQuery:
    """Read-only MetricsQuery backed by a replayed corrected fixture."""

    def __init__(self, fixture: dict[str, Any], dataset_ref: str) -> None:
        self._fixture = fixture
        self._dataset_ref = dataset_ref

    def range(self, spec: QuerySpec, context: RunContext) -> Result[SeriesSet]:
        matched: list[MetricSeries] = []
        for item in self._fixture.get("metric_series", ()):
            name = str(item.get("name", ""))
            labels = {str(k): str(v) for k, v in (item.get("labels") or {}).items()}
            if spec.metric_name and spec.metric_name != "*" and spec.metric_name not in name:
                continue
            if spec.scope.service and labels.get("service") and labels["service"] != spec.scope.service:
                continue
            val = item.get("value")
            pts = (MetricPoint(timestamp=str(item.get("window_end", context.as_of)),
                               value=float(val) if val is not None else None),)
            matched.append(MetricSeries(
                name=name,
                series_type="counter",
                labels={**labels, "run_id": context.run_id,
                        "source_ref": f"fixture:{self._dataset_ref}#metric_series/{item['id']}"},
                points=pts,
                source_grain_s=300,
                coverage=1.0,
            ))
        if not matched:
            return Result(gap=Gap(
                code="METRIC_NOT_FOUND",
                source=f"fixture:{self._dataset_ref}",
                retryable=False,
                detail=f"No fixture metric matched {spec.metric_name!r}",
            ))
        return Result(value=SeriesSet(
            series=tuple(matched),
            window=spec.window,
            quality=DataQuality.MEASURED,
        ))

    def exemplars(self, spec: QuerySpec, context: RunContext) -> Result[ExemplarSet]:
        return Result(gap=Gap(
            code="EXEMPLARS_UNAVAILABLE",
            source=f"fixture:{self._dataset_ref}",
            retryable=False,
            detail="Compact fixture does not include metric exemplars",
        ))


class FixtureLogQuery:
    """Read-only LogQuery preserving raw fixture log lines and response flags."""

    def __init__(self, fixture: dict[str, Any], dataset_ref: str) -> None:
        self._fixture = fixture
        self._dataset_ref = dataset_ref

    def search(
        self, spec: FilterSpec, window: TimeWindow, cursor: str | None, context: RunContext,
    ) -> Result[Page[LogRecord]]:
        records: list[LogRecord] = []
        needle = (spec.query or "").strip().lower()
        for item in self._fixture.get("log_lines", ()):
            body = str(item.get("message", ""))
            svc = item.get("service")
            if spec.scope.service and svc and svc != spec.scope.service:
                continue
            if spec.severity and str(item.get("level", "")).lower() != spec.severity.lower():
                continue
            if needle == "status>=500":
                try:
                    fields = json.loads(body)
                except (TypeError, ValueError):
                    fields = {}
                if not isinstance(fields, dict):
                    fields = {}
                raw_status = next((source[key] for source in (item, fields)
                                   for key in ("status_code", "status", "code") if key in source), None)
                try:
                    status = int(raw_status)
                except (TypeError, ValueError):
                    continue
                if status < 500:
                    continue
            elif needle and needle != "*" and needle not in body.lower() and needle not in str(item.get("response_flags", "")).lower():
                continue
            raw_flags = item.get("response_flags")
            flags = ((str(raw_flags),) if isinstance(raw_flags, str) and raw_flags
                     else tuple(raw_flags or ()))
            records.append(LogRecord(
                id=f"ev-{context.run_id}-log-{item['id']}",
                run_id=context.run_id,
                source_ref=f"fixture:{self._dataset_ref}#log_lines/{item['id']}",
                observed_at=str(item.get("timestamp", context.as_of)),
                severity=str(item.get("level", "info")),
                body=body,
                reporter=item.get("reporter"),
                trace_id=item.get("trace_id"),
                request_id=item.get("request_id"),
                response_flags=flags,
                attributes={k: v for k, v in item.items()
                            if k not in ("id", "timestamp", "level", "message", "trace_id",
                                         "request_id", "response_flags", "reporter")},
            ))
        limited = tuple(records[: max(1, spec.limit)])
        return Result(value=Page(items=limited, next_cursor=None))


class FixtureTraceQuery:
    """Read-only TraceQuery preserving fixture trace spans without inventing joins."""

    def __init__(self, fixture: dict[str, Any], dataset_ref: str) -> None:
        self._fixture = fixture
        self._dataset_ref = dataset_ref

    def search(
        self, spec: TraceSpec, window: TimeWindow, context: RunContext,
    ) -> Result[tuple[TraceRef, ...]]:
        by_trace: dict[str, list[dict[str, Any]]] = {}
        for span in self._fixture.get("trace_spans", ()):
            by_trace.setdefault(str(span["trace_id"]), []).append(span)
        refs: list[TraceRef] = []
        target_svc = spec.service or spec.scope.service
        for tid, spans in by_trace.items():
            if target_svc and not any(s.get("service") == target_svc for s in spans):
                continue
            has_error = any(str(s.get("status_code", "")).upper() == "ERROR" for s in spans)
            root = next((s for s in spans if not s.get("parent_span_id")), spans[0])
            dur = float(root["duration_ms"]) if "duration_ms" in root else None
            if spec.min_duration_ms is not None and (dur is None or dur < spec.min_duration_ms):
                continue
            refs.append(TraceRef(
                trace_id=tid,
                root_service=root.get("service"),
                duration_ms=dur,
                has_error=has_error,
            ))
        return Result(value=tuple(refs[: max(1, spec.limit)]))

    def get(self, ref: TraceRef, context: RunContext) -> Result[TraceGraph]:
        raw_spans = [s for s in self._fixture.get("trace_spans", ())
                     if str(s.get("trace_id")) == ref.trace_id]
        if not raw_spans:
            return Result(gap=Gap(
                code="TRACE_NOT_FOUND",
                source=f"fixture:{self._dataset_ref}",
                retryable=False,
                detail=f"Trace {ref.trace_id!r} absent from fixture",
            ))
        spans = tuple(
            SpanRecord(
                trace_id=str(s["trace_id"]),
                span_id=str(s["span_id"]),
                kind=str(s.get("span_kind", "INTERNAL")),
                service=str(s.get("service", "unknown")),
                start_time=str(s.get("start_time", context.as_of)),
                duration_ms=float(s.get("duration_ms", 0.0)),
                parent_span_id=s.get("parent_span_id"),
                status_code=s.get("status_code"),
                attributes={**dict(s.get("attributes") or {}), "run_id": context.run_id,
                            "source_ref": f"fixture:{self._dataset_ref}#trace_spans/{s['id']}"},
            )
            for s in raw_spans
        )
        return Result(value=TraceGraph(trace_id=ref.trace_id, spans=spans))


class FixtureChangeEvent:
    """Read-only ChangeEvent port backed by fixture config_revisions."""

    def __init__(self, fixture: dict[str, Any], dataset_ref: str) -> None:
        self._fixture = fixture
        self._dataset_ref = dataset_ref

    def _to_record(self, item: dict[str, Any], run_id: str) -> ChangeRecord:
        raw_src = str(item.get("source", "git")).lower()
        src = ChangeSource(raw_src) if raw_src in {e.value for e in ChangeSource} else ChangeSource.GIT
        return ChangeRecord(
            id=f"ev-{run_id}-change-{item['id']}",
            run_id=run_id,
            source=src,
            effect_kind=ChangeEffectKind.MUTATION,
            operation=str(item.get("operation", "config_update")),
            target=str(item.get("object_name") or item.get("target") or "unknown"),
            source_ref=f"fixture:{self._dataset_ref}#config_revisions/{item['id']}",
            asset_path=item.get("path"),
            field_path=item.get("field"),
            previous_value=str(item["previous_value"]) if item.get("previous_value") is not None else None,
            current_value=str(item["current_value"]) if item.get("current_value") is not None else None,
            committed_at=item.get("committed_at"),
            merged_at=item.get("merged_at"),
            synced_at=item.get("synced_at"),
            observed_at=item.get("committed_at"),
            author=item.get("author"),
            revision=item.get("commit_sha") or item.get("revision"),
            is_emergency=bool(item.get("is_emergency", False)),
        )

    def list(
        self,
        scope: Any,
        window: TimeWindow,
        sources: tuple[ChangeSource, ...],
        context: RunContext,
    ) -> Result[ChangePageWithSourceReceipts]:
        records: list[ChangeRecord] = []
        for item in self._fixture.get("config_revisions", ()):
            rec = self._to_record(item, context.run_id)
            if sources and rec.source not in sources:
                continue
            if scope.service and rec.target != scope.service:
                continue
            records.append(rec)
        receipts = tuple(
            SourceReceipt(
                source=s,
                ok=(s is ChangeSource.GIT),
                count=sum(1 for r in records if r.source is s) if s is ChangeSource.GIT else None,
                gap_code=None if s is ChangeSource.GIT else "SOURCE_NOT_IN_FIXTURE",
                detail=None if s is ChangeSource.GIT else f"Compact fixture has no {s.value} stream",
            )
            for s in (sources or (ChangeSource.GIT,))
        )
        return Result(value=ChangePageWithSourceReceipts(
            items=tuple(records),
            receipts=receipts,
            next_cursor=None,
        ))

    def revision(self, ref: str, context: RunContext) -> Result[Revision]:
        matches = [
            self._to_record(item, context.run_id)
            for item in self._fixture.get("config_revisions", ())
            if item.get("commit_sha") == ref or item.get("id") == ref
        ]
        if not matches:
            return Result(gap=Gap(
                code="REVISION_NOT_FOUND",
                source=f"fixture:{self._dataset_ref}",
                retryable=False,
                detail=f"Revision {ref!r} absent from fixture",
            ))
        first = matches[0]
        return Result(value=Revision(
            revision=first.revision or ref,
            source=first.source,
            target=first.target,
            author=first.author,
            committed_at=first.committed_at,
            changes=tuple(matches),
        ))


def build_fixture_queries(fixture: dict[str, Any], dataset_ref: str) -> Queries:
    """Build contract-compliant read-only `Queries` over a replayed corrected fixture."""
    return Queries(
        metrics=FixtureMetricsQuery(fixture, dataset_ref),
        logs=FixtureLogQuery(fixture, dataset_ref),
        traces=FixtureTraceQuery(fixture, dataset_ref),
        changes=FixtureChangeEvent(fixture, dataset_ref),
    )


@dataclass(frozen=True)
class AgentRunnerOutput:
    """Typed output expected from an injected AgentLoop runner."""

    trajectory: tuple[TrajectoryStep, ...]
    stop_reason: str
    budget_used: dict[str, Any]
    proposal_refs: tuple[str, ...] = ()


AgentRunnerFn = Callable[
    [str, RunContext, Queries, PlatformIncidentCommand, Clock, AgentBudget, AutonomyLevel, bool],
    AgentRunnerOutput,
]


def build_observation_digest(
    incident_id: str,
    run_context: RunContext,
    events: tuple[EventEnvelope, ...],
) -> ObservationDigest:
    """Build an honest ObservationDigest solely from persisted events and evidence refs."""
    evidence: list[str] = []
    gaps: list[str] = []
    seen_ev: set[str] = set()
    for ev in events:
        if ev.run_id != run_context.run_id:
            continue
        for ref in ev.evidence_refs:
            if ref not in seen_ev:
                seen_ev.add(ref)
                evidence.append(ref)
        reason = ev.payload.get("termination_reason") or ev.payload.get("reason")
        if isinstance(reason, str) and reason and reason not in gaps:
            gaps.append(reason)
    if not gaps:
        gaps.extend(("CORRELATE_UNAVAILABLE", "ATTRIBUTE_UNAVAILABLE"))
    summary = (
        f"Provisional replay intake for {incident_id} "
        f"({len(evidence)} evidence refs persisted; read-only investigation)."
    )
    return ObservationDigest(
        run_id=run_context.run_id,
        incident_id=incident_id,
        step_index=0,
        summary=summary,
        evidence_refs=tuple(evidence),
        gaps=tuple(gaps),
    )


def build_deterministic_agent_runner(
    config_override: Mapping[str, Any] | None = None,
) -> AgentRunnerFn | None:
    """Wire Navid's A1-A4 AgentLoop + RulesReasoningAdapter when present; fail closed otherwise."""
    try:
        agent_mod = importlib.import_module("backend.intelligence.agent")
        loop_mod = importlib.import_module("backend.intelligence.agent.loop")
        rules_mod = importlib.import_module("backend.adapters.reasoning.rules_adapter")
        agent_loop_cls = loop_mod.AgentLoop
        rules_adapter_cls = rules_mod.RulesReasoningAdapter
        deps_cls = agent_mod.AgentDependencies
        registry_cls = agent_mod.ToolRegistry
        runtime_ctx_cls = agent_mod.ToolRuntimeContext
        load_config_fn = agent_mod.load_agent_config
    except (ImportError, AttributeError):
        return None

    base_cfg_map: dict[str, Any] = {
        "reasoning": {"adapter": "rules"},
        "autonomy": {"default": "L1", "kill_switch": False},
        "tools": {
            "read": ["query_metrics", "query_logs", "get_trace", "list_changes", "get_revision"],
            "propose": ["propose_attribution", "propose_plan", "ask_operator"],
            "write": [],  # Real remediation remains strictly disabled.
        },
    }
    if config_override is not None:
        base_cfg_map = dict(config_override)

    def _run(
        incident_id: str,
        run_context: RunContext,
        queries: Queries,
        cmd_service: PlatformIncidentCommand,
        _clock: Clock,
        budget: AgentBudget,
        autonomy_level: AutonomyLevel,
        kill_switch_active: bool,
    ) -> AgentRunnerOutput:
        cfg_map = {
            **base_cfg_map,
            "budgets": {
                "max_agent_steps": budget.max_agent_steps,
                "max_tool_calls": budget.max_tool_calls,
                "max_tokens": budget.max_tokens,
                "max_wall_clock_seconds": budget.max_wall_clock_seconds,
                "max_identical_plans": budget.max_identical_plans,
                "max_actions_per_hour": budget.max_actions_per_hour,
            },
        }
        config = load_config_fn(cfg_map)
        phys_clock = SystemClock()
        agent_actor = Actor(subject="agent-local", role=ActorRole.AGENT)
        deps = deps_cls(
            queries=queries,
            incident_command=cmd_service,
            clock=phys_clock,
            agent_actor=agent_actor,
        )
        registry = registry_cls(config, deps)
        reasoning = rules_adapter_cls()
        loop = agent_loop_cls(config, reasoning, registry, phys_clock)

        events = cmd_service.store.read(incident_id)
        obs = build_observation_digest(incident_id, run_context, events)
        current_ver = events[-1].stream_version if events else None

        def _refresh_runtime():
            ks = cmd_service.ledger.get_kill_state()
            view = cmd_service.store.load_projection(incident_id)
            return runtime_ctx_cls(
                run_context=run_context,
                incident_id=incident_id,
                autonomy_level=cmd_service.ledger.get_autonomy_level(incident_id),
                kill_switch_active=bool(ks.get("kill_enabled", True)),
                expected_version=view.version if view is not None else None,
            )

        initial_runtime = runtime_ctx_cls(
            run_context=run_context,
            incident_id=incident_id,
            autonomy_level=autonomy_level,
            kill_switch_active=kill_switch_active,
            expected_version=current_ver,
        )
        state = loop.run(obs, initial_runtime, runtime_refresher=_refresh_runtime)
        usage = state.usage
        proposal_refs = tuple(
            step.result_ref for step in state.trajectory
            if (step.tool_name in ("propose_attribution", "propose_plan", "ask_operator")
                and step.result_ref and step.error is None)
        )
        return AgentRunnerOutput(
            trajectory=tuple(state.trajectory),
            stop_reason=state.stop_reason.value if state.stop_reason else "completed",
            budget_used={
                "steps": usage.steps,
                "tool_calls": usage.tool_calls,
                "tokens": usage.tokens,
                "wall_clock_seconds": usage.wall_clock_seconds,
                "actions_this_hour": usage.actions_this_hour,
            },
            proposal_refs=proposal_refs,
        )

    return _run


class AgentInvestigationService:
    """Runs injected bounded AgentLoop and persists trajectory steps via PlatformIncidentCommand."""

    def __init__(
        self,
        command_service: PlatformIncidentCommand,
        ledger: PostgresAuthorization | MemoryAuthorization,
        agent_runner: AgentRunnerFn | None = None,
        *,
        agent_actor: Actor | None = None,
    ) -> None:
        self.command_service = command_service
        self.ledger = ledger
        self.agent_runner = agent_runner
        self.agent_actor = agent_actor or Actor(subject="agent-local", role=ActorRole.AGENT)

    @observed("agent")
    def investigate(
        self,
        incident_id: str,
        run_context: RunContext,
        queries: Queries,
        *,
        budget: AgentBudget | None = None,
    ) -> dict[str, Any]:
        if self.agent_runner is None:
            raise LookupError("AGENT_LOOP_UNAVAILABLE")

        kill_state = self.ledger.get_kill_state()
        kill_active = bool(kill_state.get("kill_enabled", True))
        autonomy = self.ledger.get_autonomy_level(incident_id)
        active_budget = budget or AgentBudget(
            max_agent_steps=12,
            max_tool_calls=30,
            max_tokens=60000,
            max_wall_clock_seconds=300.0,
            max_identical_plans=2,
            max_actions_per_hour=3,
        )
        clock = SimulationClock(run_context.as_of)

        output = self.agent_runner(
            incident_id,
            run_context,
            queries,
            self.command_service,
            clock,
            active_budget,
            autonomy,
            kill_active,
        )
        investigation_id = f"inv-{uuid4()}"
        persisted_steps: list[dict[str, Any]] = []
        for step in output.trajectory:
            persisted_step = replace(step, step_id=f"{investigation_id}:{step.step_id}")
            step_dict = asdict(persisted_step)
            cmd = CommandRequest(
                command_type="record_agent_step",
                incident_id=incident_id,
                run_id=run_context.run_id,
                payload=step_dict,
            )
            outcome = self.command_service.handle(
                cmd, self.agent_actor, None, f"agent-step:{persisted_step.step_id}",
            )
            persisted_steps.append({
                "step_id": persisted_step.step_id,
                "step_index": step.step_index,
                "tool_name": step.tool_name,
                "stop_reason": step.stop_reason,
                "persisted": outcome.status.value == "applied",
            })
        return {
            "incident_id": incident_id,
            "run_id": run_context.run_id,
            "stop_reason": output.stop_reason,
            "kill_switch_active": kill_active,
            "autonomy_level": autonomy.value,
            "budget_used": dict(output.budget_used),
            "proposal_refs": list(output.proposal_refs),
            "trajectory_count": len(persisted_steps),
            "steps": persisted_steps,
            "real_remediation_enabled": False,
        }
