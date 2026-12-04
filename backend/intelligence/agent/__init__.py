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
from backend.intelligence.agent.loop import (
    AgentLoop,
    MAX_RAW_REPLY_BYTES,
    ParsedModelReply,
    parse_model_reply,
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
from backend.intelligence.agent.trajectory import (
    REDACTED,
    build_trajectory_step,
    redact_arguments,
    redact_text,
    summarize_reasoning,
)

__all__ = [
    "AgentConfig",
    "AgentConfigError",
    "AgentDependencies",
    "AgentDependencyError",
    "AgentLoop",
    "AgentRunState",
    "AgentStopReason",
    "ApprovalPolicy",
    "AutonomyPolicy",
    "BudgetUsage",
    "DEFAULT_TOOL_SPECS",
    "LlmSettings",
    "MAX_RAW_REPLY_BYTES",
    "ParsedModelReply",
    "REDACTED",
    "RESERVED_ARGUMENT_KEYS",
    "ReasoningSettings",
    "ToolAllowlist",
    "ToolCategory",
    "ToolExecutionResult",
    "ToolRegistry",
    "ToolRuntimeContext",
    "ToolSpec",
    "VALID_REASONING_ADAPTERS",
    "build_trajectory_step",
    "default_fail_closed_config",
    "load_agent_config",
    "parse_model_reply",
    "redact_arguments",
    "redact_text",
    "summarize_reasoning",
]
