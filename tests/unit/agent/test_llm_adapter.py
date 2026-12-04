"""Offline mocked unit tests for Step A5 — LLMReasoningAdapter (no live LLM calls)."""

import json
import pathlib
from typing import Any
import pytest
import yaml

from backend.adapters.reasoning import (
    HttpResponse,
    LLMReasoningAdapter,
    LlmAdapterConfig,
    LlmConfigError,
    RedirectBlockedError,
)
from backend.adapters.reasoning.llm_adapter import _NoRedirectHandler
from backend.contracts import (
    AgentBudget,
    AutonomyLevel,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryTraceQuery,
    ObservationDigest,
    Queries,
    Reasoning,
    RunContext,
    Scope,
    SimulationClock,
)
from backend.intelligence.agent import (
    AgentDependencies,
    AgentLoop,
    AgentStopReason,
    LlmSettings,
    REDACTED,
    ToolRegistry,
    ToolRuntimeContext,
    load_agent_config,
)

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _budget(wall_s: float = 30.0) -> AgentBudget:
    return AgentBudget(
        max_agent_steps=12,
        max_tool_calls=30,
        max_tokens=60000,
        max_wall_clock_seconds=wall_s,
        max_identical_plans=2,
        max_actions_per_hour=3,
    )


def _ctx(*, deadline_s: float | None = None) -> RunContext:
    return RunContext(
        run_id="run-1",
        scope=Scope(environment="prod", service="ledger-service"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="corr-1",
        deadline_s=deadline_s,
    )


def _obs(
    *,
    summary: str = "503 UO burst on ledger-service",
    evidence_refs: tuple[str, ...] = ("ev-met-1", "ev-chg-1"),
    gaps: tuple[str, ...] = (),
) -> ObservationDigest:
    return ObservationDigest(
        run_id="run-1",
        incident_id="inc-1",
        step_index=0,
        summary=summary,
        evidence_refs=evidence_refs,
        gaps=gaps,
    )


def test_implements_reasoning_protocol_and_from_settings_from_env() -> None:
    settings = LlmSettings(
        provider="ollama",
        model="llama3.2",
        endpoint="http://localhost:11434",
        timeout_seconds=15.0,
    )
    cfg = LlmAdapterConfig.from_settings(settings, api_key="sk-supersecret1234567890")
    assert cfg.provider == "ollama"
    assert cfg.model == "llama3.2"
    assert cfg.timeout_seconds == 15.0
    assert "sk-supersecret1234567890" not in repr(cfg)

    env_cfg = LlmAdapterConfig.from_env(
        {
            "LLM_PROVIDER": "openai_compatible",
            "LLM_MODEL": "llama-3.3-70b",
            "LLM_ENDPOINT": "https://api.example.com/v1",
            "LLM_API_KEY": "sk-envsecret999999999",
            "LLM_TIMEOUT_SECONDS": "20",
        }
    )
    assert env_cfg.provider == "openai_compatible"
    assert env_cfg.timeout_seconds == 20.0
    assert "sk-envsecret999999999" not in repr(env_cfg)

    adapter = LLMReasoningAdapter(cfg)
    assert isinstance(adapter, Reasoning)


def test_https_required_for_remote_http_allowed_only_for_trusted_local() -> None:
    # Remote HTTP rejected
    with pytest.raises(LlmConfigError, match="HTTPS is required"):
        LlmAdapterConfig(
            provider="openai_compatible",
            model="m",
            endpoint="http://api.example.com/v1",
        )

    # Non-HTTP/HTTPS scheme rejected
    with pytest.raises(LlmConfigError, match="Invalid LLM endpoint"):
        LlmAdapterConfig(provider="ollama", model="m", endpoint="file:///etc/passwd")

    # Trusted local HTTP accepted
    local_cfg = LlmAdapterConfig(provider="ollama", model="qwen2.5", endpoint="http://127.0.0.1:11434")
    assert local_cfg.endpoint == "http://127.0.0.1:11434"

    # Remote HTTPS accepted
    remote_cfg = LlmAdapterConfig(
        provider="openai_compatible",
        model="llama3",
        endpoint="https://api.example.com/v1",
    )
    assert remote_cfg.endpoint == "https://api.example.com/v1"


def test_no_redirect_handler_blocks_3xx_redirects() -> None:
    handler = _NoRedirectHandler()
    with pytest.raises(RedirectBlockedError, match="302"):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/steal")

    def redirect_transport(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        raise RedirectBlockedError("HTTP redirect (307) blocked.")

    cfg = LlmAdapterConfig(
        provider="openai_compatible",
        model="llama3",
        endpoint="https://api.example.com/v1",
        api_key="sk-secretkey1234567890",
    )
    adapter = LLMReasoningAdapter(cfg, transport=redirect_transport)
    reply = adapter.next_step(_obs(), ("query_metrics",), _budget(), (), _ctx())

    assert reply.adapter == "llm:degraded"
    assert adapter.last_failure is not None
    assert adapter.last_failure.error_type == "REDIRECT_BLOCKED"
    assert "sk-secretkey1234567890" not in reply.raw_text


def test_outbound_observation_and_history_secrets_redacted_before_sending() -> None:
    captured_bodies: list[bytes] = []

    def capture_transport(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        captured_bodies.append(body)
        resp_obj = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "stop",
                                "stop_reason": "completed",
                                "evidence_refs": ["ev-met-1"],
                                "reasoning_summary": "Done",
                            }
                        )
                    }
                }
            ]
        }
        return HttpResponse(status_code=200, body=json.dumps(resp_obj).encode("utf-8"))

    cfg = LlmAdapterConfig(
        provider="openai_compatible",
        model="llama3",
        endpoint="https://api.example.com/v1",
        api_key="sk-providersecret12345",
    )
    adapter = LLMReasoningAdapter(cfg, transport=capture_transport)
    obs = _obs(
        summary="Auth failure with password=db_pass_999 and Bearer topsecret_tok_123456",
        gaps=("token=gap_secret_777",),
    )
    prev = ("Prior note with gho_1234567890abcdef and sk-leak1234567890",)
    reply = adapter.next_step(obs, ("query_metrics",), _budget(), prev, _ctx())

    assert reply.adapter == "llm:openai_compatible"
    assert reply.usage.input_tokens is None
    assert reply.usage.output_tokens is None
    sent = captured_bodies[0].decode("utf-8")
    for secret in ("db_pass_999", "topsecret_tok_123456", "gap_secret_777", "gho_1234567890abcdef", "sk-leak1234567890"):
        assert secret not in sent
    assert REDACTED in sent


def test_ollama_success_extracts_token_usage() -> None:
    def ollama_transport(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        assert url == "http://localhost:11434/api/chat"
        assert "Authorization" not in headers
        resp_obj = {
            "message": {
                "content": json.dumps(
                    {
                        "action": "tool_call",
                        "tool_name": "query_metrics",
                        "arguments": {"metric_name": "http_requests_total"},
                        "evidence_refs": ["ev-met-1"],
                        "reasoning_summary": "Query metrics",
                    }
                )
            },
            "prompt_eval_count": 42,
            "eval_count": 19,
        }
        return HttpResponse(status_code=200, body=json.dumps(resp_obj).encode("utf-8"))

    cfg = LlmAdapterConfig(provider="ollama", model="llama3.2", endpoint="http://localhost:11434")
    adapter = LLMReasoningAdapter(cfg, transport=ollama_transport)
    reply = adapter.next_step(_obs(), ("query_metrics",), _budget(), (), _ctx())

    assert reply.adapter == "llm:ollama"
    assert reply.usage.input_tokens == 42
    assert reply.usage.output_tokens == 19
    assert adapter.last_failure is None


def test_remaining_physical_budget_caps_socket_timeout_and_aborts_when_exhausted() -> None:
    seen_timeouts: list[float] = []

    def timeout_spy(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        seen_timeouts.append(timeout)
        return HttpResponse(
            status_code=200,
            body=json.dumps({"message": {"content": '{"action":"stop","stop_reason":"completed","evidence_refs":[]}'}}).encode("utf-8"),
        )

    clock = SimulationClock(physical_start="2026-12-04T06:00:00Z", event_start="2026-12-02T20:00:00Z")
    cfg = LlmAdapterConfig(provider="ollama", model="llama3.2", timeout_seconds=30.0)
    adapter = LLMReasoningAdapter(cfg, transport=timeout_spy, clock=clock)

    # Advance physical clock by 24s out of 30s budget -> remaining physical budget is 6.0s
    clock.advance_physical(24.0)
    adapter.next_step(_obs(), ("query_metrics",), _budget(wall_s=30.0), (), _ctx())
    assert seen_timeouts == [6.0]

    # Advance past 30s -> remaining physical budget <= 0 -> must NOT call transport
    clock.advance_physical(10.0)
    reply = adapter.next_step(_obs(), ("query_metrics",), _budget(wall_s=30.0), (), _ctx())
    assert len(seen_timeouts) == 1
    assert reply.adapter == "llm:degraded"
    assert adapter.last_failure is not None
    assert adapter.last_failure.error_type == "BUDGET_TIMEOUT"


def test_outage_timeout_and_placeholder_record_failures_and_respect_safety_in_fallback() -> None:
    def failing_503(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        return HttpResponse(status_code=503, body=b"Service Unavailable")

    # Default escalate mode on HTTP 503
    cfg_esc = LlmAdapterConfig(provider="ollama", model="llama3.2", fallback_mode="escalate")
    ad_esc = LLMReasoningAdapter(cfg_esc, transport=failing_503)
    r_esc = ad_esc.next_step(_obs(), ("query_metrics",), _budget(), (), _ctx())
    assert r_esc.adapter == "llm:degraded"
    assert json.loads(r_esc.raw_text)["stop_reason"] == "escalation_required"
    assert ad_esc.last_failure is not None
    assert ad_esc.last_failure.status_code == 503

    # Timeout failure recorded
    def timeout_transport(url: str, headers: Any, body: bytes, timeout: float, max_b: int) -> HttpResponse:
        raise TimeoutError("timed out")

    ad_to = LLMReasoningAdapter(cfg_esc, transport=timeout_transport)
    r_to = ad_to.next_step(_obs(), ("query_metrics",), _budget(), (), _ctx())
    assert r_to.adapter == "llm:degraded"
    assert ad_to.last_failure is not None and ad_to.last_failure.error_type == "TIMEOUT"

    # Placeholder CHANGE_ME model fails closed without calling transport
    called = False

    def should_not_call(*args: Any) -> HttpResponse:
        nonlocal called
        called = True
        return HttpResponse(200, b"{}")

    ad_ph = LLMReasoningAdapter(
        LlmAdapterConfig(provider="ollama", model="CHANGE_ME"),
        transport=should_not_call,
    )
    r_ph = ad_ph.next_step(_obs(), ("query_metrics",), _budget(), (), _ctx())
    assert not called
    assert r_ph.adapter == "llm:degraded"
    assert ad_ph.last_failure is not None and ad_ph.last_failure.error_type == "MODEL_UNCONFIGURED"

    # Opt-in rules fallback records failure explicitly AND still obeys A4 loop safety gates
    cfg_rules = LlmAdapterConfig(provider="ollama", model="llama3.2", fallback_mode="rules")
    ad_rules = LLMReasoningAdapter(cfg_rules, transport=failing_503)
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    agent_cfg = load_agent_config(raw)
    clock = SimulationClock()
    deps = AgentDependencies(
        queries=Queries(
            metrics=InMemoryMetricsQuery(),
            logs=InMemoryLogQuery(),
            traces=InMemoryTraceQuery(),
            changes=InMemoryChangeEvent(),
        ),
        incident_command=InMemoryIncidentCommand(),
        clock=clock,
    )
    loop = AgentLoop(agent_cfg, ad_rules, ToolRegistry(agent_cfg, deps), clock)
    state = loop.run(
        _obs(),
        ToolRuntimeContext(
            run_context=_ctx(),
            incident_id="inc-1",
            autonomy_level=AutonomyLevel.L0,
            kill_switch_active=True,
        ),
    )
    assert state.stop_reason == AgentStopReason.COMPLETED
    assert len(ad_rules.failures) > 0
    assert all(f.status_code == 503 for f in ad_rules.failures)


def test_malformed_model_json_and_oversized_response_blocked_in_agent_loop() -> None:
    raw = yaml.safe_load(
        (ROOT / "starter" / "config" / "agent.example.yaml").read_text(encoding="utf-8")
    )
    agent_cfg = load_agent_config(raw)
    clock = SimulationClock()
    deps = AgentDependencies(
        queries=Queries(
            metrics=InMemoryMetricsQuery(),
            logs=InMemoryLogQuery(),
            traces=InMemoryTraceQuery(),
            changes=InMemoryChangeEvent(),
        ),
        incident_command=InMemoryIncidentCommand(),
        clock=clock,
    )
    runtime = ToolRuntimeContext(
        run_context=_ctx(),
        incident_id="inc-1",
        autonomy_level=AutonomyLevel.L1,
        kill_switch_active=False,
    )

    # HTTP 200 with broken model JSON -> A4 AgentLoop rejects as MALFORMED_MODEL_OUTPUT
    def bad_json_model(*args: Any) -> HttpResponse:
        return HttpResponse(200, json.dumps({"message": {"content": "{not json"}}).encode("utf-8"))

    ad_bad = LLMReasoningAdapter(
        LlmAdapterConfig(provider="ollama", model="llama3.2"),
        transport=bad_json_model,
    )
    state_bad = AgentLoop(agent_cfg, ad_bad, ToolRegistry(agent_cfg, deps), clock).run(_obs(), runtime)
    assert state_bad.stop_reason == AgentStopReason.MALFORMED_MODEL_OUTPUT
    assert state_bad.usage.tool_calls == 0

    # Oversized HTTP response -> recorded as RESPONSE_TOO_LARGE and escalates
    def huge_resp(*args: Any) -> HttpResponse:
        return HttpResponse(200, b"x" * 70_000)

    ad_huge = LLMReasoningAdapter(
        LlmAdapterConfig(provider="ollama", model="llama3.2"),
        transport=huge_resp,
    )
    state_huge = AgentLoop(agent_cfg, ad_huge, ToolRegistry(agent_cfg, deps), clock).run(_obs(), runtime)
    assert state_huge.stop_reason == AgentStopReason.ESCALATION_REQUIRED
    assert ad_huge.last_failure is not None
    assert ad_huge.last_failure.error_type == "RESPONSE_TOO_LARGE"
