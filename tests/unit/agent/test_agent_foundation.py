"""Unit tests for Step A1 — Agent foundation (config, models, fail-closed defaults, purity)."""

import ast
from dataclasses import FrozenInstanceError
import pathlib
import sys
from types import MappingProxyType
import pytest
import yaml

from backend.contracts import AutonomyLevel, RunContext, Scope, TrajectoryStep
from backend.intelligence.agent import (
    AgentConfigError,
    AgentRunState,
    AgentStopReason,
    BudgetUsage,
    ToolCategory,
    default_fail_closed_config,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_load_starter_agent_example_yaml_with_pyyaml() -> None:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    cfg = load_agent_config(raw)

    assert cfg.reasoning.adapter == "rules"
    assert cfg.reasoning.llm.provider == "ollama"
    assert cfg.reasoning.llm.timeout_seconds == 30.0

    assert cfg.autonomy.default == AutonomyLevel.L1
    assert cfg.autonomy.kill_switch is False
    assert cfg.autonomy.effective_level("retry_with_backoff") == AutonomyLevel.L3
    assert cfg.autonomy.effective_level("open_revert_pr") == AutonomyLevel.L1
    assert cfg.autonomy.effective_level("roll_back") == AutonomyLevel.L2

    assert cfg.tools.category_of("query_metrics") == ToolCategory.READ
    assert cfg.tools.category_of("propose_plan") == ToolCategory.PROPOSE
    assert cfg.tools.category_of("open_revert_pr") == ToolCategory.WRITE
    assert cfg.tools.is_allowed("query_logs")
    assert not cfg.tools.is_allowed("kubectl_delete")

    assert cfg.budgets.max_agent_steps == 12
    assert cfg.budgets.max_tool_calls == 30
    assert cfg.budgets.max_tokens == 60000
    assert cfg.budgets.max_wall_clock_seconds == 300.0
    assert cfg.budgets.max_identical_plans == 2
    assert cfg.budgets.max_actions_per_hour == 3
    assert cfg.approvals.timeout_minutes == 10
    assert cfg.approvals.on_timeout == "escalate"


def test_unknown_or_untrusted_action_always_defaults_to_l0() -> None:
    cfg = load_agent_config(
        {
            "autonomy": {
                "default": "L2",
                "per_action": {"refresh": "L3"},
                "kill_switch": False,
            }
        }
    )
    assert cfg.autonomy.effective_level("refresh") == AutonomyLevel.L3
    assert cfg.autonomy.effective_level("unknown_action") == AutonomyLevel.L0
    assert cfg.autonomy.effective_level("") == AutonomyLevel.L0
    assert cfg.autonomy.effective_level("   ") == AutonomyLevel.L0
    assert cfg.autonomy.effective_level(None) == AutonomyLevel.L0


def test_kill_switch_forces_l0_for_all_actions() -> None:
    cfg_killed = load_agent_config(
        {
            "autonomy": {
                "default": "L2",
                "per_action": {"retry_with_backoff": "L3"},
                "kill_switch": True,
            }
        }
    )
    assert cfg_killed.autonomy.effective_level("retry_with_backoff") == AutonomyLevel.L0

    cfg_active = load_agent_config(
        {"autonomy": {"default": "L1", "per_action": {"retry_with_backoff": "L3"}}}
    )
    assert cfg_active.autonomy.effective_level("retry_with_backoff", global_kill_switch=True) == (
        AutonomyLevel.L0
    )


def test_empty_config_and_default_helper_are_fail_closed() -> None:
    for cfg in (load_agent_config({}), default_fail_closed_config()):
        assert cfg.reasoning.adapter == "rules"
        assert cfg.autonomy.default == AutonomyLevel.L0
        assert cfg.tools.all_tools() == ()
        assert cfg.tools.category_of("open_revert_pr") is None
        assert cfg.approvals.on_timeout == "escalate"
        assert cfg.budgets.max_agent_steps > 0


def test_rejects_conflicting_tool_classifications_and_unsafe_values() -> None:
    # Conflicting tool across read and write
    with pytest.raises(AgentConfigError, match="Conflicting tool"):
        load_agent_config({"tools": {"read": ["query_metrics"], "write": ["query_metrics"]}})

    # Unsafe approval timeout policy
    with pytest.raises(AgentConfigError, match="escalate"):
        load_agent_config({"approvals": {"on_timeout": "auto_approve"}})

    # Invalid autonomy level
    with pytest.raises(AgentConfigError, match="expected L0, L1, L2, or L3"):
        load_agent_config({"autonomy": {"default": "L9"}})

    # Invalid reasoning adapter
    with pytest.raises(AgentConfigError, match="Unsupported reasoning.adapter"):
        load_agent_config({"reasoning": {"adapter": "arbitrary"}})

    # Non-bool kill_switch
    with pytest.raises(AgentConfigError, match="boolean"):
        load_agent_config({"autonomy": {"kill_switch": "false"}})

    # Non-positive budget
    with pytest.raises(AgentConfigError, match="positive"):
        load_agent_config({"budgets": {"max_agent_steps": 0}})

    # Non-positive LLM timeout
    with pytest.raises(AgentConfigError, match="positive"):
        load_agent_config({"reasoning": {"llm": {"timeout_seconds": -5}}})


def test_frozen_configs_and_state_collections_are_genuinely_immutable() -> None:
    source_per_action = {"refresh": "L3"}
    cfg = load_agent_config(
        {
            "autonomy": {"per_action": source_per_action},
            "tools": {"read": ["query_metrics"]},
        }
    )
    # Mutating caller dict must not affect loaded config
    source_per_action["evil_action"] = "L3"
    assert "evil_action" not in cfg.autonomy.per_action

    # Direct mutation of MappingProxyType raises TypeError
    assert isinstance(cfg.autonomy.per_action, MappingProxyType)
    with pytest.raises(TypeError):
        cfg.autonomy.per_action["other"] = AutonomyLevel.L3  # type: ignore[index]

    assert isinstance(cfg.tools.read, frozenset)
    with pytest.raises(FrozenInstanceError):
        cfg.autonomy = cfg.autonomy  # type: ignore[misc]


def test_agent_run_state_defaults_fail_closed_and_advances_immutably() -> None:
    ctx = RunContext(
        run_id="run-1",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-1",
    )
    state = AgentRunState(context=ctx, incident_id="inc-1")
    assert state.kill_switch_active is True
    assert state.effective_autonomy() == AutonomyLevel.L0

    usage1 = state.usage.with_step(tool_calls_delta=1, tokens_delta=120, plan_digest="p1")
    assert state.usage.steps == 0
    assert usage1.steps == 1
    assert usage1.identical_plan_count("p1") == 1

    step = TrajectoryStep(
        step_id="step-1",
        run_id="run-1",
        incident_id="inc-1",
        step_index=0,
        input_digest="in-1",
        reasoning_summary="Observe metrics",
        tool_name="query_metrics",
        arguments={},
        result_ref="res-1",
        error=None,
        guard_trace=None,
        duration_ms=5.0,
    )
    next_state = state.with_step(step, usage1, stop_reason=AgentStopReason.COMPLETED)
    assert len(state.trajectory) == 0
    assert len(next_state.trajectory) == 1
    assert next_state.stop_reason == AgentStopReason.COMPLETED


def test_agent_package_pure_core_imports() -> None:
    agent_dir = ROOT / "backend" / "intelligence" / "agent"
    py_files = sorted(agent_dir.glob("*.py"))
    assert py_files

    allowed_top = set(sys.stdlib_module_names) | {"backend"}
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in allowed_top, f"{path.name} imports forbidden {alias.name!r}"
                    if top == "backend":
                        assert alias.name.startswith(("backend.contracts", "backend.intelligence.agent"))
            elif isinstance(node, ast.ImportFrom):
                if node.module is None:
                    continue
                top = node.module.split(".")[0]
                assert top in allowed_top, f"{path.name} imports forbidden {node.module!r}"
                if top == "backend":
                    assert node.module.startswith(("backend.contracts", "backend.intelligence.agent"))
