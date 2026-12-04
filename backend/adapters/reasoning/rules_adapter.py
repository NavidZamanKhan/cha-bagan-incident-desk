"""Deterministic offline rules reasoning adapter (Contract §5 Reasoning port)."""

from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any

from backend.contracts import (
    AgentBudget,
    ObservationDigest,
    RawModelReply,
    RunContext,
    TokenUsage,
)

RULES_ADAPTER_NAME = "rules"
RULES_MODEL_NAME = "deterministic-rules-v1"

RUNTIME_TOOL_RESULT_SCHEMA = "runtime_step_result.v1"
RUNTIME_ATTRIBUTION_SCHEMA = "runtime_attribution.v1"
RUNTIME_PLAN_CANDIDATES_SCHEMA = "runtime_plan_candidates.v1"

VALID_RESULT_STATUSES: frozenset[str] = frozenset({"ok", "failed", "refused"})
_READ_SEQUENCE: tuple[str, ...] = ("query_metrics", "query_logs", "list_changes")
_PROPOSE_TOOLS: frozenset[str] = frozenset(
    {"propose_attribution", "propose_plan", "ask_operator"}
)


def format_runtime_tool_result(
    step_index: int,
    tool_name: str,
    status: str,
    *,
    error_code: str | None = None,
) -> str:
    """Serialize a trusted runtime tool outcome summary for previous_results."""
    if status not in VALID_RESULT_STATUSES:
        raise ValueError(f"Invalid runtime result status {status!r}.")
    payload: dict[str, Any] = {
        "schema": RUNTIME_TOOL_RESULT_SCHEMA,
        "step_index": step_index,
        "tool_name": tool_name,
        "status": status,
    }
    if error_code is not None:
        payload["error_code"] = error_code
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def format_runtime_attribution(
    *,
    decision: str,
    entity: str,
    mechanism: str,
    reason: str,
    evidence_refs: tuple[str, ...],
    field: str | None = None,
    previous: str | None = None,
    current: str | None = None,
    change_ref: str | None = None,
    ruled_out: tuple[str, ...] = (),
) -> str:
    """Serialize Akib's structured attribution summary for deterministic rules consumption."""
    payload: dict[str, Any] = {
        "schema": RUNTIME_ATTRIBUTION_SCHEMA,
        "decision": decision,
        "entity": entity,
        "mechanism": mechanism,
        "reason": reason,
        "evidence_refs": list(evidence_refs),
    }
    if field is not None:
        payload["field"] = field
    if previous is not None:
        payload["previous"] = previous
    if current is not None:
        payload["current"] = current
    if change_ref is not None:
        payload["change_ref"] = change_ref
    if ruled_out:
        payload["ruled_out"] = list(ruled_out)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def format_runtime_plan_candidates(
    *,
    attribution_confirmed: bool,
    reason: str,
    actions: tuple[dict[str, Any], ...],
    evidence_refs: tuple[str, ...],
) -> str:
    """Serialize structured plan candidates gated on confirmed attribution."""
    payload: dict[str, Any] = {
        "schema": RUNTIME_PLAN_CANDIDATES_SCHEMA,
        "attribution_confirmed": attribution_confirmed,
        "reason": reason,
        "actions": [dict(a) for a in actions],
        "evidence_refs": list(evidence_refs),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class _ParsedRuntimeHistory:
    succeeded_tools: frozenset[str]
    failed_tools: tuple[tuple[str, str | None], ...]
    refused_tools: tuple[tuple[str, str | None], ...]
    attribution: dict[str, Any] | None
    attribution_abstained: bool
    plan_candidates: dict[str, Any] | None


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _grounded_refs(raw_refs: Any, valid_refs: frozenset[str]) -> tuple[str, ...] | None:
    if not isinstance(raw_refs, list) or not raw_refs:
        return None
    cleaned: list[str] = []
    for item in raw_refs:
        if not isinstance(item, str) or item not in valid_refs:
            return None
        if item not in cleaned:
            cleaned.append(item)
    return tuple(cleaned)


def _parse_runtime_history(
    previous_results: tuple[str, ...],
    valid_refs: frozenset[str],
) -> _ParsedRuntimeHistory:
    succeeded: set[str] = set()
    failed: list[tuple[str, str | None]] = []
    refused: list[tuple[str, str | None]] = []
    attribution: dict[str, Any] | None = None
    attribution_abstained = False
    plan_candidates: dict[str, Any] | None = None

    for entry in previous_results:
        if not isinstance(entry, str):
            continue
        try:
            obj = json.loads(entry)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, Mapping):
            continue

        schema = obj.get("schema")
        if schema == RUNTIME_TOOL_RESULT_SCHEMA:
            step_idx = obj.get("step_index")
            tool_name = obj.get("tool_name")
            status = obj.get("status")
            error_code = obj.get("error_code")
            if (
                isinstance(step_idx, bool)
                or not isinstance(step_idx, int)
                or step_idx < 0
                or not _is_non_empty_str(tool_name)
                or status not in VALID_RESULT_STATUSES
            ):
                continue
            err_str = error_code if isinstance(error_code, str) and error_code.strip() else None
            if status == "ok":
                succeeded.add(tool_name)
            elif status == "failed":
                failed.append((tool_name, err_str))
            elif status == "refused":
                refused.append((tool_name, err_str))

        elif schema == RUNTIME_ATTRIBUTION_SCHEMA:
            decision = obj.get("decision")
            if decision == "abstained":
                attribution_abstained = True
                attribution = None
                continue
            if decision not in ("proposed", "confirmed"):
                continue
            if not (
                _is_non_empty_str(obj.get("entity"))
                and _is_non_empty_str(obj.get("mechanism"))
                and _is_non_empty_str(obj.get("reason"))
            ):
                continue
            refs = _grounded_refs(obj.get("evidence_refs"), valid_refs)
            if refs is None:
                continue
            parsed_attr: dict[str, Any] = {
                "entity": obj["entity"],
                "mechanism": obj["mechanism"],
                "reason": obj["reason"],
                "evidence_refs": list(refs),
            }
            for opt in ("field", "previous", "current", "change_ref"):
                if _is_non_empty_str(obj.get(opt)):
                    parsed_attr[opt] = obj[opt]
            if isinstance(obj.get("ruled_out"), list) and all(
                _is_non_empty_str(r) for r in obj["ruled_out"]
            ):
                parsed_attr["ruled_out"] = list(obj["ruled_out"])
            attribution = parsed_attr

        elif schema == RUNTIME_PLAN_CANDIDATES_SCHEMA:
            if obj.get("attribution_confirmed") is not True:
                continue
            if not _is_non_empty_str(obj.get("reason")):
                continue
            actions = obj.get("actions")
            if not isinstance(actions, list) or not actions:
                continue
            valid_actions: list[dict[str, Any]] = []
            actions_ok = True
            for act in actions:
                if not isinstance(act, Mapping):
                    actions_ok = False
                    break
                if not (
                    _is_non_empty_str(act.get("operation"))
                    and _is_non_empty_str(act.get("target"))
                ):
                    actions_ok = False
                    break
                valid_actions.append(dict(act))
            if not actions_ok:
                continue
            refs = _grounded_refs(obj.get("evidence_refs"), valid_refs)
            if refs is None:
                continue
            plan_candidates = {
                "reason": obj["reason"],
                "actions": valid_actions,
                "evidence_refs": list(refs),
            }

    return _ParsedRuntimeHistory(
        succeeded_tools=frozenset(succeeded),
        failed_tools=tuple(failed),
        refused_tools=tuple(refused),
        attribution=attribution,
        attribution_abstained=attribution_abstained,
        plan_candidates=plan_candidates,
    )


def _tool_reply(
    tool_name: str,
    arguments: dict[str, Any],
    evidence_refs: tuple[str, ...] | list[str],
    summary: str,
) -> RawModelReply:
    payload = {
        "action": "tool_call",
        "tool_name": tool_name,
        "arguments": arguments,
        "evidence_refs": list(evidence_refs),
        "reasoning_summary": summary,
    }
    return RawModelReply(
        raw_text=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        adapter=RULES_ADAPTER_NAME,
        model=RULES_MODEL_NAME,
        usage=TokenUsage(input_tokens=None, output_tokens=None),
        latency_ms=0.0,
    )


def _stop_reply(
    stop_reason: str,
    evidence_refs: tuple[str, ...] | list[str],
    summary: str,
) -> RawModelReply:
    payload = {
        "action": "stop",
        "stop_reason": stop_reason,
        "evidence_refs": list(evidence_refs),
        "reasoning_summary": summary,
    }
    return RawModelReply(
        raw_text=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        adapter=RULES_ADAPTER_NAME,
        model=RULES_MODEL_NAME,
        usage=TokenUsage(input_tokens=None, output_tokens=None),
        latency_ms=0.0,
    )


class RulesReasoningAdapter:
    """Deterministic offline Reasoning port implementation (never fabricates causes)."""

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        """Select the next bounded read/propose tool call or stop reason deterministically."""
        allowed = frozenset(allowed_tools)
        valid_refs = frozenset(observation.evidence_refs)

        if observation.step_index >= budget.max_agent_steps:
            return _stop_reply(
                "budget_exhausted",
                observation.evidence_refs,
                "Maximum agent step budget reached.",
            )

        history = _parse_runtime_history(previous_results, valid_refs)

        # 1. Refused tools never advance progression
        if history.refused_tools:
            refused_name, err_code = history.refused_tools[-1]
            if (
                "ask_operator" in allowed
                and "ask_operator" not in history.succeeded_tools
                and refused_name != "ask_operator"
            ):
                return _tool_reply(
                    "ask_operator",
                    {
                        "question": f"Tool {refused_name} was refused ({err_code or 'refused'}). How should we proceed?",
                        "reason": f"Prior tool {refused_name} was refused and cannot advance automatically.",
                        "missing": list(observation.gaps),
                    },
                    observation.evidence_refs,
                    f"Requesting operator guidance after refused tool {refused_name}.",
                )
            stop_code = (
                "autonomy_restricted"
                if refused_name in _PROPOSE_TOOLS
                else "escalation_required"
            )
            return _stop_reply(
                stop_code,
                observation.evidence_refs,
                f"Halting after refused tool {refused_name} ({err_code or 'refused'}).",
            )

        # 2. Failed queries/tools never advance to attribution or planning
        if history.failed_tools:
            failed_name, err_code = history.failed_tools[-1]
            if (
                "ask_operator" in allowed
                and "ask_operator" not in history.succeeded_tools
                and failed_name != "ask_operator"
            ):
                return _tool_reply(
                    "ask_operator",
                    {
                        "question": f"Query/tool {failed_name} failed ({err_code or 'failed'}). Please verify source availability.",
                        "reason": f"Cannot attribute reliably after failed tool {failed_name}.",
                        "missing": list(observation.gaps),
                    },
                    observation.evidence_refs,
                    f"Requesting operator review after failed tool {failed_name}.",
                )
            return _stop_reply(
                "escalation_required",
                observation.evidence_refs,
                f"Escalating after failed tool {failed_name} ({err_code or 'failed'}).",
            )

        # 3. Deterministic read-only triage sequence
        for read_tool in _READ_SEQUENCE:
            if read_tool in allowed and read_tool not in history.succeeded_tools:
                if read_tool == "query_metrics":
                    args: dict[str, Any] = {"metric_name": "http_requests_total"}
                elif read_tool == "query_logs":
                    args = {"query": "status>=500", "limit": 100}
                else:
                    args = {"sources": ["git", "gitops", "k8s_audit", "feature_flag"]}
                return _tool_reply(
                    read_tool,
                    args,
                    observation.evidence_refs,
                    f"Collecting telemetry/change evidence via {read_tool}.",
                )

        # 4. Explicit blocking gaps halt causal/plan proposals
        if observation.gaps:
            if "ask_operator" in allowed and "ask_operator" not in history.succeeded_tools:
                return _tool_reply(
                    "ask_operator",
                    {
                        "question": "Required evidence gaps remain. Please supply supplemental data or review.",
                        "reason": f"Blocking gaps present: {', '.join(observation.gaps)}.",
                        "missing": list(observation.gaps),
                    },
                    observation.evidence_refs,
                    "Escalating explicit evidence gaps for operator review.",
                )
            if "ask_operator" in history.succeeded_tools:
                return _stop_reply(
                    "escalation_required",
                    observation.evidence_refs,
                    "Operator review requested for blocking evidence gaps.",
                )
            if not (allowed & _PROPOSE_TOOLS):
                return _stop_reply(
                    "completed",
                    observation.evidence_refs,
                    "Read-only triage complete with explicit gaps.",
                )
            return _stop_reply(
                "escalation_required",
                observation.evidence_refs,
                "Blocking evidence gaps prevent causal attribution.",
            )

        # 5. Grounded attribution proposal (only from Akib's structured result)
        if (
            history.attribution is not None
            and not history.attribution_abstained
            and "propose_attribution" in allowed
            and "propose_attribution" not in history.succeeded_tools
        ):
            attr_args = {
                k: v for k, v in history.attribution.items() if k != "evidence_refs"
            }
            return _tool_reply(
                "propose_attribution",
                attr_args,
                history.attribution["evidence_refs"],
                "Submitting grounded causal attribution proposal.",
            )

        # 6. Grounded plan proposal (only when attribution is confirmed + candidates supplied)
        if (
            history.plan_candidates is not None
            and "propose_plan" in allowed
            and "propose_plan" not in history.succeeded_tools
        ):
            return _tool_reply(
                "propose_plan",
                {
                    "actions": history.plan_candidates["actions"],
                    "reason": history.plan_candidates["reason"],
                },
                history.plan_candidates["evidence_refs"],
                "Submitting grounded recovery plan proposal.",
            )

        # 7. Clean completion after proposals or in read-only L0 mode
        if "propose_plan" in history.succeeded_tools or (
            "propose_attribution" in history.succeeded_tools and history.plan_candidates is None
        ):
            return _stop_reply(
                "completed",
                observation.evidence_refs,
                "Grounded proposal workflow completed.",
            )

        if not (allowed & _PROPOSE_TOOLS):
            return _stop_reply(
                "completed",
                observation.evidence_refs,
                "Read-only L0 observation complete.",
            )

        # 8. Abstain when causal evidence is insufficient (never fabricate!)
        if "ask_operator" in allowed and "ask_operator" not in history.succeeded_tools:
            return _tool_reply(
                "ask_operator",
                {
                    "question": "Causal attribution evidence is insufficient or abstained. Please review.",
                    "reason": "Deterministic rules adapter will not fabricate root causes or plans without grounded attribution.",
                },
                observation.evidence_refs,
                "Abstaining and requesting human review due to insufficient causal evidence.",
            )

        return _stop_reply(
            "escalation_required",
            observation.evidence_refs,
            "Insufficient grounded causal evidence to propose attribution or plan.",
        )
