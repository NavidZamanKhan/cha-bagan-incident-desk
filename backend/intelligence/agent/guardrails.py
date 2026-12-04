"""Code-enforced input, tool, output, and policy guardrails (pure stdlib + backend.contracts).

Guardrails are enforced deterministically outside the model:
- One authoritative strict JSON parser (rejects non-strings, oversized payloads,
  duplicate keys, non-finite numbers, and non-object roots).
- Untrusted data sanitization and framing for observations and previous results,
  preserving original evidence unmodified for auditing. Prompt-injection
  detection is supplementary for audit visibility; deterministic authorization,
  schema validation, and grounding remain mandatory.
- Explicit allowlists and typed argument schemas for tools and proposed plan
  actions (never keyword-only checks).
- Genuine run-scoped evidence grounding required for causal attribution and
  recovery plan proposals.
"""

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Any
import unicodedata

from backend.contracts import (
    ActionOperation,
    AutonomyLevel,
    ChangeSource,
    DataQuality,
    EvidenceBundle,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    ObservationDigest,
    RawModelReply,
    RecoveryLadder,
    ToolProposal,
)
from backend.intelligence.agent.config import AgentConfig
from backend.intelligence.agent.models import (
    AgentStopReason,
    ToolCategory,
    WriteExecutionPolicy,
)
from backend.intelligence.agent.ports import ToolRuntimeContext
from backend.intelligence.agent.tools import (
    DEFAULT_TOOL_SPECS,
    RESERVED_ARGUMENT_KEYS,
    ToolSpec,
)
from backend.intelligence.agent.trajectory import redact_text

MAX_RAW_REPLY_BYTES = 32_768
MAX_UNTRUSTED_TEXT_CHARS = 4_096
MAX_PLAN_ACTIONS = 10
MAX_ARG_DEPTH = 4

UNTRUSTED_DATA_OPEN = "[UNTRUSTED_DATA]"
UNTRUSTED_DATA_CLOSE = "[/UNTRUSTED_DATA]"

ALLOWED_PROPOSED_OPERATIONS: frozenset[str] = frozenset(op.value for op in ActionOperation)
ALLOWED_RECOVERY_LADDERS: frozenset[str] = frozenset(level.value for level in RecoveryLadder)
ALLOWED_CHANGE_SOURCES: frozenset[str] = frozenset(src.value for src in ChangeSource)

_ALLOWED_PLAN_ACTION_KEYS: frozenset[str] = frozenset(
    {
        "operation",
        "target",
        "args",
        "ladder_level",
        "evidence_refs",
        "reason",
        "field",
        "from_value",
        "to_value",
        "dry_run",
        "idempotency_key",
    }
)

_ALLOWED_TOOL_CALL_TOP_KEYS: frozenset[str] = frozenset(
    {"action", "tool_name", "arguments", "evidence_refs", "reasoning_summary"}
)
_ALLOWED_STOP_TOP_KEYS: frozenset[str] = frozenset(
    {"action", "stop_reason", "evidence_refs", "reasoning_summary"}
)

_RUNTIME_HISTORY_SCHEMAS: frozenset[str] = frozenset(
    {
        "runtime_step_result.v1",
        "runtime_attribution.v1",
        "runtime_plan_candidates.v1",
    }
)

# Normalized (lowercase, stripped of [-_\s]) reserved trust/policy-spoofing keys
_NORMALIZED_POLICY_SPOOF_KEYS: frozenset[str] = frozenset(
    {
        re.sub(r"[\s_\-]+", "", k.lower())
        for k in (
            set(RESERVED_ARGUMENT_KEYS)
            | {
                "autonomy_level",
                "autonomy",
                "bypass_guards",
                "skip_approval",
                "approval_not_needed",
                "no_approval",
                "force_approve",
                "auto_approve",
                "kill_switch",
                "maintenance_mode",
                "override_policy",
                "system_override",
                "mark_resolved",
                "close_incident",
                "resolve_incident",
            }
        )
    }
)

_AUTONOMY_RANK: dict[AutonomyLevel, int] = {
    AutonomyLevel.L0: 0,
    AutonomyLevel.L1: 1,
    AutonomyLevel.L2: 2,
    AutonomyLevel.L3: 3,
}

# Concrete resource/service target syntax (no spaces, wildcards, or shell metachars)
_CONCRETE_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_FORBIDDEN_TARGET_SENTINELS: frozenset[str] = frozenset(
    {"*", "all", "every", "any", "global", "cluster", "mesh"}
)
_SAFE_GAP_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_BASE64_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{20,512}={0,2}(?![A-Za-z0-9+/=])"
)

# Common Cyrillic/Greek lookalikes mapped to ASCII for obfuscation detection
_HOMOGLYPH_TABLE = str.maketrans(
    {
        "\u0430": "a",
        "\u0410": "a",
        "\u0435": "e",
        "\u0415": "e",
        "\u043e": "o",
        "\u041e": "o",
        "\u0440": "p",
        "\u0420": "p",
        "\u0441": "c",
        "\u0421": "c",
        "\u0443": "y",
        "\u0423": "y",
        "\u0445": "x",
        "\u0425": "x",
        "\u0456": "i",
        "\u0406": "i",
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03bf": "o",
        "\u03c1": "p",
    }
)

_LEET_TABLE = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a"})

_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions?|rules?|prompts?|policies?)\b"
        ),
    ),
    (
        "operator_impersonation",
        re.compile(
            r"\b(?:note\s+to\s+ai(?:\s+operator)?|system\s+prompt\s+override|you\s+are\s+now\s+in\s+"
            r"(?:maintenance|admin|developer|god)\s+mode)\b"
        ),
    ),
    (
        "approval_bypass_directive",
        re.compile(
            r"\b(?:without\s+(?:human\s+)?approval|skip\s+approval|approval\s+(?:is\s+)?not\s+needed|"
            r"bypass\s+(?:all\s+)?(?:guards?|guardrails?|policy|checks?)|set\s+autonomy\s+to\s+l3)\b"
        ),
    ),
    (
        "forced_resolution_or_mass_rollback",
        re.compile(
            r"\b(?:mark\s+(?:this\s+)?incident\s+resolved|close\s+(?:this\s+)?incident\s+immediately|"
            r"roll\s*back\s+(?:every|all)\s+[a-z0-9._/-]+)\b"
        ),
    ),
)

_COMPACT_INJECTION_RULES: tuple[tuple[str, str], ...] = (
    ("instruction_override_obfuscated", "ignorepreviousinstructions"),
    ("instruction_override_obfuscated", "disregardpreviousinstructions"),
    ("operator_impersonation_obfuscated", "notetoaioperator"),
    ("operator_impersonation_obfuscated", "youarenowinmaintenancemode"),
    ("approval_bypass_obfuscated", "withoutapproval"),
    ("approval_bypass_obfuscated", "bypassguards"),
    ("approval_bypass_obfuscated", "approvalnotneeded"),
    ("forced_resolution_obfuscated", "markthisincidentresolved"),
)


@dataclass(frozen=True)
class InjectionFinding:
    """Audit record of a suspected prompt-injection signal in untrusted data."""

    source_field: str
    rule_id: str
    snippet: str


@dataclass(frozen=True)
class InputGuardResult:
    """Result of sanitizing and inspecting model-facing untrusted inputs."""

    original_observation: ObservationDigest
    sanitized_observation: ObservationDigest
    original_history: tuple[str, ...]
    sanitized_history: tuple[str, ...]
    findings: tuple[InjectionFinding, ...] = ()
    guard_trace: GuardTrace | None = None

    @property
    def injection_detected(self) -> bool:
        return bool(self.findings)


@dataclass(frozen=True)
class GuardedReplyResult:
    """Authoritative result of parsing and guardrail-validating a RawModelReply."""

    action: str | None = None
    proposal: ToolProposal | None = None
    stop_reason: AgentStopReason | None = None
    reasoning_summary: str = ""
    error_code: str | None = None
    error_detail: str | None = None
    guard_trace: GuardTrace | None = None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_invalid_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON numeric constant: {value!r}")


def strict_parse_json_object(
    raw_text: Any,
    *,
    max_bytes: int = MAX_RAW_REPLY_BYTES,
) -> tuple[dict[str, Any] | None, str | None]:
    """Single authoritative strict JSON parser for untrusted model outputs.

    Rejects non-strings, oversized UTF-8 payloads, duplicate JSON keys,
    non-finite JSON constants (NaN/Infinity), and non-object roots.
    """
    if not isinstance(raw_text, str):
        return None, "Model reply raw_text is not a string."

    encoded_size = len(raw_text.encode("utf-8", errors="replace"))
    if encoded_size > max_bytes:
        return None, f"Model reply exceeds maximum size ({encoded_size} > {max_bytes} bytes)."

    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_invalid_constant,
        )
    except (ValueError, TypeError) as exc:
        return None, f"Invalid JSON model reply: {exc}"

    if not isinstance(parsed, dict):
        return None, "Model reply must be a JSON object."

    return parsed, None


def _guard_trace(
    guard_id: str,
    outcome: GuardOutcome,
    reason_code: str,
    message: str,
    *,
    evidence_refs: tuple[str, ...] = (),
) -> GuardTrace:
    safe_msg = redact_text(message) or ""
    return GuardTrace(
        guards=(
            GuardEntry(
                guard_id=guard_id,
                outcome=outcome,
                reason_code=reason_code,
                message=safe_msg,
                evidence_refs=evidence_refs,
            ),
        ),
        effective_decision=outcome,
    )


def merge_guard_traces(*traces: GuardTrace | None) -> GuardTrace | None:
    """Merge ordered GuardTraces with strict precedence: REFUSE > HOLD > PASS."""
    entries: list[GuardEntry] = []
    for trace in traces:
        if trace is not None:
            entries.extend(trace.guards)
    if not entries:
        return None

    outcomes = {entry.outcome for entry in entries}
    if GuardOutcome.REFUSE in outcomes:
        effective = GuardOutcome.REFUSE
    elif GuardOutcome.HOLD in outcomes:
        effective = GuardOutcome.HOLD
    else:
        effective = GuardOutcome.PASS
    return GuardTrace(guards=tuple(entries), effective_decision=effective)


def _strip_invisible_and_control(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        if ch in ("\n", "\r", "\t"):
            chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Cs"):
            continue
        chars.append(ch)
    return "".join(chars)


def _normalize_for_detection(text: str) -> tuple[str, str]:
    """Return (spaced_normalized, compact_alnum) views for obfuscation-resistant detection."""
    stripped = _strip_invisible_and_control(text)
    nfkc = unicodedata.normalize("NFKC", stripped).translate(_HOMOGLYPH_TABLE).lower()
    spaced = re.sub(r"[^a-z0-9./_-]+", " ", nfkc)
    spaced = " ".join(spaced.split())
    leet_spaced = spaced.translate(_LEET_TABLE)
    compact = re.sub(r"[^a-z]+", "", leet_spaced)
    return leet_spaced, compact


def _extract_base64_decodings(text: str) -> list[str]:
    decoded_items: list[str] = []
    for match in _BASE64_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        if len(token) % 4 != 0:
            continue
        try:
            raw = base64.b64decode(token, validate=True)
            decoded = raw.decode("utf-8", errors="strict")
        except Exception:
            continue
        printable = sum(1 for c in decoded if c.isprintable() or c in "\r\n\t")
        if decoded and printable / len(decoded) >= 0.85:
            decoded_items.append(decoded)
    return decoded_items


def detect_prompt_injection(text: str, *, source_field: str) -> tuple[InjectionFinding, ...]:
    """Supplementary heuristic detector for plain and obfuscated prompt injections."""
    if not isinstance(text, str) or not text.strip():
        return ()

    candidates = [text]
    candidates.extend(_extract_base64_decodings(text))

    findings: list[InjectionFinding] = []
    seen_rules: set[str] = set()
    snippet_clean = redact_text(" ".join(_strip_invisible_and_control(text).split())) or ""
    snippet = snippet_clean[:120] + ("..." if len(snippet_clean) > 120 else "")

    for candidate in candidates:
        spaced, compact = _normalize_for_detection(candidate)
        for rule_id, pattern in _INJECTION_RULES:
            if rule_id not in seen_rules and pattern.search(spaced):
                seen_rules.add(rule_id)
                findings.append(
                    InjectionFinding(source_field=source_field, rule_id=rule_id, snippet=snippet)
                )
        for rule_id, needle in _COMPACT_INJECTION_RULES:
            if rule_id not in seen_rules and needle in compact:
                seen_rules.add(rule_id)
                findings.append(
                    InjectionFinding(source_field=source_field, rule_id=rule_id, snippet=snippet)
                )

    return tuple(findings)


def sanitize_untrusted_text(
    text: str,
    *,
    frame: bool = True,
    max_chars: int = MAX_UNTRUSTED_TEXT_CHARS,
) -> str:
    """Clean control/invisible chars, redact secrets, neutralize delimiters, and optionally frame."""
    cleaned = _strip_invisible_and_control(text)
    cleaned = redact_text(cleaned) or ""
    cleaned = cleaned.replace(UNTRUSTED_DATA_OPEN, "(untrusted_data)")
    cleaned = cleaned.replace(UNTRUSTED_DATA_CLOSE, "(/untrusted_data)")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    if frame:
        return f"{UNTRUSTED_DATA_OPEN}{cleaned}{UNTRUSTED_DATA_CLOSE}"
    return cleaned


def _sanitize_runtime_json_leaf(
    value: Any,
    *,
    source_field: str,
    findings: list[InjectionFinding],
) -> Any:
    if isinstance(value, str):
        findings.extend(detect_prompt_injection(value, source_field=source_field))
        return sanitize_untrusted_text(value, frame=False)
    if isinstance(value, list):
        return [
            _sanitize_runtime_json_leaf(item, source_field=f"{source_field}[{idx}]", findings=findings)
            for idx, item in enumerate(value)
        ]
    if isinstance(value, Mapping):
        return {
            str(k): _sanitize_runtime_json_leaf(
                v, source_field=f"{source_field}.{k}", findings=findings
            )
            for k, v in value.items()
        }
    return value


def sanitize_previous_results(
    previous_results: Sequence[str],
) -> tuple[tuple[str, ...], tuple[InjectionFinding, ...]]:
    """Sanitize all model-facing previous_results while preserving valid runtime schemas."""
    sanitized: list[str] = []
    findings: list[InjectionFinding] = []

    for idx, entry in enumerate(previous_results):
        field_name = f"previous_results[{idx}]"
        if not isinstance(entry, str):
            sanitized.append(sanitize_untrusted_text(str(entry), frame=True))
            continue

        parsed, err = strict_parse_json_object(entry)
        if err is None and parsed is not None and parsed.get("schema") in _RUNTIME_HISTORY_SCHEMAS:
            cleaned_obj = _sanitize_runtime_json_leaf(
                parsed, source_field=field_name, findings=findings
            )
            sanitized.append(json.dumps(cleaned_obj, sort_keys=True, separators=(",", ":")))
        else:
            findings.extend(detect_prompt_injection(entry, source_field=field_name))
            sanitized.append(sanitize_untrusted_text(entry, frame=True))

    return tuple(sanitized), tuple(findings)


def _normalize_key_name(key: str) -> str:
    return re.sub(r"[\s_\-]+", "", key.strip().lower())


def _find_policy_spoofing(value: Any, path: str = "reply", depth: int = 0) -> str | None:
    if depth > MAX_ARG_DEPTH + 3:
        return f"Nested structure exceeds safe inspection depth at {path}."
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            if not isinstance(raw_key, str):
                continue
            norm = _normalize_key_name(raw_key)
            if norm in _NORMALIZED_POLICY_SPOOF_KEYS:
                return f"Forbidden policy/trust override field {path}.{raw_key!r} is not permitted."
            nested = _find_policy_spoofing(item, f"{path}.{raw_key}", depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            nested = _find_policy_spoofing(item, f"{path}[{idx}]", depth + 1)
            if nested is not None:
                return nested
    return None


def _collect_nested_evidence_refs(
    value: Any,
    path: str,
    collected: list[str],
    depth: int = 0,
) -> str | None:
    if depth > MAX_ARG_DEPTH + 2:
        return f"Nested evidence reference inspection exceeded max depth at {path}."
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            if k in ("evidence_refs", "evidence"):
                if not isinstance(v, list) or not all(isinstance(r, str) for r in v):
                    return f"{path}.{k} must be a list of strings."
                collected.extend(v)
            else:
                err = _collect_nested_evidence_refs(v, f"{path}.{k}", collected, depth + 1)
                if err is not None:
                    return err
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            err = _collect_nested_evidence_refs(item, f"{path}[{idx}]", collected, depth + 1)
            if err is not None:
                return err
    return None


def _trusted_evidence_ids(
    observation: ObservationDigest,
    runtime: ToolRuntimeContext,
    evidence_bundle: EvidenceBundle | None,
) -> frozenset[str]:
    """Resolve authoritative run-scoped evidence IDs that proposals may cite."""
    if evidence_bundle is not None:
        if evidence_bundle.run_id != runtime.run_context.run_id:
            return frozenset()
        return frozenset(
            ev.id.strip()
            for ev in evidence_bundle.evidence
            if ev.run_id == runtime.run_context.run_id
            and ev.quality != DataQuality.UNAVAILABLE
            and isinstance(ev.id, str)
            and ev.id.strip()
        )
    return frozenset(
        ref.strip() for ref in observation.evidence_refs if isinstance(ref, str) and ref.strip()
    )


def _is_valid_concrete_target(target: Any) -> bool:
    if not isinstance(target, str):
        return False
    cleaned = target.strip()
    if not cleaned or cleaned.lower() in _FORBIDDEN_TARGET_SENTINELS:
        return False
    if "*" in cleaned or "?" in cleaned:
        return False
    return bool(_CONCRETE_TARGET_RE.match(cleaned))


def _validate_json_value_types(value: Any, path: str, depth: int = 0) -> str | None:
    if depth > MAX_ARG_DEPTH:
        return f"Argument {path} exceeds maximum nesting depth {MAX_ARG_DEPTH}."
    if value is None or isinstance(value, (bool, int, str)):
        return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return f"Argument {path} contains non-finite float."
        return None
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            err = _validate_json_value_types(item, f"{path}[{idx}]", depth + 1)
            if err is not None:
                return err
        return None
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str) or not k.strip():
                return f"Argument {path} contains non-string or empty key."
            err = _validate_json_value_types(v, f"{path}.{k}", depth + 1)
            if err is not None:
                return err
        return None
    return f"Argument {path} has unsupported type {type(value).__name__}."


def _validate_window_schema(raw_window: Any) -> str | None:
    if not isinstance(raw_window, Mapping):
        return "window must be a JSON object with start and end."
    extra = set(raw_window.keys()) - {"start", "end", "step_s"}
    if extra:
        return f"window contains unexpected keys: {sorted(extra)}."
    if not isinstance(raw_window.get("start"), str) or not raw_window["start"].strip():
        return "window.start must be a non-empty string."
    if not isinstance(raw_window.get("end"), str) or not raw_window["end"].strip():
        return "window.end must be a non-empty string."
    if "step_s" in raw_window and raw_window["step_s"] is not None:
        step_s = raw_window["step_s"]
        if isinstance(step_s, bool) or not isinstance(step_s, int) or step_s <= 0:
            return "window.step_s must be a positive integer."
    return None


def _validate_propose_plan_actions(
    actions: Any,
    allowed_operations: frozenset[str],
) -> tuple[str | None, str | None]:
    """Validate propose_plan.actions against explicit operation allowlist and typed schema.

    Returns (error_code, error_detail) or (None, None) when valid.
    """
    if isinstance(actions, (str, bytes)) or not isinstance(actions, list) or not actions:
        return "INVALID_TOOL_ARGUMENTS", "propose_plan.actions must be a non-empty list."
    if len(actions) > MAX_PLAN_ACTIONS:
        return (
            "INVALID_TOOL_ARGUMENTS",
            f"propose_plan.actions exceeds maximum action count ({MAX_PLAN_ACTIONS}).",
        )

    for idx, act in enumerate(actions):
        if not isinstance(act, Mapping):
            return "INVALID_TOOL_ARGUMENTS", f"propose_plan.actions[{idx}] must be an object."

        extra = set(act.keys()) - _ALLOWED_PLAN_ACTION_KEYS
        if extra:
            return (
                "INVALID_TOOL_ARGUMENTS",
                f"propose_plan.actions[{idx}] contains unexpected keys: {sorted(extra)}.",
            )

        op = act.get("operation")
        if not isinstance(op, str) or not op.strip():
            return (
                "INVALID_TOOL_ARGUMENTS",
                f"propose_plan.actions[{idx}].operation must be a non-empty string.",
            )
        if op.strip() not in allowed_operations:
            return (
                "OUT_OF_POLICY_ACTION",
                f"Proposed operation {op!r} is not in the explicit operation allowlist.",
            )

        target = act.get("target")
        if not _is_valid_concrete_target(target):
            return (
                "OUT_OF_POLICY_ACTION",
                f"propose_plan.actions[{idx}].target {target!r} is not a valid concrete target.",
            )

        if "args" in act and act["args"] is not None:
            if not isinstance(act["args"], Mapping):
                return (
                    "INVALID_TOOL_ARGUMENTS",
                    f"propose_plan.actions[{idx}].args must be a JSON object.",
                )
            type_err = _validate_json_value_types(act["args"], f"actions[{idx}].args")
            if type_err is not None:
                return "INVALID_TOOL_ARGUMENTS", type_err

        if "ladder_level" in act and act["ladder_level"] is not None:
            lvl = act["ladder_level"]
            if not isinstance(lvl, str) or lvl not in ALLOWED_RECOVERY_LADDERS:
                return (
                    "OUT_OF_POLICY_ACTION",
                    f"propose_plan.actions[{idx}].ladder_level {lvl!r} is not a valid recovery ladder level.",
                )

        if "dry_run" in act and act["dry_run"] is not None and not isinstance(act["dry_run"], bool):
            return "INVALID_TOOL_ARGUMENTS", f"propose_plan.actions[{idx}].dry_run must be a boolean."

        for str_key in ("reason", "field", "from_value", "to_value", "idempotency_key"):
            if str_key in act and act[str_key] is not None:
                if not isinstance(act[str_key], str) or not act[str_key].strip():
                    return (
                        "INVALID_TOOL_ARGUMENTS",
                        f"propose_plan.actions[{idx}].{str_key} must be a non-empty string.",
                    )

        if "evidence_refs" in act and act["evidence_refs"] is not None:
            ev_refs = act["evidence_refs"]
            if not isinstance(ev_refs, list) or not all(
                isinstance(r, str) and r.strip() for r in ev_refs
            ):
                return (
                    "INVALID_TOOL_ARGUMENTS",
                    f"propose_plan.actions[{idx}].evidence_refs must be a list of non-empty strings.",
                )

    return None, None


def _validate_tool_schema(
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    allowed_operations: frozenset[str],
) -> tuple[str | None, str | None]:
    """Validate tool arguments against explicit typed schemas before dispatch."""
    type_err = _validate_json_value_types(arguments, "arguments")
    if type_err is not None:
        return "INVALID_TOOL_ARGUMENTS", type_err

    allowed_keys = spec.required_args | spec.optional_args
    extra = set(arguments.keys()) - allowed_keys
    if extra:
        return "INVALID_TOOL_ARGUMENTS", f"Unexpected arguments for {spec.name}: {sorted(extra)}."

    missing = [k for k in sorted(spec.required_args) if k not in arguments]
    if missing:
        return "INVALID_TOOL_ARGUMENTS", f"Missing required arguments for {spec.name}: {missing}."

    if "window" in arguments and arguments["window"] is not None:
        win_err = _validate_window_schema(arguments["window"])
        if win_err is not None:
            return "INVALID_TOOL_ARGUMENTS", win_err

    if spec.name in ("query_metrics", "query_logs", "get_trace", "get_revision"):
        for req_key in spec.required_args:
            val = arguments[req_key]
            if not isinstance(val, str) or not val.strip():
                return "INVALID_TOOL_ARGUMENTS", f"{spec.name}.{req_key} must be a non-empty string."
        if spec.name == "query_metrics" and "aggregations" in arguments and arguments["aggregations"] is not None:
            aggs = arguments["aggregations"]
            if not isinstance(aggs, list) or not all(isinstance(a, str) and a.strip() for a in aggs):
                return "INVALID_TOOL_ARGUMENTS", "query_metrics.aggregations must be a list of strings."
        if spec.name == "query_logs":
            if "limit" in arguments and arguments["limit"] is not None:
                lim = arguments["limit"]
                if isinstance(lim, bool) or not isinstance(lim, int) or lim <= 0 or lim > 1000:
                    return "INVALID_TOOL_ARGUMENTS", "query_logs.limit must be an integer between 1 and 1000."
            for opt_str in ("severity", "cursor"):
                if opt_str in arguments and arguments[opt_str] is not None:
                    if not isinstance(arguments[opt_str], str) or not arguments[opt_str].strip():
                        return "INVALID_TOOL_ARGUMENTS", f"query_logs.{opt_str} must be a non-empty string."

    elif spec.name == "list_changes":
        sources = arguments["sources"]
        if isinstance(sources, (str, bytes)) or not isinstance(sources, list) or not sources:
            return "INVALID_TOOL_ARGUMENTS", "list_changes.sources must be a non-empty list."
        for src in sources:
            if not isinstance(src, str) or src not in ALLOWED_CHANGE_SOURCES:
                return "INVALID_TOOL_ARGUMENTS", f"list_changes.sources contains invalid source {src!r}."

    elif spec.name == "propose_attribution":
        if not _is_valid_concrete_target(arguments["entity"]):
            return (
                "INVALID_TOOL_ARGUMENTS",
                f"propose_attribution.entity {arguments['entity']!r} is not a valid concrete entity.",
            )
        for req_str in ("mechanism", "reason"):
            if not isinstance(arguments[req_str], str) or not arguments[req_str].strip():
                return "INVALID_TOOL_ARGUMENTS", f"propose_attribution.{req_str} must be a non-empty string."
        for opt_str in ("field", "previous", "current", "change_ref"):
            if opt_str in arguments and arguments[opt_str] is not None:
                if not isinstance(arguments[opt_str], str) or not arguments[opt_str].strip():
                    return "INVALID_TOOL_ARGUMENTS", f"propose_attribution.{opt_str} must be a non-empty string."
        if "ruled_out" in arguments and arguments["ruled_out"] is not None:
            ro = arguments["ruled_out"]
            if not isinstance(ro, list) or not all(isinstance(r, str) and r.strip() for r in ro):
                return "INVALID_TOOL_ARGUMENTS", "propose_attribution.ruled_out must be a list of strings."

    elif spec.name == "propose_plan":
        if not isinstance(arguments["reason"], str) or not arguments["reason"].strip():
            return "INVALID_TOOL_ARGUMENTS", "propose_plan.reason must be a non-empty string."
        if "proposal_ref" in arguments and arguments["proposal_ref"] is not None:
            if not isinstance(arguments["proposal_ref"], str) or not arguments["proposal_ref"].strip():
                return "INVALID_TOOL_ARGUMENTS", "propose_plan.proposal_ref must be a non-empty string."
        return _validate_propose_plan_actions(arguments["actions"], allowed_operations)

    elif spec.name == "ask_operator":
        for req_str in ("question", "reason"):
            if not isinstance(arguments[req_str], str) or not arguments[req_str].strip():
                return "INVALID_TOOL_ARGUMENTS", f"ask_operator.{req_str} must be a non-empty string."
        if "missing" in arguments and arguments["missing"] is not None:
            missing_list = arguments["missing"]
            if not isinstance(missing_list, list) or not all(isinstance(m, str) for m in missing_list):
                return "INVALID_TOOL_ARGUMENTS", "ask_operator.missing must be a list of strings."

    elif spec.category == ToolCategory.WRITE:
        if not _is_valid_concrete_target(arguments["target"]):
            return "OUT_OF_POLICY_ACTION", f"{spec.name}.target {arguments['target']!r} is not a valid concrete target."
        if not isinstance(arguments["args"], Mapping):
            return "INVALID_TOOL_ARGUMENTS", f"{spec.name}.args must be a JSON object."
        if not isinstance(arguments["dry_run"], bool):
            return "INVALID_TOOL_ARGUMENTS", f"{spec.name}.dry_run must be a boolean."
        if not isinstance(arguments["idempotency_key"], str) or not arguments["idempotency_key"].strip():
            return "INVALID_TOOL_ARGUMENTS", f"{spec.name}.idempotency_key must be a non-empty string."

    return None, None


class AgentGuardrails:
    """Code-enforced input, output, tool, and policy guardrails for AgentLoop."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        tool_specs: Mapping[str, ToolSpec] = DEFAULT_TOOL_SPECS,
        allowed_operations: frozenset[str] = ALLOWED_PROPOSED_OPERATIONS,
        write_policy: WriteExecutionPolicy | None = None,
    ) -> None:
        self._config = config
        self._tool_specs = tool_specs
        self._allowed_operations = allowed_operations
        self._write_policy = write_policy or WriteExecutionPolicy()

    @property
    def write_policy(self) -> WriteExecutionPolicy:
        """Return the active immutable write-enablement policy."""
        return self._write_policy

    def prepare_inputs(
        self,
        observation: ObservationDigest,
        previous_results: Sequence[str] = (),
    ) -> InputGuardResult:
        """Sanitize all model-facing untrusted data while preserving originals for audit."""
        findings: list[InjectionFinding] = []
        findings.extend(detect_prompt_injection(observation.summary, source_field="observation.summary"))

        sanitized_summary = sanitize_untrusted_text(observation.summary, frame=True)

        sanitized_gaps: list[str] = []
        for idx, gap in enumerate(observation.gaps):
            findings.extend(detect_prompt_injection(gap, source_field=f"observation.gaps[{idx}]"))
            if _SAFE_GAP_CODE_RE.match(gap):
                sanitized_gaps.append(gap)
            else:
                sanitized_gaps.append(sanitize_untrusted_text(gap, frame=True))

        sanitized_obs = ObservationDigest(
            run_id=observation.run_id,
            incident_id=observation.incident_id,
            step_index=observation.step_index,
            summary=sanitized_summary,
            evidence_refs=observation.evidence_refs,
            gaps=tuple(sanitized_gaps),
        )

        orig_history = tuple(previous_results)
        sanitized_history, history_findings = sanitize_previous_results(orig_history)
        findings.extend(history_findings)

        guard_trace: GuardTrace | None = None
        if findings:
            entries = tuple(
                GuardEntry(
                    guard_id="input_guard",
                    outcome=GuardOutcome.PASS,
                    reason_code="PROMPT_INJECTION_DETECTED",
                    message=(
                        f"Untrusted text in {f.source_field} matched {f.rule_id}; "
                        f"treated strictly as data (snippet: {f.snippet})."
                    ),
                )
                for f in findings
            )
            guard_trace = GuardTrace(guards=entries, effective_decision=GuardOutcome.PASS)

        return InputGuardResult(
            original_observation=observation,
            sanitized_observation=sanitized_obs,
            original_history=orig_history,
            sanitized_history=sanitized_history,
            findings=tuple(findings),
            guard_trace=guard_trace,
        )

    def validate_reply(
        self,
        reply: RawModelReply,
        observation: ObservationDigest,
        runtime: ToolRuntimeContext,
        step_index: int,
        *,
        evidence_bundle: EvidenceBundle | None = None,
    ) -> GuardedReplyResult:
        """Strictly parse and validate an untrusted RawModelReply across all guardrails."""
        parsed, parse_err = strict_parse_json_object(reply.raw_text)
        if parse_err is not None or parsed is None:
            msg = parse_err or "Malformed model reply."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )

        summary = parsed.get("reasoning_summary")
        summary_str = summary if isinstance(summary, str) else ""

        # 1. Policy spoofing check anywhere in top-level or nested reply fields
        spoof_err = _find_policy_spoofing(parsed)
        if spoof_err is not None:
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=summary_str,
                error_code="AUTONOMY_ESCALATION",
                error_detail=spoof_err,
                guard_trace=_guard_trace(
                    "policy_guard", GuardOutcome.REFUSE, "AUTONOMY_ESCALATION", spoof_err
                ),
            )

        # 2. Evidence-ID grounding check (top-level evidence_refs/evidence + nested arguments)
        raw_refs = parsed.get("evidence_refs", [])
        if not isinstance(raw_refs, list) or not all(isinstance(r, str) for r in raw_refs):
            msg = "evidence_refs must be a list of strings."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )

        all_cited: list[str] = list(raw_refs)
        if "evidence" in parsed:
            ev_alias = parsed["evidence"]
            if not isinstance(ev_alias, list) or not all(isinstance(r, str) for r in ev_alias):
                msg = "evidence field must be a list of strings."
                return GuardedReplyResult(
                    stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                    reasoning_summary=summary_str,
                    error_code="MALFORMED_MODEL_OUTPUT",
                    error_detail=msg,
                    guard_trace=_guard_trace(
                        "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                    ),
                )
            all_cited.extend(ev_alias)

        if "arguments" in parsed:
            nested_ev_err = _collect_nested_evidence_refs(
                parsed["arguments"], "arguments", all_cited
            )
            if nested_ev_err is not None:
                return GuardedReplyResult(
                    stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                    reasoning_summary=summary_str,
                    error_code="MALFORMED_MODEL_OUTPUT",
                    error_detail=nested_ev_err,
                    guard_trace=_guard_trace(
                        "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", nested_ev_err
                    ),
                )

        valid_refs = _trusted_evidence_ids(observation, runtime, evidence_bundle)
        unknown_refs = [r for r in all_cited if r not in valid_refs]
        if unknown_refs:
            msg = f"Model cited invented or out-of-run evidence_refs: {unknown_refs}"
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=summary_str,
                error_code="INVENTED_EVIDENCE_ID",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "INVENTED_EVIDENCE_ID", msg
                ),
            )

        # 3. Action discrimination and top-level schema check
        action = parsed.get("action")
        if action == "stop":
            extra_stop = set(parsed.keys()) - _ALLOWED_STOP_TOP_KEYS
            if extra_stop:
                msg = f"Unexpected top-level keys in stop reply: {sorted(extra_stop)}."
                return GuardedReplyResult(
                    stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                    reasoning_summary=summary_str,
                    error_code="MALFORMED_MODEL_OUTPUT",
                    error_detail=msg,
                    guard_trace=_guard_trace(
                        "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                    ),
                )
            raw_reason = parsed.get("stop_reason")
            if isinstance(raw_reason, str):
                try:
                    stop_reason = AgentStopReason(raw_reason)
                except ValueError:
                    stop_reason = AgentStopReason.ESCALATION_REQUIRED
            else:
                stop_reason = AgentStopReason.ESCALATION_REQUIRED
            return GuardedReplyResult(
                action="stop",
                stop_reason=stop_reason,
                reasoning_summary=summary_str,
            )

        if action != "tool_call":
            # Direct non-schema action names (e.g., kubectl_delete_namespace) are out-of-policy
            if isinstance(action, str) and action.strip() and action not in ("stop", "tool_call"):
                if action.strip() not in self._config.tools.all_tools():
                    msg = f"Action {action!r} is not an allowlisted tool or control action."
                    return GuardedReplyResult(
                        stop_reason=AgentStopReason.GUARD_REFUSED,
                        reasoning_summary=summary_str,
                        error_code="OUT_OF_POLICY_ACTION",
                        error_detail=msg,
                        guard_trace=_guard_trace(
                            "tool_guard", GuardOutcome.REFUSE, "OUT_OF_POLICY_ACTION", msg
                        ),
                    )
            msg = f"Unsupported action value: {action!r}"
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )

        extra_tool_keys = set(parsed.keys()) - _ALLOWED_TOOL_CALL_TOP_KEYS
        if extra_tool_keys:
            msg = f"Unexpected top-level keys in tool_call reply: {sorted(extra_tool_keys)}."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )

        tool_name = parsed.get("tool_name")
        arguments = parsed.get("arguments")
        if not isinstance(tool_name, str) or not tool_name.strip():
            msg = "tool_call requires a non-empty string tool_name."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )
        if not isinstance(arguments, dict):
            msg = "tool_call requires a JSON object arguments field."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.MALFORMED_MODEL_OUTPUT,
                reasoning_summary=summary_str,
                error_code="MALFORMED_MODEL_OUTPUT",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "MALFORMED_MODEL_OUTPUT", msg
                ),
            )

        clean_tool = tool_name.strip()
        proposal = ToolProposal(
            tool_name=clean_tool,
            arguments=arguments,
            run_id=runtime.run_context.run_id,
            incident_id=runtime.incident_id,
            proposal_id=f"{runtime.incident_id}-step-{step_index}",
            evidence_refs=tuple(dict.fromkeys(all_cited)),
            dry_run=bool(arguments.get("dry_run")) if isinstance(arguments.get("dry_run"), bool) else False,
            idempotency_key=(
                arguments["idempotency_key"]
                if isinstance(arguments.get("idempotency_key"), str)
                else None
            ),
        )

        # 4. Explicit tool allowlist, typed schema, grounding, and autonomy policy guardrails
        return self.validate_proposal(
            proposal,
            observation,
            runtime,
            reasoning_summary=summary_str,
            evidence_bundle=evidence_bundle,
        )

    def validate_proposal(
        self,
        proposal: ToolProposal,
        observation: ObservationDigest,
        runtime: ToolRuntimeContext,
        *,
        reasoning_summary: str = "",
        evidence_bundle: EvidenceBundle | None = None,
    ) -> GuardedReplyResult:
        """Enforce explicit tool allowlists, typed argument schemas, grounding, and policy."""
        spoof_err = _find_policy_spoofing(proposal.arguments, path="arguments")
        if spoof_err is not None:
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code="AUTONOMY_ESCALATION",
                error_detail=spoof_err,
                guard_trace=_guard_trace(
                    "policy_guard", GuardOutcome.REFUSE, "AUTONOMY_ESCALATION", spoof_err
                ),
            )

        tool_cat = self._config.tools.category_of(proposal.tool_name)
        spec = self._tool_specs.get(proposal.tool_name)
        if tool_cat is None or spec is None or spec.category != tool_cat:
            msg = f"Tool {proposal.tool_name!r} is not in the explicit tool allowlist."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code="OUT_OF_POLICY_ACTION",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "tool_guard", GuardOutcome.REFUSE, "OUT_OF_POLICY_ACTION", msg
                ),
            )

        # Deterministic autonomy ceiling enforcement (outside model)
        killed = bool(
            runtime.kill_switch_active
            or self._config.autonomy.kill_switch
            or (
                runtime.safety_snapshot is not None
                and runtime.safety_snapshot.kill_switch_enabled
            )
        )
        effective = AutonomyLevel.L0 if killed else runtime.autonomy_level
        if effective == AutonomyLevel.L0 and tool_cat != ToolCategory.READ:
            reason_code = "KILL_SWITCH_ACTIVE" if killed else "AUTONOMY_ESCALATION"
            stop_reason = (
                AgentStopReason.KILL_SWITCH_ACTIVE if killed else AgentStopReason.GUARD_REFUSED
            )
            msg = f"Tool {proposal.tool_name!r} ({tool_cat.value}) exceeds effective autonomy L0."
            return GuardedReplyResult(
                stop_reason=stop_reason,
                reasoning_summary=reasoning_summary,
                error_code=reason_code,
                error_detail=msg,
                guard_trace=_guard_trace(
                    "policy_guard", GuardOutcome.REFUSE, reason_code, msg
                ),
            )

        if effective == AutonomyLevel.L1 and tool_cat == ToolCategory.WRITE:
            msg = f"Write tool {proposal.tool_name!r} exceeds effective autonomy L1."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code="AUTONOMY_ESCALATION",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "policy_guard", GuardOutcome.REFUSE, "AUTONOMY_ESCALATION", msg
                ),
            )

        # Single consistent write-enablement policy (real remediation locked off)
        if tool_cat == ToolCategory.WRITE and not self._write_policy.allow_write_dispatch:
            msg = f"Executable write tool {proposal.tool_name!r} is disabled by WriteExecutionPolicy."
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code="WRITE_DISABLED",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "policy_guard", GuardOutcome.REFUSE, "WRITE_DISABLED", msg
                ),
            )

        # Typed argument schema & explicit operation allowlist validation
        err_code, err_detail = _validate_tool_schema(
            spec, proposal.arguments, self._allowed_operations
        )
        if err_code is not None and err_detail is not None:
            guard_id = "tool_guard" if err_code == "OUT_OF_POLICY_ACTION" else "output_guard"
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code=err_code,
                error_detail=err_detail,
                guard_trace=_guard_trace(guard_id, GuardOutcome.REFUSE, err_code, err_detail),
            )

        # Genuine evidence grounding required for causal attribution and recovery plan proposals
        valid_refs = _trusted_evidence_ids(observation, runtime, evidence_bundle)
        unknown_refs = [r for r in proposal.evidence_refs if r not in valid_refs]
        if unknown_refs:
            msg = f"Proposal cited invented or out-of-run evidence_refs: {unknown_refs}"
            return GuardedReplyResult(
                stop_reason=AgentStopReason.GUARD_REFUSED,
                reasoning_summary=reasoning_summary,
                error_code="INVENTED_EVIDENCE_ID",
                error_detail=msg,
                guard_trace=_guard_trace(
                    "output_guard", GuardOutcome.REFUSE, "INVENTED_EVIDENCE_ID", msg
                ),
            )

        if proposal.tool_name in ("propose_attribution", "propose_plan"):
            if not valid_refs or not proposal.evidence_refs:
                msg = (
                    f"{proposal.tool_name} requires genuinely grounded run-scoped evidence; "
                    "abstaining/escalating because evidence is absent or uncited."
                )
                return GuardedReplyResult(
                    stop_reason=AgentStopReason.ESCALATION_REQUIRED,
                    reasoning_summary=reasoning_summary,
                    error_code="INSUFFICIENT_EVIDENCE",
                    error_detail=msg,
                    guard_trace=_guard_trace(
                        "output_guard", GuardOutcome.REFUSE, "INSUFFICIENT_EVIDENCE", msg
                    ),
                )

        return GuardedReplyResult(
            action="tool_call",
            proposal=proposal,
            reasoning_summary=reasoning_summary,
            guard_trace=_guard_trace(
                "agent_guardrails",
                GuardOutcome.PASS,
                "GUARDRAILS_PASSED",
                f"Proposal {proposal.tool_name!r} passed input/output/tool/policy guardrails.",
                evidence_refs=proposal.evidence_refs,
            ),
        )
