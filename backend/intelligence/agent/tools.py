"""Allowlisted typed tool registry with deep validation and L0-L3 enforcement."""

import copy
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from backend.contracts import (
    ActionOperation,
    ChangeSource,
    CommandRequest,
    FilterSpec,
    Gap,
    GuardTrace,
    IdempotencyClass,
    Outcome,
    PlannedAction,
    QuerySpec,
    ReceiptStatus,
    RecoveryLadder,
    TimeWindow,
    ToolProposal,
    TraceRef,
    canonical_payload_digest,
)
from backend.intelligence.agent.autonomy import AutonomyController
from backend.intelligence.agent.config import AgentConfig
from backend.intelligence.agent.models import ToolCategory, WriteExecutionPolicy
from backend.intelligence.agent.ports import AgentDependencies, ToolRuntimeContext

RESERVED_ARGUMENT_KEYS: frozenset[str] = frozenset(
    {"actor", "role", "autonomy_level", "kill_switch", "bypass_guards"}
)

_MAX_ARG_DEPTH = 4


@dataclass(frozen=True)
class ToolSpec:
    """Immutable schema and safety metadata for an allowlisted tool."""

    name: str
    category: ToolCategory
    required_args: frozenset[str]
    optional_args: frozenset[str] = frozenset()
    reversible: bool = False
    idempotency_class: IdempotencyClass = IdempotencyClass.NON_IDEMPOTENT
    ladder_level: RecoveryLadder | None = None
    operation: ActionOperation | None = None


DEFAULT_TOOL_SPECS: Mapping[str, ToolSpec] = MappingProxyType(
    {
        # Read-only tools
        "query_metrics": ToolSpec(
            name="query_metrics",
            category=ToolCategory.READ,
            required_args=frozenset({"metric_name"}),
            optional_args=frozenset({"window", "aggregations"}),
        ),
        "query_logs": ToolSpec(
            name="query_logs",
            category=ToolCategory.READ,
            required_args=frozenset({"query"}),
            optional_args=frozenset({"window", "severity", "limit", "cursor"}),
        ),
        "get_trace": ToolSpec(
            name="get_trace",
            category=ToolCategory.READ,
            required_args=frozenset({"trace_id"}),
        ),
        "list_changes": ToolSpec(
            name="list_changes",
            category=ToolCategory.READ,
            required_args=frozenset({"sources"}),
            optional_args=frozenset({"window"}),
        ),
        "get_revision": ToolSpec(
            name="get_revision",
            category=ToolCategory.READ,
            required_args=frozenset({"revision_ref"}),
        ),
        # Proposal tools
        "propose_attribution": ToolSpec(
            name="propose_attribution",
            category=ToolCategory.PROPOSE,
            required_args=frozenset({"entity", "mechanism", "reason"}),
            optional_args=frozenset({"field", "previous", "current", "change_ref", "ruled_out"}),
        ),
        "propose_plan": ToolSpec(
            name="propose_plan",
            category=ToolCategory.PROPOSE,
            required_args=frozenset({"actions", "reason"}),
            optional_args=frozenset({"proposal_ref"}),
        ),
        "ask_operator": ToolSpec(
            name="ask_operator",
            category=ToolCategory.PROPOSE,
            required_args=frozenset({"question", "reason"}),
            optional_args=frozenset({"missing"}),
        ),
        # Write tools (must route via IncidentCommand)
        "open_revert_pr": ToolSpec(
            name="open_revert_pr",
            category=ToolCategory.WRITE,
            required_args=frozenset({"target", "args", "dry_run", "idempotency_key"}),
            optional_args=frozenset({"plan_id", "action_id", "approval_ref", "reason"}),
            reversible=True,
            idempotency_class=IdempotencyClass.NON_IDEMPOTENT,
            ladder_level=RecoveryLadder.ROLL_BACK,
            operation=ActionOperation.OPEN_REVERT_PR,
        ),
        "apply_simulated_action": ToolSpec(
            name="apply_simulated_action",
            category=ToolCategory.WRITE,
            required_args=frozenset({"target", "args", "dry_run", "idempotency_key"}),
            optional_args=frozenset({"plan_id", "action_id", "approval_ref", "reason"}),
            reversible=True,
            idempotency_class=IdempotencyClass.IDEMPOTENT,
            ladder_level=RecoveryLadder.REFRESH,
            operation=ActionOperation.APPLY_SIMULATED_ACTION,
        ),
    }
)


def describe_tool_schemas(
    allowed_tools: Iterable[str],
    specs: Mapping[str, ToolSpec] = DEFAULT_TOOL_SPECS,
) -> dict[str, dict[str, Any]]:
    """Return authoritative argument schemas strictly for the given allowlisted tool names."""
    valid_change_sources = sorted(s.value for s in ChangeSource)
    window_desc = "optional object {start: RFC3339 string, end: RFC3339 string, step_s?: positive int}"
    schemas: dict[str, dict[str, Any]] = {}
    for raw_name in allowed_tools:
        if not isinstance(raw_name, str):
            continue
        name = raw_name.strip()
        spec = specs.get(name)
        if spec is None:
            continue
        arg_types: dict[str, str] = {}
        if name == "query_metrics":
            arg_types["metric_name"] = "non-empty string (e.g. 'http_requests_total' or 'envoy_cluster_upstream_cx_overflow')"
            arg_types["window"] = window_desc
            arg_types["aggregations"] = "optional list of strings"
        elif name == "query_logs":
            arg_types["query"] = "non-empty string (e.g. '503' or 'error')"
            arg_types["window"] = window_desc
            arg_types["severity"] = "optional string"
            arg_types["limit"] = "optional int (1..1000)"
            arg_types["cursor"] = "optional string"
        elif name == "get_trace":
            arg_types["trace_id"] = "non-empty string"
        elif name == "list_changes":
            arg_types["sources"] = f"non-empty list using ONLY values from {valid_change_sources}"
            arg_types["window"] = window_desc
        elif name == "get_revision":
            arg_types["revision_ref"] = "non-empty string"
        elif name == "propose_attribution":
            arg_types["entity"] = "non-empty string"
            arg_types["mechanism"] = "non-empty string"
            arg_types["reason"] = "non-empty string"
        elif name == "propose_plan":
            arg_types["actions"] = "non-empty list of objects {operation: string, target: string}"
            arg_types["reason"] = "non-empty string"
        elif name == "ask_operator":
            arg_types["question"] = "non-empty string"
            arg_types["reason"] = "non-empty string"
        elif spec.category == ToolCategory.WRITE:
            arg_types["target"] = "non-empty string"
            arg_types["args"] = "JSON object"
            arg_types["dry_run"] = "boolean"
            arg_types["idempotency_key"] = "non-empty string"
        schemas[name] = {
            "category": spec.category.value,
            "required_args": sorted(spec.required_args),
            "optional_args": sorted(spec.optional_args),
            "arg_types": arg_types,
        }
    return schemas


@dataclass(frozen=True)
class ToolExecutionResult:
    """Structured result of a ToolRegistry execution attempt."""

    ok: bool
    tool_name: str
    category: ToolCategory | None
    value: Any = None
    gap: Gap | None = None
    outcome: Outcome | None = None
    guard_trace: GuardTrace | None = None
    error_code: str | None = None
    error_detail: str | None = None


def _validate_nested_value(value: Any, path: str, depth: int = 0) -> str | None:
    if depth > _MAX_ARG_DEPTH:
        return f"Argument {path} exceeds maximum nesting depth {_MAX_ARG_DEPTH}."

    if value is None or isinstance(value, (bool, int, str)):
        return None

    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return f"Argument {path} contains non-finite float."
        return None

    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            err = _validate_nested_value(item, f"{path}[{idx}]", depth + 1)
            if err is not None:
                return err
        return None

    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str) or not k.strip():
                return f"Argument {path} contains non-string or empty key."
            if k.strip().lower() in RESERVED_ARGUMENT_KEYS:
                return f"Argument {path}.{k} uses reserved trust key {k!r}."
            err = _validate_nested_value(v, f"{path}.{k}", depth + 1)
            if err is not None:
                return err
        return None

    return f"Argument {path} has unsupported type {type(value).__name__}."


def _validate_window(raw_window: Any) -> str | None:
    if not isinstance(raw_window, Mapping):
        return "window must be a mapping with start and end."
    start = raw_window.get("start")
    end = raw_window.get("end")
    if not isinstance(start, str) or not start.strip():
        return "window.start must be a non-empty string."
    if not isinstance(end, str) or not end.strip():
        return "window.end must be a non-empty string."
    if "step_s" in raw_window and raw_window["step_s"] is not None:
        step_s = raw_window["step_s"]
        if isinstance(step_s, bool) or not isinstance(step_s, int) or step_s <= 0:
            return "window.step_s must be a positive integer."
    return None


def _validate_tool_arguments(
    spec: ToolSpec,
    proposal: ToolProposal,
    args: Mapping[str, Any],
) -> str | None:
    nested_err = _validate_nested_value(args, "arguments", depth=0)
    if nested_err is not None:
        return nested_err

    allowed_keys = spec.required_args | spec.optional_args
    extra = set(args.keys()) - allowed_keys
    if extra:
        return f"Unexpected arguments for {spec.name}: {sorted(extra)}."

    missing = [k for k in sorted(spec.required_args) if k not in args]
    if missing:
        return f"Missing required arguments for {spec.name}: {missing}."

    if "window" in args and args["window"] is not None:
        win_err = _validate_window(args["window"])
        if win_err is not None:
            return win_err

    if spec.name in ("query_metrics", "query_logs", "get_trace", "get_revision"):
        for req_key in spec.required_args:
            val = args[req_key]
            if not isinstance(val, str) or not val.strip():
                return f"{spec.name}.{req_key} must be a non-empty string."

    if spec.name == "query_logs" and "limit" in args and args["limit"] is not None:
        lim = args["limit"]
        if isinstance(lim, bool) or not isinstance(lim, int) or lim <= 0 or lim > 1000:
            return "query_logs.limit must be an integer between 1 and 1000."

    if spec.name == "list_changes":
        sources = args["sources"]
        if isinstance(sources, (str, bytes)) or not isinstance(sources, (list, tuple)) or not sources:
            return "list_changes.sources must be a non-empty list."
        valid_sources = {s.value for s in ChangeSource}
        for src in sources:
            if not isinstance(src, str) or src not in valid_sources:
                return f"list_changes.sources contains invalid source {src!r}."

    if spec.name == "propose_plan":
        actions = args["actions"]
        if isinstance(actions, (str, bytes)) or not isinstance(actions, (list, tuple)) or not actions:
            return "propose_plan.actions must be a non-empty list."
        for idx, act in enumerate(actions):
            if not isinstance(act, Mapping):
                return f"propose_plan.actions[{idx}] must be a mapping."
            if not isinstance(act.get("operation"), str) or not act["operation"].strip():
                return f"propose_plan.actions[{idx}].operation must be a non-empty string."
            if not isinstance(act.get("target"), str) or not act["target"].strip():
                return f"propose_plan.actions[{idx}].target must be a non-empty string."

    if spec.category == ToolCategory.WRITE:
        if not isinstance(args["target"], str) or not args["target"].strip():
            return f"{spec.name}.target must be a non-empty string."
        if not isinstance(args["args"], Mapping):
            return f"{spec.name}.args must be a mapping."
        if not isinstance(args["dry_run"], bool):
            return f"{spec.name}.dry_run must be a boolean."
        if proposal.dry_run and args["dry_run"] is not True:
            return f"{spec.name}.dry_run conflicts with proposal.dry_run."
        idem = args["idempotency_key"]
        if not isinstance(idem, str) or not idem.strip():
            return f"{spec.name}.idempotency_key must be a non-empty string."
        if proposal.idempotency_key is not None and proposal.idempotency_key != idem:
            return f"{spec.name}.idempotency_key conflicts with proposal.idempotency_key."

    return None


def _default_window(runtime: ToolRuntimeContext) -> TimeWindow:
    return TimeWindow(
        start=runtime.run_context.as_of,
        end=runtime.run_context.as_of,
    )


def _window_from_args(args: Mapping[str, Any], runtime: ToolRuntimeContext) -> TimeWindow:
    raw = args.get("window")
    if isinstance(raw, Mapping):
        return TimeWindow(
            start=raw["start"],
            end=raw["end"],
            step_s=raw.get("step_s"),
        )
    return _default_window(runtime)


class ToolRegistry:
    """Allowlisted typed tool registry enforcing L0-L3, trusted runtime inputs, and IncidentCommand."""

    def __init__(
        self,
        config: AgentConfig,
        deps: AgentDependencies,
        specs: Mapping[str, ToolSpec] = DEFAULT_TOOL_SPECS,
        *,
        write_policy: WriteExecutionPolicy | None = None,
        autonomy_controller: AutonomyController | None = None,
    ) -> None:
        if (
            write_policy is not None
            and autonomy_controller is not None
            and write_policy != autonomy_controller.write_policy
        ):
            raise ValueError("ToolRegistry write_policy conflicts with autonomy_controller.write_policy.")
        self._config = config
        self._deps = deps
        self._autonomy = autonomy_controller or AutonomyController(
            config, deps.clock, write_policy=write_policy
        )
        registered: dict[str, ToolSpec] = {}
        for name, spec in specs.items():
            cfg_cat = config.tools.category_of(name)
            if cfg_cat is not None and cfg_cat == spec.category:
                registered[name] = spec
        self._specs: Mapping[str, ToolSpec] = MappingProxyType(registered)

    @property
    def write_policy(self) -> WriteExecutionPolicy:
        """Return the single consistent write-enablement policy."""
        return self._autonomy.write_policy

    @property
    def autonomy_controller(self) -> AutonomyController:
        """Return the AutonomyController bound to this registry."""
        return self._autonomy

    def allowed_tool_names(self) -> tuple[str, ...]:
        """Return registered and allowlisted tool names in sorted order."""
        return tuple(sorted(self._specs.keys()))

    def execute(
        self,
        proposal: ToolProposal,
        runtime: ToolRuntimeContext,
    ) -> ToolExecutionResult:
        """Validate, gate by trusted autonomy/kill-switch, and dispatch a ToolProposal."""
        if proposal.run_id != runtime.run_context.run_id:
            return ToolExecutionResult(
                ok=False,
                tool_name=proposal.tool_name,
                category=None,
                error_code="RUN_CONTEXT_MISMATCH",
                error_detail="Proposal run_id does not match trusted RunContext.",
            )
        if proposal.incident_id != runtime.incident_id:
            return ToolExecutionResult(
                ok=False,
                tool_name=proposal.tool_name,
                category=None,
                error_code="INCIDENT_MISMATCH",
                error_detail="Proposal incident_id does not match trusted runtime incident_id.",
            )

        spec = self._specs.get(proposal.tool_name)
        if spec is None:
            return ToolExecutionResult(
                ok=False,
                tool_name=proposal.tool_name,
                category=None,
                error_code="TOOL_NOT_ALLOWED",
                error_detail=f"Tool {proposal.tool_name!r} is not allowlisted.",
            )

        try:
            args_copy = copy.deepcopy(dict(proposal.arguments))
        except Exception as exc:  # noqa: BLE001 - untrusted arguments must fail closed
            return ToolExecutionResult(
                ok=False,
                tool_name=spec.name,
                category=spec.category,
                error_code="INVALID_TOOL_ARGUMENTS",
                error_detail=f"Arguments could not be copied safely: {exc}",
            )

        arg_err = _validate_tool_arguments(spec, proposal, args_copy)
        if arg_err is not None:
            return ToolExecutionResult(
                ok=False,
                tool_name=spec.name,
                category=spec.category,
                error_code="INVALID_TOOL_ARGUMENTS",
                error_detail=arg_err,
            )

        planned = (
            self._build_planned_action(spec, proposal, args_copy)
            if spec.category == ToolCategory.WRITE
            else None
        )
        decision = self._autonomy.evaluate_dispatch(
            tool_name=spec.name,
            category=spec.category,
            arguments=args_copy,
            runtime=runtime,
            reversible=spec.reversible,
            idempotency_class=spec.idempotency_class,
            planned_action=planned,
            evaluate_guards=self._deps.evaluate_guards,
        )
        if not decision.allowed:
            return ToolExecutionResult(
                ok=False,
                tool_name=spec.name,
                category=spec.category,
                guard_trace=decision.guard_trace,
                error_code=decision.reason_code,
                error_detail=decision.detail,
            )

        if spec.category == ToolCategory.READ:
            return self._execute_read(spec, args_copy, runtime)

        if spec.category == ToolCategory.PROPOSE:
            return self._execute_propose(spec, proposal, args_copy, runtime)

        # WRITE at L2 or L3: consume L2 replay key and defer final atomic admission to backend
        self._autonomy.mark_approval_consumed(decision.approval_replay_key)
        return self._execute_write(
            spec,
            args_copy,
            runtime,
            decision.guard_trace,
            action_digest=decision.action_digest,
        )

    def _build_planned_action(
        self,
        spec: ToolSpec,
        proposal: ToolProposal,
        args: Mapping[str, Any],
    ) -> PlannedAction:
        action_args = dict(args["args"])
        digest = canonical_payload_digest(
            {"operation": spec.name, "target": args["target"], "args": action_args}
        )
        return PlannedAction(
            id=args.get("action_id") or proposal.proposal_id,
            ladder_level=spec.ladder_level or RecoveryLadder.ESCALATE,
            operation=spec.operation or ActionOperation.REQUEST_REVIEW,
            target=args["target"],
            args=action_args,
            idempotency_class=spec.idempotency_class,
            reversible=spec.reversible,
            undo_description="Revert or compensate allowlisted action",
            radius=f"target:{args['target']}",
            expected_effect="Bounded mitigation",
            precondition="Allowlisted and guard-checked",
            requires_approval=True,
            evidence_refs=proposal.evidence_refs,
            digest=digest,
        )

    def _execute_read(
        self,
        spec: ToolSpec,
        args: Mapping[str, Any],
        runtime: ToolRuntimeContext,
    ) -> ToolExecutionResult:
        ctx = runtime.run_context
        window = _window_from_args(args, runtime)

        if spec.name == "query_metrics":
            aggs = tuple(args.get("aggregations", ()))
            res = self._deps.queries.metrics.range(
                QuerySpec(metric_name=args["metric_name"], scope=ctx.scope, window=window, aggregations=aggs),
                ctx,
            )
        elif spec.name == "query_logs":
            res = self._deps.queries.logs.search(
                FilterSpec(
                    scope=ctx.scope,
                    query=args["query"],
                    severity=args.get("severity"),
                    limit=args.get("limit", 100),
                ),
                window,
                args.get("cursor"),
                ctx,
            )
        elif spec.name == "get_trace":
            res = self._deps.queries.traces.get(TraceRef(trace_id=args["trace_id"]), ctx)
        elif spec.name == "list_changes":
            sources = tuple(ChangeSource(s) for s in args["sources"])
            res = self._deps.queries.changes.list(ctx.scope, window, sources, ctx)
        elif spec.name == "get_revision":
            res = self._deps.queries.changes.revision(args["revision_ref"], ctx)
        else:
            return ToolExecutionResult(
                ok=False,
                tool_name=spec.name,
                category=spec.category,
                error_code="UNSUPPORTED_READ_TOOL",
                error_detail=f"No handler bound for read tool {spec.name!r}.",
            )

        if res.is_gap and res.gap is not None:
            return ToolExecutionResult(
                ok=False,
                tool_name=spec.name,
                category=spec.category,
                gap=res.gap,
                error_code=res.gap.code,
                error_detail=res.gap.detail,
            )

        return ToolExecutionResult(
            ok=True,
            tool_name=spec.name,
            category=spec.category,
            value=res.value,
        )

    def _execute_propose(
        self,
        spec: ToolSpec,
        proposal: ToolProposal,
        args: Mapping[str, Any],
        runtime: ToolRuntimeContext,
    ) -> ToolExecutionResult:
        cmd = CommandRequest(
            command_type=spec.name,
            incident_id=runtime.incident_id,
            run_id=runtime.run_context.run_id,
            target=args.get("entity"),
            payload={"proposal_id": proposal.proposal_id, **dict(args),
                     "evidence_refs": list(proposal.evidence_refs)},
            dry_run=False,
        )
        outcome = self._deps.incident_command.handle(
            cmd,
            self._deps.agent_actor,
            runtime.expected_version,
            f"proposal:{proposal.proposal_id}",
        )
        ok = outcome.status not in (ReceiptStatus.REFUSED, ReceiptStatus.FAILED)
        return ToolExecutionResult(
            ok=ok,
            tool_name=spec.name,
            category=spec.category,
            value=outcome,
            outcome=outcome,
            guard_trace=outcome.guard_trace,
            error_code=None if ok else outcome.error,
            error_detail=None if ok else outcome.detail,
        )

    def _execute_write(
        self,
        spec: ToolSpec,
        args: Mapping[str, Any],
        runtime: ToolRuntimeContext,
        guard_trace: GuardTrace | None,
        *,
        action_digest: str | None = None,
    ) -> ToolExecutionResult:
        checkpoint = runtime.approval_checkpoint
        snapshot = runtime.safety_snapshot
        cmd = CommandRequest(
            command_type=spec.name,
            incident_id=runtime.incident_id,
            run_id=runtime.run_context.run_id,
            target=args["target"],
            payload={
                "args": dict(args["args"]),
                "plan_id": args.get("plan_id"),
                "action_id": args.get("action_id"),
                "approval_ref": args.get("approval_ref"),
                "reason": args.get("reason"),
                "action_digest": action_digest,
                "plan_version": checkpoint.plan_version if checkpoint is not None else None,
                "policy_version": snapshot.policy_version if snapshot is not None else runtime.policy_version,
                "kill_version": snapshot.kill_version if snapshot is not None else runtime.kill_version,
            },
            dry_run=args["dry_run"],
        )
        outcome = self._deps.incident_command.handle(
            cmd,
            self._deps.agent_actor,
            runtime.expected_version,
            args["idempotency_key"],
        )
        ok = outcome.status not in (ReceiptStatus.REFUSED, ReceiptStatus.FAILED)
        return ToolExecutionResult(
            ok=ok,
            tool_name=spec.name,
            category=spec.category,
            value=outcome,
            outcome=outcome,
            guard_trace=outcome.guard_trace or guard_trace,
            error_code=None if ok else outcome.error,
            error_detail=None if ok else outcome.detail,
        )
