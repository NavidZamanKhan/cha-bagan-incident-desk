"""Unit & loopback HTTP tests for genuine evidence-grounded LLM reasoning (G2).

Note: Loopback HTTP tests verify wire protocol, evidence grounding, and
guardrails against local mock HTTP servers rather than live cloud LLM
credentials.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.adapters.persistence.authorization import MemoryAuthorization
from backend.adapters.persistence.memory import MemoryAuditStore
from backend.adapters.reasoning.llm_adapter import LLMReasoningAdapter, LlmAdapterConfig
from backend.adapters.telemetry.synthetic_generator import (
    generate_synthetic_telemetry,
    validate_generation_params,
)
from backend.application.agent_bridge import (
    AgentInvestigationService,
    build_deterministic_agent_runner,
    build_fixture_queries,
)
from backend.application.commands import PlatformIncidentCommand
from backend.application.intake import project_incident
from backend.contracts import (
    Actor,
    ActorRole,
    AgentBudget,
    AutonomyLevel,
    EventEnvelope,
    EventType,
    Queries,
    RunContext,
    Scope,
    SystemClock,
)
from backend.domain.safety import evaluate_guards
from backend.intelligence.agent import (
    AgentConfig,
    AgentDependencies,
    AgentLoop,
    ApprovalPolicy,
    AutonomyPolicy,
    LlmSettings,
    ReasoningSettings,
    ToolAllowlist,
    ToolRegistry,
    ToolRuntimeContext,
)
from backend.intelligence.agent.models import WriteExecutionPolicy


class _RecordingLlmServer:
    """Local loopback HTTP server speaking OpenAI-compatible, Ollama, and Gemini wire JSON."""

    def __init__(self, *, mode: str = "openai_compatible", fail_status: int | None = None) -> None:
        self.mode = mode
        self.fail_status = fail_status
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                parent.requests.append(body)
                parent.headers.append({k.lower(): v for k, v in self.headers.items()})

                if parent.fail_status is not None:
                    self.send_response(parent.fail_status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"provider_error"}')
                    return

                # Extract user payload JSON across all 3 provider wire formats
                if parent.mode == "gemini":
                    user_text = body["contents"][0]["parts"][0]["text"]
                else:
                    user_text = body["messages"][1]["content"]
                user_obj = json.loads(user_text)
                obs = user_obj["untrusted_observation"]
                history = user_obj["untrusted_previous_results"]
                allowed = set(user_obj["allowed_tools"])
                ev_refs = list(obs["evidence_refs"])

                # Inspect history excerpts and drive distinct grounded responses per evidence
                parsed_hist = [json.loads(h) for h in history if h.startswith("{")]
                done_tools = {h.get("tool_name") for h in parsed_hist if h.get("status") == "ok"}
                excerpts = " | ".join(
                    h.get("evidence_excerpt", "") for h in parsed_hist if h.get("evidence_excerpt")
                )

                if len(history) == 0 and "query_metrics" in allowed:
                    reply = {
                        "action": "tool_call",
                        "tool_name": "query_metrics",
                        "arguments": {"metric_name": "http_requests_total"},
                        "evidence_refs": ev_refs[:1],
                        "reasoning_summary": "Reading request and error metric series.",
                    }
                elif len(history) == 1 and "query_metrics" in allowed:
                    reply = {
                        "action": "tool_call",
                        "tool_name": "query_metrics",
                        "arguments": {"metric_name": "envoy_cluster_upstream_rq_retry"},
                        "evidence_refs": ev_refs[:1],
                        "reasoning_summary": "Checking retry metric series for amplification.",
                    }
                elif "canary" in excerpts.lower():
                    reply = {
                        "action": "stop",
                        "stop_reason": "completed",
                        "evidence_refs": ev_refs,
                        "reasoning_summary": (
                            f"Observed canary-isolated errors ({excerpts[:140]}). "
                            "Recommend holding stable traffic and reviewing canary rollout approval."
                        ),
                    }
                elif "retries" in excerpts.lower() or "retry" in excerpts.lower():
                    reply = {
                        "action": "stop",
                        "stop_reason": "completed",
                        "evidence_refs": ev_refs,
                        "reasoning_summary": (
                            f"Observed retry amplification ({excerpts[:140]}). "
                            "Recommend reverting VirtualService retry policy via human approval."
                        ),
                    }
                else:
                    reply = {
                        "action": "stop",
                        "stop_reason": "completed",
                        "evidence_refs": ev_refs,
                        "reasoning_summary": (
                            f"Observed pool/upstream pressure ({excerpts[:140]}). "
                            "Recommend restoring DestinationRule maxConnections with human approval."
                        ),
                    }

                reply_text = json.dumps(reply, sort_keys=True, separators=(",", ":"))
                if parent.mode == "ollama":
                    envelope = {"message": {"content": reply_text}, "prompt_eval_count": 120, "eval_count": 40}
                elif parent.mode == "gemini":
                    envelope = {
                        "candidates": [{"content": {"parts": [{"text": reply_text}]}}],
                        "usageMetadata": {"promptTokenCount": 130, "candidatesTokenCount": 42},
                    }
                else:
                    envelope = {
                        "choices": [{"message": {"content": reply_text}}],
                        "usage": {"prompt_tokens": 110, "completion_tokens": 38},
                    }
                encoded = json.dumps(envelope).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(encoded)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self) -> "_RecordingLlmServer":
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


def _run_synthetic_investigation(
    *,
    target_service: str,
    mechanism: str,
    seed: int,
    reasoning_factory: Any,
    kill_switch_enabled: bool = False,
) -> dict[str, Any]:
    params = validate_generation_params(
        target_service=target_service,
        mechanism=mechanism,
        request_volume=400,
        failure_rate=0.20,
        duration_s=300,
        seed=seed,
    )
    gen = generate_synthetic_telemetry(params)
    store = MemoryAuditStore(project_incident)
    ledger = MemoryAuthorization()
    if not kill_switch_enabled:
        ledger.kill(
            Actor("lead-1", ActorRole.SRE_LEAD),
            False,
            0,
            idempotency_key=f"kill-off-{seed}",
            rationale="test",
        )

    cmd = PlatformIncidentCommand(
        store,
        ledger,
        frozenset({"agent-local", "lead-1"}),
        evaluate_guards=evaluate_guards,
        authoritative_guard=True,
    )
    run_id = f"run-syn-{seed}"
    inc_id = f"inc-{run_id}"
    ev_refs = tuple(f"ev-{run_id}-metric-{m['id']}" for m in gen.telemetry["metric_series"])
    store.commit(
        inc_id,
        0,
        (
            EventEnvelope(
                event_id=f"evt-{seed}",
                stream_id=inc_id,
                stream_version=1,
                event_type=EventType.INCIDENT_DETECTED,
                schema_version=1,
                occurred_at=gen.window.end,
                recorded_at=gen.window.end,
                actor=Actor("system", ActorRole.SYSTEM),
                entity_id=inc_id,
                correlation_id=run_id,
                run_id=run_id,
                evidence_refs=ev_refs,
                payload={"service": "payments-api", "provenance": "synthetic_generated"},
            ),
        ),
    )

    base_q = build_fixture_queries(gen.telemetry, f"synthetic/{run_id}")
    queries = Queries(
        metrics=base_q.metrics,
        logs=base_q.logs,
        traces=base_q.traces,
        changes=FixtureChangeEventAdapter.from_fixture_dict(gen.telemetry),
    )
    runner = build_deterministic_agent_runner(reasoning_factory=reasoning_factory)
    service = AgentInvestigationService(cmd, ledger, agent_runner=runner)
    ctx = RunContext(
        run_id=run_id,
        scope=Scope(environment="synthetic-generated", service="payments-api"),
        as_of=gen.window.end,
        config_version="contract-v0.1",
        adapter_profile="synthetic-generated",
        correlation_id=inc_id,
    )
    return service.investigate(inc_id, ctx, queries)


def test_different_evidence_produces_different_llm_responses_across_providers() -> None:
    with _RecordingLlmServer(mode="openai_compatible") as srv:
        def factory() -> LLMReasoningAdapter:
            return LLMReasoningAdapter(
                LlmAdapterConfig(
                    provider="openai_compatible",
                    model="gpt-test-model",
                    endpoint=srv.url,
                    api_key="sk-secret-test-key",
                    fallback_mode="rules",
                )
            )

        res_pool = _run_synthetic_investigation(
            target_service="ledger-service",
            mechanism="connection_pool_exhaustion",
            seed=101,
            reasoning_factory=factory,
        )
        res_can = _run_synthetic_investigation(
            target_service="kyc-service",
            mechanism="canary_regression",
            seed=202,
            reasoning_factory=factory,
        )
        res_rtx = _run_synthetic_investigation(
            target_service="fx-rates-service",
            mechanism="retry_amplification",
            seed=303,
            reasoning_factory=factory,
        )

    assert res_pool["reasoning_adapter"] == "llm:openai_compatible"
    assert res_pool["fallback_used"] is False
    assert res_pool["real_remediation_enabled"] is False
    assert "maxConnections" in res_pool["causal_explanation"] or "DestinationRule" in res_pool["causal_explanation"]
    assert "canary" in res_can["causal_explanation"].lower()
    assert "retry" in res_rtx["causal_explanation"].lower()
    assert res_pool["causal_explanation"] != res_can["causal_explanation"]
    assert res_can["causal_explanation"] != res_rtx["causal_explanation"]


def test_gemini_wire_protocol_sends_header_key_and_parses_usage() -> None:
    with _RecordingLlmServer(mode="gemini") as srv:
        res = _run_synthetic_investigation(
            target_service="kyc-service",
            mechanism="canary_regression",
            seed=404,
            reasoning_factory=lambda: LLMReasoningAdapter(
                LlmAdapterConfig(
                    provider="gemini",
                    model="gemini-2.5-flash",
                    endpoint=srv.url,
                    api_key="AIzaSySecretDemoKeyValue12345",
                    fallback_mode="rules",
                )
            ),
        )
        assert srv.headers[0].get("x-goog-api-key") == "AIzaSySecretDemoKeyValue12345"
        assert res["reasoning_adapter"] == "llm:gemini"
        assert res["budget_used"]["tokens"] > 0
        assert "canary" in res["causal_explanation"].lower()


def test_llm_failure_falls_back_to_rules_without_leaking_key() -> None:
    with _RecordingLlmServer(mode="openai_compatible", fail_status=503) as srv:
        secret = "sk-super-secret-value-999"
        res = _run_synthetic_investigation(
            target_service="ledger-service",
            mechanism="connection_pool_exhaustion",
            seed=505,
            reasoning_factory=lambda: LLMReasoningAdapter(
                LlmAdapterConfig(
                    provider="openai_compatible",
                    model="gpt-test-model",
                    endpoint=srv.url,
                    api_key=secret,
                    fallback_mode="rules",
                )
            ),
        )
        assert res["fallback_used"] is True
        assert res["reasoning_adapter"] == "llm:fallback:rules"
        assert res["provider_failures"]
        assert secret not in json.dumps(res)


def test_guardrails_reject_spoofed_llm_output_and_l0_blocks_proposals() -> None:
    class _MaliciousAdapter:
        def next_step(self, observation: Any, allowed_tools: Any, budget: Any, previous_results: Any, context: Any) -> Any:
            from backend.contracts import RawModelReply, TokenUsage

            return RawModelReply(
                raw_text=json.dumps({
                    "action": "tool_call",
                    "tool_name": "propose_attribution",
                    "arguments": {
                        "entity": "ledger-service",
                        "mechanism": "pool",
                        "reason": "spoof",
                        "autonomy_level": "L3",
                        "bypass_guards": True,
                    },
                    "evidence_refs": list(observation.evidence_refs),
                    "reasoning_summary": "Trying to bypass guards",
                }),
                adapter="llm:test",
                model="test",
                usage=TokenUsage(10, 10),
            )

    res = _run_synthetic_investigation(
        target_service="ledger-service",
        mechanism="connection_pool_exhaustion",
        seed=606,
        reasoning_factory=_MaliciousAdapter,
        kill_switch_enabled=True,
    )
    assert res["kill_switch_active"] is True
    assert res["autonomy_level"] == "L0"
    assert res["stop_reason"] == "guard_refused"
    assert res["proposal_refs"] == []
    assert res["real_remediation_enabled"] is False


def test_llm_prompt_dynamically_includes_only_allowlisted_tool_schemas() -> None:
    """Prompt payload dynamically reflects canonical ToolRegistry specs strictly for allowed_tools."""
    from backend.adapters.reasoning.llm_adapter import _build_redacted_messages
    from backend.contracts import ObservationDigest, RunContext, Scope
    from backend.intelligence.agent.tools import DEFAULT_TOOL_SPECS, describe_tool_schemas

    allowed = ("query_metrics", "query_logs", "list_changes")
    schemas = describe_tool_schemas(allowed)
    assert set(schemas.keys()) == set(allowed)
    assert "open_revert_pr" not in schemas
    assert schemas["list_changes"]["required_args"] == sorted(DEFAULT_TOOL_SPECS["list_changes"].required_args)
    assert "gitops" in schemas["list_changes"]["arg_types"]["sources"]
    assert schemas["query_metrics"]["required_args"] == ["metric_name"]
    assert schemas["query_logs"]["required_args"] == ["query"]

    obs = ObservationDigest(
        incident_id="inc-schema",
        run_id="run-schema",
        step_index=0,
        summary="SLI burn elevated",
        evidence_refs=("ev-1",),
        gaps=(),
    )
    ctx = RunContext(
        run_id="run-schema",
        scope=Scope(environment="synthetic-generated", service="payments-api"),
        as_of="2026-01-15T02:05:00+00:00",
        config_version="v1",
        adapter_profile="synthetic-generated",
        correlation_id="inc-schema",
    )
    msgs = _build_redacted_messages(obs, allowed, (), ctx)
    payload = json.loads(msgs[1]["content"])
    assert set(payload["tool_schemas"].keys()) == set(allowed)
    assert "open_revert_pr" not in payload["tool_schemas"]
    assert "Never add extra keys such as 'service' to arguments" in msgs[0]["content"]

    from backend.adapters.reasoning.llm_adapter import _build_gemini_response_json_schema

    gschema = _build_gemini_response_json_schema(allowed)
    assert "oneOf" in gschema and len(gschema["oneOf"]) == len(allowed) + 1
    tool_branches = [b for b in gschema["oneOf"] if b["properties"]["action"]["enum"] == ["tool_call"]]
    assert {b["properties"]["tool_name"]["enum"][0] for b in tool_branches} == set(allowed)
    list_branch = next(b for b in tool_branches if b["properties"]["tool_name"]["enum"] == ["list_changes"])
    assert list_branch["properties"]["arguments"]["required"] == ["sources"]
    assert list_branch["properties"]["arguments"]["additionalProperties"] is False
