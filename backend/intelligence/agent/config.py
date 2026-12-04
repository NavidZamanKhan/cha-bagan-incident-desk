"""Fail-closed Mapping-based agent configuration (pure stdlib + backend.contracts)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from backend.contracts import AgentBudget, AutonomyLevel
from backend.intelligence.agent.models import ToolCategory

VALID_REASONING_ADAPTERS: frozenset[str] = frozenset({"rules", "llm", "fault"})


class AgentConfigError(ValueError):
    """Raised when agent configuration is malformed, conflicting, or unsafe."""


@dataclass(frozen=True)
class LlmSettings:
    """Configuration for external or local LLM reasoning adapter."""

    provider: str = "ollama"
    model: str = ""
    endpoint: str = "http://localhost:11434"
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise AgentConfigError("reasoning.llm.provider must be a non-empty string.")
        if not isinstance(self.model, str):
            raise AgentConfigError("reasoning.llm.model must be a string.")
        if not isinstance(self.endpoint, str) or not self.endpoint.strip():
            raise AgentConfigError("reasoning.llm.endpoint must be a non-empty string.")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or self.timeout_seconds <= 0
        ):
            raise AgentConfigError("reasoning.llm.timeout_seconds must be > 0.")


@dataclass(frozen=True)
class ReasoningSettings:
    """Reasoning adapter selection and LLM endpoint settings."""

    adapter: str = "rules"
    llm: LlmSettings = field(default_factory=LlmSettings)

    def __post_init__(self) -> None:
        if self.adapter not in VALID_REASONING_ADAPTERS:
            raise AgentConfigError(
                f"Unsupported reasoning.adapter {self.adapter!r}; expected one of {sorted(VALID_REASONING_ADAPTERS)}."
            )


@dataclass(frozen=True)
class AutonomyPolicy:
    """Fail-closed autonomy policy: unknown/untrusted actions always resolve to L0."""

    default: AutonomyLevel = AutonomyLevel.L0
    per_action: Mapping[str, AutonomyLevel] = field(default_factory=lambda: MappingProxyType({}))
    kill_switch: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kill_switch, bool):
            raise AgentConfigError("autonomy.kill_switch must be a boolean.")
        if not isinstance(self.default, AutonomyLevel):
            raise AgentConfigError("autonomy.default must be an AutonomyLevel.")
        if not isinstance(self.per_action, Mapping):
            raise AgentConfigError("autonomy.per_action must be a mapping.")

        validated: dict[str, AutonomyLevel] = {}
        for action_name, level in self.per_action.items():
            if not isinstance(action_name, str) or not action_name.strip():
                raise AgentConfigError("autonomy.per_action keys must be non-empty strings.")
            if not isinstance(level, AutonomyLevel):
                raise AgentConfigError(f"autonomy.per_action[{action_name!r}] must be an AutonomyLevel.")
            validated[action_name.strip()] = level

        object.__setattr__(self, "per_action", MappingProxyType(validated))

    def effective_level(
        self,
        action: str | None,
        *,
        global_kill_switch: bool = False,
    ) -> AutonomyLevel:
        """Return L0 if kill switch is active or action is unknown/untrusted."""
        if global_kill_switch or self.kill_switch:
            return AutonomyLevel.L0
        if not isinstance(action, str):
            return AutonomyLevel.L0
        key = action.strip()
        if not key or key not in self.per_action:
            return AutonomyLevel.L0
        return self.per_action[key]


def _normalize_tool_set(names: Iterable[str], category_name: str) -> frozenset[str]:
    result: set[str] = set()
    for item in names:
        if not isinstance(item, str) or not item.strip():
            raise AgentConfigError(f"tools.{category_name} entries must be non-empty strings.")
        result.add(item.strip())
    return frozenset(result)


@dataclass(frozen=True)
class ToolAllowlist:
    """Disjoint tool allowlists by category; unlisted tools are refused."""

    read: frozenset[str] = frozenset()
    propose: frozenset[str] = frozenset()
    write: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        read_set = _normalize_tool_set(self.read, "read")
        propose_set = _normalize_tool_set(self.propose, "propose")
        write_set = _normalize_tool_set(self.write, "write")

        conflicts = (read_set & propose_set) | (read_set & write_set) | (propose_set & write_set)
        if conflicts:
            raise AgentConfigError(
                f"Conflicting tool classifications across categories: {sorted(conflicts)}."
            )

        object.__setattr__(self, "read", read_set)
        object.__setattr__(self, "propose", propose_set)
        object.__setattr__(self, "write", write_set)

    def category_of(self, tool_name: str | None) -> ToolCategory | None:
        """Return ToolCategory for an allowlisted tool, or None if unlisted."""
        if not isinstance(tool_name, str):
            return None
        key = tool_name.strip()
        if not key:
            return None
        if key in self.read:
            return ToolCategory.READ
        if key in self.propose:
            return ToolCategory.PROPOSE
        if key in self.write:
            return ToolCategory.WRITE
        return None

    def is_allowed(self, tool_name: str | None) -> bool:
        """Return True only if tool_name is explicitly allowlisted."""
        return self.category_of(tool_name) is not None

    def all_tools(self) -> tuple[str, ...]:
        """Return all allowlisted tool names in deterministic sorted order."""
        return tuple(sorted(self.read | self.propose | self.write))


@dataclass(frozen=True)
class ApprovalPolicy:
    """Human approval timeout policy (never auto-approve)."""

    timeout_minutes: int = 10
    on_timeout: str = "escalate"

    def __post_init__(self) -> None:
        if (
            isinstance(self.timeout_minutes, bool)
            or not isinstance(self.timeout_minutes, int)
            or self.timeout_minutes <= 0
        ):
            raise AgentConfigError("approvals.timeout_minutes must be a positive integer.")
        if self.on_timeout != "escalate":
            raise AgentConfigError(
                f"Unsafe approvals.on_timeout {self.on_timeout!r}; only 'escalate' is permitted."
            )


@dataclass(frozen=True)
class AgentConfig:
    """Validated, immutable agent configuration."""

    reasoning: ReasoningSettings
    autonomy: AutonomyPolicy
    tools: ToolAllowlist
    budgets: AgentBudget
    approvals: ApprovalPolicy

    def __post_init__(self) -> None:
        b = self.budgets
        if (
            b.max_agent_steps <= 0
            or b.max_tool_calls <= 0
            or b.max_tokens <= 0
            or b.max_wall_clock_seconds <= 0
            or b.max_identical_plans <= 0
            or b.max_actions_per_hour <= 0
        ):
            raise AgentConfigError("All AgentBudget limits must be strictly positive (> 0).")


def default_fail_closed_config() -> AgentConfig:
    """Return a conservative fail-closed baseline AgentConfig."""
    return AgentConfig(
        reasoning=ReasoningSettings(adapter="rules", llm=LlmSettings()),
        autonomy=AutonomyPolicy(
            default=AutonomyLevel.L0,
            per_action=MappingProxyType({}),
            kill_switch=False,
        ),
        tools=ToolAllowlist(),
        budgets=AgentBudget(
            max_agent_steps=12,
            max_tool_calls=30,
            max_tokens=60000,
            max_wall_clock_seconds=300.0,
            max_identical_plans=2,
            max_actions_per_hour=3,
        ),
        approvals=ApprovalPolicy(timeout_minutes=10, on_timeout="escalate"),
    )


def _require_mapping(value: Any, section: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise AgentConfigError(f"Configuration section {section!r} must be a mapping.")
    return value


def _parse_autonomy_level(raw_level: Any, field_name: str) -> AutonomyLevel:
    if isinstance(raw_level, AutonomyLevel):
        return raw_level
    if not isinstance(raw_level, str):
        raise AgentConfigError(f"{field_name} must be a valid AutonomyLevel (L0–L3).")
    try:
        return AutonomyLevel(raw_level.strip())
    except ValueError as exc:
        raise AgentConfigError(f"Invalid {field_name} {raw_level!r}; expected L0, L1, L2, or L3.") from exc


def _parse_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise AgentConfigError(f"{field_name} must be a positive integer.")
    return value


def _parse_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise AgentConfigError(f"{field_name} must be a positive number.")
    return float(value)


def _parse_tool_list(raw_list: Any, field_name: str) -> frozenset[str]:
    if raw_list is None:
        return frozenset()
    if isinstance(raw_list, (str, bytes)) or not isinstance(raw_list, Iterable):
        raise AgentConfigError(f"{field_name} must be a list of tool names.")
    items: list[str] = []
    for entry in raw_list:
        if not isinstance(entry, str) or not entry.strip():
            raise AgentConfigError(f"{field_name} entries must be non-empty strings.")
        items.append(entry.strip())
    return frozenset(items)


def load_agent_config(raw: Mapping[str, Any]) -> AgentConfig:
    """Load and validate AgentConfig from a pre-parsed Mapping with fail-closed defaults."""
    if not isinstance(raw, Mapping):
        raise AgentConfigError("Agent configuration root must be a mapping.")

    reasoning_raw = _require_mapping(raw.get("reasoning"), "reasoning")
    llm_raw = _require_mapping(reasoning_raw.get("llm"), "reasoning.llm")
    llm_settings = LlmSettings(
        provider=llm_raw.get("provider", "ollama"),
        model=llm_raw.get("model", ""),
        endpoint=llm_raw.get("endpoint", "http://localhost:11434"),
        timeout_seconds=(
            _parse_positive_float(llm_raw["timeout_seconds"], "reasoning.llm.timeout_seconds")
            if "timeout_seconds" in llm_raw
            else 30.0
        ),
    )
    reasoning_settings = ReasoningSettings(
        adapter=reasoning_raw.get("adapter", "rules"),
        llm=llm_settings,
    )

    autonomy_raw = _require_mapping(raw.get("autonomy"), "autonomy")
    default_level = (
        _parse_autonomy_level(autonomy_raw["default"], "autonomy.default")
        if "default" in autonomy_raw
        else AutonomyLevel.L0
    )
    kill_switch = autonomy_raw.get("kill_switch", False)
    if not isinstance(kill_switch, bool):
        raise AgentConfigError("autonomy.kill_switch must be a boolean.")

    per_action_raw = _require_mapping(autonomy_raw.get("per_action"), "autonomy.per_action")
    per_action: dict[str, AutonomyLevel] = {}
    for action_name, level_val in per_action_raw.items():
        if not isinstance(action_name, str) or not action_name.strip():
            raise AgentConfigError("autonomy.per_action keys must be non-empty strings.")
        per_action[action_name.strip()] = _parse_autonomy_level(
            level_val, f"autonomy.per_action[{action_name!r}]"
        )
    autonomy_policy = AutonomyPolicy(
        default=default_level,
        per_action=MappingProxyType(per_action),
        kill_switch=kill_switch,
    )

    tools_raw = _require_mapping(raw.get("tools"), "tools")
    tool_allowlist = ToolAllowlist(
        read=_parse_tool_list(tools_raw.get("read"), "tools.read"),
        propose=_parse_tool_list(tools_raw.get("propose"), "tools.propose"),
        write=_parse_tool_list(tools_raw.get("write"), "tools.write"),
    )

    budgets_raw = _require_mapping(raw.get("budgets"), "budgets")
    budgets = AgentBudget(
        max_agent_steps=(
            _parse_positive_int(budgets_raw["max_agent_steps"], "budgets.max_agent_steps")
            if "max_agent_steps" in budgets_raw
            else 12
        ),
        max_tool_calls=(
            _parse_positive_int(budgets_raw["max_tool_calls"], "budgets.max_tool_calls")
            if "max_tool_calls" in budgets_raw
            else 30
        ),
        max_tokens=(
            _parse_positive_int(budgets_raw["max_tokens"], "budgets.max_tokens")
            if "max_tokens" in budgets_raw
            else 60000
        ),
        max_wall_clock_seconds=(
            _parse_positive_float(
                budgets_raw["max_wall_clock_seconds"], "budgets.max_wall_clock_seconds"
            )
            if "max_wall_clock_seconds" in budgets_raw
            else 300.0
        ),
        max_identical_plans=(
            _parse_positive_int(budgets_raw["max_identical_plans"], "budgets.max_identical_plans")
            if "max_identical_plans" in budgets_raw
            else 2
        ),
        max_actions_per_hour=(
            _parse_positive_int(budgets_raw["max_actions_per_hour"], "budgets.max_actions_per_hour")
            if "max_actions_per_hour" in budgets_raw
            else 3
        ),
    )

    approvals_raw = _require_mapping(raw.get("approvals"), "approvals")
    approvals = ApprovalPolicy(
        timeout_minutes=(
            _parse_positive_int(approvals_raw["timeout_minutes"], "approvals.timeout_minutes")
            if "timeout_minutes" in approvals_raw
            else 10
        ),
        on_timeout=approvals_raw.get("on_timeout", "escalate"),
    )

    return AgentConfig(
        reasoning=reasoning_settings,
        autonomy=autonomy_policy,
        tools=tool_allowlist,
        budgets=budgets,
        approvals=approvals,
    )
