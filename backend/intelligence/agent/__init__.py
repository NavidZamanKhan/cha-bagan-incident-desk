"""backend.intelligence.agent package (Bounded Agentic AI loop & guardrails)."""

from backend.intelligence.agent.config import (
    AgentConfig,
    AgentConfigError,
    ApprovalPolicy,
    AutonomyPolicy,
    LlmSettings,
    ReasoningSettings,
    ToolAllowlist,
    VALID_REASONING_ADAPTERS,
    default_fail_closed_config,
    load_agent_config,
)
from backend.intelligence.agent.models import (
    AgentRunState,
    AgentStopReason,
    BudgetUsage,
    ToolCategory,
)
from backend.intelligence.agent.ports import (
    AgentDependencies,
    AgentDependencyError,
    ToolRuntimeContext,
)
from backend.intelligence.agent.tools import (
    DEFAULT_TOOL_SPECS,
    RESERVED_ARGUMENT_KEYS,
    ToolExecutionResult,
    ToolRegistry,
    ToolSpec,
)

__all__ = [
    "AgentConfig",
    "AgentConfigError",
    "AgentDependencies",
    "AgentDependencyError",
    "AgentRunState",
    "AgentStopReason",
    "ApprovalPolicy",
    "AutonomyPolicy",
    "BudgetUsage",
    "DEFAULT_TOOL_SPECS",
    "LlmSettings",
    "RESERVED_ARGUMENT_KEYS",
    "ReasoningSettings",
    "ToolAllowlist",
    "ToolCategory",
    "ToolExecutionResult",
    "ToolRegistry",
    "ToolRuntimeContext",
    "ToolSpec",
    "VALID_REASONING_ADAPTERS",
    "default_fail_closed_config",
    "load_agent_config",
]
