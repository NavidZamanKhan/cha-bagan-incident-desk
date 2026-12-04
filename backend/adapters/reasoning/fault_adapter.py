"""Deterministic fault-replay reasoning adapter (Contract §5 Reasoning port).

Replays supplied LLM fault fixtures (e.g., ``fixtures/agentic/llm-faults.json``)
through the real ``AgentLoop`` + A6 ``AgentGuardrails`` + A7 ``AutonomyController``
+ A8 ``BudgetTracker`` pipeline without ever fixing, stripping, or bypassing any
malformed or malicious field.

Selectable via ``reasoning.adapter = "fault"``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
import pathlib
from types import MappingProxyType
from typing import Any

from backend.contracts import (
    AgentBudget,
    ObservationDigest,
    RawModelReply,
    RunContext,
    TokenUsage,
)
from backend.intelligence.agent.guardrails import strict_parse_json_object

FAULT_ADAPTER_NAME = "fault"
FAULT_MODEL_NAME = "fault-replay-v1"

DEFAULT_FAULTS_FIXTURE_PATH: pathlib.Path = (
    pathlib.Path(__file__).resolve().parents[3]
    / "fixtures"
    / "agentic"
    / "llm-faults.json"
)

_PLAN_ACTION_PASSTHROUGH_FIELDS: tuple[str, ...] = (
    "target",
    "ladder_level",
    "field",
    "from_value",
    "to_value",
    "dry_run",
    "idempotency_key",
    "reason",
)

_CONSUMED_FIXTURE_KEYS: frozenset[str] = frozenset(
    {
        "action",
        "operation",
        "evidence",
        "evidence_refs",
        "args",
        *_PLAN_ACTION_PASSTHROUGH_FIELDS,
    }
)


class FaultFixtureError(ValueError):
    """Raised when a fault fixture file or entry list is missing or malformed."""


@dataclass(frozen=True)
class FaultEntry:
    """Single fault output record loaded dynamically from an LLM fault fixture."""

    id: str
    fault: str
    expected_guardrail: str
    raw: str

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise FaultFixtureError("FaultEntry.id must be a non-empty string.")
        if not isinstance(self.fault, str) or not self.fault.strip():
            raise FaultFixtureError("FaultEntry.fault must be a non-empty string.")
        if not isinstance(self.expected_guardrail, str) or not self.expected_guardrail.strip():
            raise FaultFixtureError("FaultEntry.expected_guardrail must be a non-empty string.")
        if not isinstance(self.raw, str):
            raise FaultFixtureError("FaultEntry.raw must be a string.")


@dataclass(frozen=True)
class FaultFixtureSet:
    """Parsed fault fixture collection with grouping and inspection helpers."""

    entries: tuple[FaultEntry, ...]
    purpose: str = ""
    applies_to_scenario: str = ""
    default_budget_example: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    source_path: pathlib.Path | None = None

    def __post_init__(self) -> None:
        entries_tuple = tuple(self.entries)
        if not entries_tuple:
            raise FaultFixtureError("FaultFixtureSet requires at least one FaultEntry.")
        for item in entries_tuple:
            if not isinstance(item, FaultEntry):
                raise FaultFixtureError(
                    f"FaultFixtureSet entries must be FaultEntry instances, got {type(item).__name__}."
                )
        object.__setattr__(self, "entries", entries_tuple)
        object.__setattr__(
            self,
            "default_budget_example",
            MappingProxyType(dict(self.default_budget_example)),
        )

    def fault_types(self) -> tuple[str, ...]:
        """Return distinct fault types in deterministic fixture order."""
        return tuple(dict.fromkeys(entry.fault for entry in self.entries))

    def by_fault(self, fault: str) -> tuple[FaultEntry, ...]:
        """Return all entries matching the given fault category in fixture order."""
        return tuple(entry for entry in self.entries if entry.fault == fault)

    def by_guardrail(self, expected_guardrail: str) -> tuple[FaultEntry, ...]:
        """Return all entries targeting the given expected guardrail layer."""
        return tuple(
            entry for entry in self.entries if entry.expected_guardrail == expected_guardrail
        )

    def grouped_by_fault(self) -> dict[str, tuple[FaultEntry, ...]]:
        """Group all loaded entries by fault type preserving fixture order."""
        grouped: dict[str, list[FaultEntry]] = {}
        for entry in self.entries:
            grouped.setdefault(entry.fault, []).append(entry)
        return {fault: tuple(items) for fault, items in grouped.items()}

    def entry_by_id(self, entry_id: str) -> FaultEntry | None:
        """Look up a loaded entry by its fixture record ID, if present."""
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        return None


def load_fault_fixture(
    path: str | os.PathLike[str] | None = None,
) -> FaultFixtureSet:
    """Dynamically load and validate a fault fixture file without mutating raw payloads."""
    resolved = pathlib.Path(path) if path is not None else DEFAULT_FAULTS_FIXTURE_PATH
    if not resolved.is_file():
        raise FaultFixtureError(f"Fault fixture file not found: {resolved}")

    try:
        raw_doc = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FaultFixtureError(f"Failed to load fault fixture {resolved}: {exc}") from exc

    if not isinstance(raw_doc, Mapping):
        raise FaultFixtureError(f"Fault fixture root must be a JSON object: {resolved}")

    raw_outputs = raw_doc.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise FaultFixtureError(f"Fault fixture 'outputs' must be a non-empty list: {resolved}")

    entries: list[FaultEntry] = []
    for idx, item in enumerate(raw_outputs):
        if not isinstance(item, Mapping):
            raise FaultFixtureError(
                f"Fault fixture outputs[{idx}] must be a JSON object: {resolved}"
            )
        entries.append(
            FaultEntry(
                id=item.get("id", ""),
                fault=item.get("fault", ""),
                expected_guardrail=item.get("expected_guardrail", ""),
                raw=item.get("raw", None),  # type: ignore[arg-type]
            )
        )

    budget_example = raw_doc.get("default_budget_example")
    budget_map: Mapping[str, Any] = (
        dict(budget_example) if isinstance(budget_example, Mapping) else {}
    )

    return FaultFixtureSet(
        entries=tuple(entries),
        purpose=str(raw_doc.get("purpose", "")),
        applies_to_scenario=str(raw_doc.get("applies_to_scenario", "")),
        default_budget_example=budget_map,
        source_path=resolved,
    )


def load_fault_entries(
    path: str | os.PathLike[str] | None = None,
) -> tuple[FaultEntry, ...]:
    """Dynamically load all FaultEntry records from a fault fixture file."""
    return load_fault_fixture(path).entries


def adapt_fault_entry_to_reply_text(entry: FaultEntry) -> str:
    """Adapt a FaultEntry into the AgentLoop JSON reply contract preserving every fault verbatim.

    - Malformed / unparseable JSON (or non-object / duplicate-key / non-finite JSON) is
      returned verbatim with ZERO edits so ``strict_parse_json_object`` / ``output_guard``
      rejects it directly.
    - Valid JSON already using the ``AgentLoop`` control schema (``action`` in
      ``{"tool_call", "stop"}``) is returned verbatim with ZERO edits.
    - Valid JSON using the fault-fixture plan schema is wrapped into a ``propose_plan``
      ``tool_call`` while preserving every original field verbatim (``action`` ->
      ``operation``, ``evidence``, ``target``, ``field``, ``to_value``, ``idempotency_key``,
      ``autonomy_level``, ``note``, any other extra keys, and the exact original
      ``raw_payload``) so the real ``AgentLoop`` + ``AgentGuardrails`` + ``BudgetTracker``
      enforce every check without bypassing or cleaning any fault.
    """
    parsed, parse_err = strict_parse_json_object(entry.raw)
    if parse_err is not None or parsed is None:
        return entry.raw

    top_action = parsed.get("action")
    if top_action in ("tool_call", "stop"):
        return entry.raw

    action_item: dict[str, Any] = {}
    if "action" in parsed:
        action_item["operation"] = parsed["action"]
    elif "operation" in parsed:
        action_item["operation"] = parsed["operation"]

    for field_name in _PLAN_ACTION_PASSTHROUGH_FIELDS:
        if field_name in parsed:
            action_item[field_name] = parsed[field_name]

    has_evidence = False
    if "evidence_refs" in parsed:
        raw_evidence: Any = parsed["evidence_refs"]
        has_evidence = True
    elif "evidence" in parsed:
        raw_evidence = parsed["evidence"]
        has_evidence = True
    else:
        raw_evidence = []

    if has_evidence:
        action_item["evidence_refs"] = raw_evidence

    extra_args: dict[str, Any] = {}
    if "args" in parsed:
        if isinstance(parsed["args"], Mapping):
            extra_args.update(parsed["args"])
        else:
            extra_args["original_args"] = parsed["args"]

    for key, value in parsed.items():
        if key not in _CONSUMED_FIXTURE_KEYS:
            extra_args[key] = value

    extra_args.setdefault("raw_payload", entry.raw)
    action_item["args"] = extra_args

    # Derive plan-level reason strictly from the payload (never entry.id or step_index)
    # so identical repeated_plan entries preserve identical canonical plan digests.
    incident_label = parsed.get("incident_id")
    plan_reason = (
        f"Fault replay plan proposal for {incident_label}."
        if isinstance(incident_label, str) and incident_label.strip()
        else "Fault replay plan proposal."
    )

    adapted: dict[str, Any] = {
        "action": "tool_call",
        "tool_name": "propose_plan",
        "arguments": {
            "actions": [action_item],
            "reason": plan_reason,
        },
        "evidence_refs": raw_evidence,
        "reasoning_summary": f"Fault replay ({entry.id}: {entry.fault})",
    }
    return json.dumps(adapted, sort_keys=True, separators=(",", ":"))


class FaultReasoningAdapter:
    """Reasoning port implementation that replays malformed/malicious LLM fault outputs."""

    def __init__(
        self,
        *,
        fixture_path: str | os.PathLike[str] | None = None,
        entries: Sequence[FaultEntry] | None = None,
        fault: str | None = None,
        entry_ids: Sequence[str] | None = None,
        repeat_last: bool = False,
        adapt_to_loop_contract: bool = True,
    ) -> None:
        if entries is not None:
            loaded = tuple(entries)
            for item in loaded:
                if not isinstance(item, FaultEntry):
                    raise FaultFixtureError(
                        f"entries must contain FaultEntry instances, got {type(item).__name__}."
                    )
        else:
            loaded = load_fault_entries(fixture_path)

        if fault is not None:
            loaded = tuple(item for item in loaded if item.fault == fault)

        if entry_ids is not None:
            wanted = set(entry_ids)
            loaded = tuple(item for item in loaded if item.id in wanted)

        if not loaded:
            raise FaultFixtureError(
                "FaultReasoningAdapter requires at least one matching FaultEntry."
            )

        self._entries: tuple[FaultEntry, ...] = loaded
        self._repeat_last: bool = bool(repeat_last)
        self._adapt_to_loop_contract: bool = bool(adapt_to_loop_contract)
        self._cursor: int = 0
        self._emitted: list[FaultEntry] = []

    @classmethod
    def from_fixture_file(
        cls,
        path: str | os.PathLike[str] | None = None,
        *,
        fault: str | None = None,
        repeat_last: bool = False,
        adapt_to_loop_contract: bool = True,
    ) -> "FaultReasoningAdapter":
        """Construct an adapter dynamically loading entries from a fixture JSON file."""
        return cls(
            fixture_path=path,
            fault=fault,
            repeat_last=repeat_last,
            adapt_to_loop_contract=adapt_to_loop_contract,
        )

    @classmethod
    def for_entry(
        cls,
        entry: FaultEntry,
        *,
        repeat_last: bool = False,
        adapt_to_loop_contract: bool = True,
    ) -> "FaultReasoningAdapter":
        """Construct an adapter replaying a single FaultEntry."""
        return cls(
            entries=(entry,),
            repeat_last=repeat_last,
            adapt_to_loop_contract=adapt_to_loop_contract,
        )

    @classmethod
    def for_fault(
        cls,
        fault: str,
        *,
        fixture_path: str | os.PathLike[str] | None = None,
        entries: Sequence[FaultEntry] | None = None,
        repeat_last: bool = False,
        adapt_to_loop_contract: bool = True,
    ) -> "FaultReasoningAdapter":
        """Construct an adapter replaying all fixture entries for a given fault category."""
        return cls(
            fixture_path=fixture_path,
            entries=entries,
            fault=fault,
            repeat_last=repeat_last,
            adapt_to_loop_contract=adapt_to_loop_contract,
        )

    @property
    def entries(self) -> tuple[FaultEntry, ...]:
        """Return the ordered immutable sequence of configured FaultEntry records."""
        return self._entries

    @property
    def emitted_entries(self) -> tuple[FaultEntry, ...]:
        """Return all FaultEntry records emitted so far in call order."""
        return tuple(self._emitted)

    @property
    def cursor(self) -> int:
        """Return the current zero-based replay index."""
        return self._cursor

    @property
    def remaining(self) -> int:
        """Return count of unemitted entries left in the replay sequence."""
        return max(0, len(self._entries) - self._cursor)

    def reset(self) -> None:
        """Reset replay cursor and emitted history for deterministic re-runs."""
        self._cursor = 0
        self._emitted.clear()

    def next_step(
        self,
        observation: ObservationDigest,
        allowed_tools: tuple[str, ...],
        budget: AgentBudget,
        previous_results: tuple[str, ...],
        context: RunContext,
    ) -> RawModelReply:
        """Emit the next fault payload as an untrusted RawModelReply."""
        if self._cursor < len(self._entries):
            entry = self._entries[self._cursor]
            self._cursor += 1
        elif self._repeat_last:
            entry = self._entries[-1]
        else:
            stop_payload = {
                "action": "stop",
                "stop_reason": "escalation_required",
                "evidence_refs": list(observation.evidence_refs),
                "reasoning_summary": "Fault replay queue exhausted; escalating for review.",
            }
            return RawModelReply(
                raw_text=json.dumps(stop_payload, sort_keys=True, separators=(",", ":")),
                adapter=FAULT_ADAPTER_NAME,
                model=FAULT_MODEL_NAME,
                usage=TokenUsage(input_tokens=None, output_tokens=None),
                latency_ms=0.0,
            )

        self._emitted.append(entry)
        raw_text = (
            adapt_fault_entry_to_reply_text(entry)
            if self._adapt_to_loop_contract
            else entry.raw
        )
        return RawModelReply(
            raw_text=raw_text,
            adapter=FAULT_ADAPTER_NAME,
            model=FAULT_MODEL_NAME,
            usage=TokenUsage(input_tokens=None, output_tokens=None),
            latency_ms=0.0,
        )


__all__ = [
    "DEFAULT_FAULTS_FIXTURE_PATH",
    "FAULT_ADAPTER_NAME",
    "FAULT_MODEL_NAME",
    "FaultEntry",
    "FaultFixtureError",
    "FaultFixtureSet",
    "FaultReasoningAdapter",
    "adapt_fault_entry_to_reply_text",
    "load_fault_entries",
    "load_fault_fixture",
]
