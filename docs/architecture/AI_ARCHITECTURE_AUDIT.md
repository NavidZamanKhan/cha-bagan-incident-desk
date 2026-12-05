# Cha-Bagan Incident Desk — AI Architecture Audit & Team Reference

**Audience:** Sakib (Backend & Infrastructure), Tahmid (Domain, Signals & Frontend), Akib (Evidence & Causal Intelligence), Judges  
**Scope:** Verified directly against `backend/contracts/ports.py`, `backend/intelligence/agent/`, `backend/adapters/reasoning/`, `backend/application/agent_bridge.py`, `backend/application/learning.py`, and `tests/architecture/test_boundaries.py`.

---

## 1. Hexagonal Architecture & All 10 Contract Ports

`backend/contracts/ports.py` defines **10 core-owned `Protocol` interfaces** (`@runtime_checkable`) plus the read-only `Queries` container. Core modules (`backend/contracts/`, `backend/domain/`, `backend/intelligence/evidence/`, `backend/intelligence/agent/`) import **only** Python stdlib and `backend/contracts/`, enforced by AST tests in `tests/architecture/test_boundaries.py`.

| # | Port Protocol | Role | Methods | Concrete Adapters / Implementations |
|---|---|---|---|---|
| 1 | `MetricsQuery` | Read | `range(spec, context)`, `exemplars(spec, context)` | `FixtureMetricsQuery` (`agent_bridge.py`), `LiveMetricsQuery` (`verification/live_queries.py`), `InMemoryMetricsQuery` (`contracts/doubles.py`) |
| 2 | `LogQuery` | Read | `search(spec, window, cursor, context)` | `FixtureLogQuery` (`agent_bridge.py`), `InMemoryLogQuery` (`contracts/doubles.py`) |
| 3 | `TraceQuery` | Read | `search(spec, window, context)`, `get(ref, context)` | `FixtureTraceQuery` (`agent_bridge.py`), `InMemoryTraceQuery` (`contracts/doubles.py`) |
| 4 | `ChangeEvent` | Read | `list(scope, window, sources, context)`, `revision(ref, context)` | `FixtureChangeEventAdapter` (`adapters/changes/fixture_adapter.py`), `FixtureChangeEvent` (`agent_bridge.py`), `InMemoryChangeEvent` (`contracts/doubles.py`) |
| — | `Queries` | Container | `@dataclass(frozen=True)`: `metrics`, `logs`, `traces`, `changes` | Assembled per-run in `app.py`, `agent_bridge.py`, and `synthetic.py` (never serialized) |
| 5 | `Remediation` | Write | `preview`, `execute`, `lookup`, `undo`, `sync_status` | `SimulatedRemediationAdapter` (`adapters/remediation/simulated.py`), `GitOpsRemediationAdapter` (`adapters/remediation/gitops.py`) |
| 6 | `Reasoning` | AI | `next_step(observation, allowed_tools, budget, previous_results, context) -> RawModelReply` | `RulesReasoningAdapter` (`rules_adapter.py`), `LLMReasoningAdapter` (`llm_adapter.py`), `FaultReasoningAdapter` (`fault_adapter.py`) |
| 7 | `Notification` | Side-effect | `deliver(notice, delivery_key)`, `lookup(delivery_key)` | `LocalNotificationAdapter` (`adapters/notification/local.py`), `PostgresNotificationOutbox` (`adapters/persistence/notifications.py`) |
| 8 | `AuditStore` | Persistence | `read`, `commit`, `lookup_command`, `claim_outbox`, `ack_outbox`, `release_outbox`, `load_projection` | `MemoryAuditStore` (`adapters/persistence/memory.py`), `PostgresAuditStore` (`adapters/persistence/_postgres.py`) |
| 9 | `Clock` | Time | `now_utc()`, `monotonic_elapsed()`, `event_now(context)`, `offset_to_event_time(window_start, offset_s)` | `SystemClock`, `SimulationClock` (`backend/contracts/clock.py`) |
| 10 | `IncidentCommand` | Driving | `handle(command, actor, expected_version, idempotency_key)`, `incident(incident_id)` | `PlatformIncidentCommand` (`backend/application/commands.py`) |

---

## 2. Mandatory Design Patterns Implemented

1. **Hexagonal Architecture (Ports & Adapters):** All core reasoning, guardrails, SLI evaluation, and correlation depend solely on `backend/contracts/` Protocols and DTOs; concrete HTTP/DB/fixture adapters live in `backend/adapters/*` and are wired in `backend/application/` and `backend/api/app.py`.
2. **Event Sourcing + Idempotent Command Reservations + Optimistic Concurrency:** All incident state mutations pass through `IncidentCommand.handle(...)` (`PlatformIncidentCommand`), committing `EventEnvelope` streams with `expected_version` (`If-Match` → `409 STALE_VERSION`) and `CommandReservation` (`Idempotency-Key` → `409 IDEMPOTENCY_CONFLICT` on mismatch).
3. **Strategy Pattern (Reasoning Port):** `AgentLoop` interacts with an interchangeable `Reasoning` adapter (`rules`, `llm`, or adversarial `fault`) returning untrusted `RawModelReply` JSON; switching adapters requires zero changes to `AgentLoop`, `ToolRegistry`, or `AgentGuardrails`.
4. **Chain of Responsibility (Safety & Guardrail Validation):** Deterministic safety checks (`evaluate_guards` in `domain/safety/chain.py`) and 5 agent guardrails (`AgentGuardrails` in `intelligence/agent/guardrails.py`) merge `GuardTrace` records with strict precedence **`REFUSE > HOLD > PASS`**.
5. **Fail-Closed Policy & Default Write Lock:** `WriteExecutionPolicy(allow_real_remediation=False)` is enforced across `AgentLoop`, `ToolRegistry`, `AutonomyController`, and `AgentGuardrails` (validated for equality at construction; conflicts raise `ValueError`).
6. **Separation of Replay Clock vs Physical Wall Clock:** Telemetry/SLI calculations use `SimulationClock` (anchored to `window_end`), while `AgentLoop` step/wall-clock budgets and LLM HTTP timeouts use physical monotonic elapsed time (`SystemClock.monotonic_elapsed()`).
7. **Dual-Verdict Verification & R14 Precedent Learning:** Recovery verification separates `cause_removed` from `symptom_resolved` (`Verification`), and R14 (`backend/intelligence/agent/learning.py` + `backend/application/learning.py`) records scoped operator gap-priority corrections (`ATTRIBUTION_CORRECTED` with `learning_only=True`) that guide future investigations only when scope matches without contradictions.

---

## 3. Bounded `AgentLoop` & Execution Flow

Implemented in `backend/intelligence/agent/loop.py` (`AgentLoop.run`):

1. **Physical Budget Checkpoints (3 points per iteration):**
   - `BudgetTracker` checks `max_agent_steps`, `max_tool_calls`, `max_tokens`, `max_wall_clock_seconds`, `max_identical_plans`, and `max_actions_per_hour` **before reasoning**, **after reasoning**, and **immediately before tool dispatch**.
2. **Trusted Runtime Refresh:**
   - Before each step, `runtime_refresher()` re-reads live `kill_switch_active`, `autonomy_level`, and `expected_version` from `PlatformIncidentCommand.ledger` and `AuditStore` (never from model output), failing closed if `run_id` or `incident_id` mismatches.
3. **Tool Visibility Filtering (`_allowed_tools_for_runtime`):**
   - `READ` tools are available at all levels (`L0`–`L3`).
   - `PROPOSE` tools are hidden when `kill_switch_active`, `taken_over`, or `effective_autonomy == L0`.
   - `WRITE` tools are hidden unless `WriteExecutionPolicy.allow_write_dispatch` is `True` AND effective autonomy is `L2`/`L3` (real external remediation remains disabled by default).
4. **Input Sanitization & Evidence Grounding:**
   - `AgentGuardrails.sanitize_inputs(...)` redacts secrets, scans for prompt injection (plain, homoglyph, leetspeak, Base64), and wraps untrusted observation/history text before calling `reasoning.next_step(...)`.
   - `AgentGuardrails.validate_reply(...)` validates the `RawModelReply` deterministically outside the model.
5. **Typed Tool Dispatch & Excerpt Propagation:**
   - Validated `tool_call` proposals execute via `ToolRegistry.execute(proposal, current_runtime)`.
   - Successful `READ` tool calls attach a compact `runtime_step_result.v1` summary (`evidence_excerpt`) and admit run-scoped `source_ref`s when no external `EvidenceBundle` restricts the ref set.
   - Trajectory steps are recorded with `input_digest`, redacted arguments, `GuardTrace`, token usage, and `duration_ms`, then persisted via `CommandRequest("record_agent_step", ...)`.

---

## 4. Typed Tools, Reasoning Adapters, Guardrails, Autonomy & Learning

### Typed Tools (`backend/intelligence/agent/tools.py`)
- **`READ` (5 tools):** `query_metrics`, `query_logs`, `get_trace`, `list_changes`, `get_revision` — strictly read-only queries routed through `Queries`.
- **`PROPOSE` (3 tools):** `propose_attribution`, `propose_plan`, `ask_operator` — advisory proposals routed through `PlatformIncidentCommand`.
- **`WRITE` (locked by default):** `open_revert_pr`, `apply_simulated_action`, `scale_deployment`, `set_feature_flag`, `restart_pod` — require `dry_run` + `idempotency_key` + `IncidentCommand` authorization; real external writes disabled (`allow_real_remediation=False`).

### Reasoning Adapters (`backend/adapters/reasoning/`)
- **`RulesReasoningAdapter` (`rules_adapter.py`):** Deterministic offline state machine: runs read sequence (`query_metrics` → `query_logs` → `list_changes`), halts on `refused`/`failed` tools or `observation.gaps`, submits grounded `propose_attribution` / `propose_plan` only when structured runtime artifacts are present, and abstains via `ask_operator` rather than fabricating causes.
- **`LLMReasoningAdapter` (`llm_adapter.py`):** Stdlib HTTP adapter supporting `ollama` (`/api/chat`), `openai_compatible` (`/v1/chat/completions`), and `gemini` (`:generateContent` with `x-goog-api-key` header). Enforces HTTPS for non-local hosts, blocks 3xx redirects (`_NoRedirectHandler`), caps response size (`65,536` bytes), caps HTTP timeout to remaining physical budget, scrubs API keys from errors/logs, and records `LlmFailureRecord` on errors before falling back to `RulesReasoningAdapter` (`fallback_mode="rules"`) or safe escalation (`fallback_mode="escalate"`).
- **`FaultReasoningAdapter` (`fault_adapter.py`):** Adversarial test fixture adapter for Scenario R fault testing (malformed JSON, injection, spoofed autonomy, invented evidence).

### The 5 Code-Enforced Guardrails (`backend/intelligence/agent/guardrails.py`)
1. **Strict JSON & Size Parser (`strict_parse_json_object`):** Rejects non-strings, replies `> 32,768` bytes, duplicate JSON keys, non-finite numbers (`NaN`/`Inf`), and non-object roots.
2. **Input Sanitization & Prompt-Injection Framing (`sanitize_inputs`):** Neutralizes control/invisible characters, redacts credentials, detects plain & obfuscated injection directives (`InjectionFinding`), and frames untrusted text in `[UNTRUSTED_DATA]...[/UNTRUSTED_DATA]`.
3. **Policy-Spoofing Rejection (`_find_policy_spoofing`):** Recursively rejects normalized reserved keys (`autonomy_level`, `bypass_guards`, `skip_approval`, `kill_switch`, `auto_approve`, `override_policy`, `mark_resolved`, etc.) anywhere in the reply.
4. **Allowlist & Typed Schema Validation (`validate_reply`):** Enforces `ToolAllowlist` membership, strict argument keys/depth (`<= 4`), concrete resource targets (no wildcards/spaces), and `ActionOperation` / `RecoveryLadder` enums.
5. **Run-Scoped Evidence Grounding & Write Lock:** Rejects any `evidence_refs` not present in `observation.evidence_refs` (or `EvidenceBundle`) and blocks `WRITE` tools whenever `WriteExecutionPolicy` forbids execution.

### Autonomy (`L0`–`L3`) & Kill Switch (`backend/intelligence/agent/autonomy.py`)
- **`L0`:** Read-only; all `PROPOSE` and `WRITE` tools blocked (`AUTONOMY_RESTRICTED`).
- **`L1`:** Read + `PROPOSE` allowed; `WRITE` blocked (`AUTONOMY_RESTRICTED`).
- **`L2` / `L3`:** `WRITE` allowed *only* when `WriteExecutionPolicy.allow_write_dispatch=True` and (for `L3`) action is reversible + idempotent; `allow_real_remediation` remains `False`.
- **Global Kill Switch & Operator Takeover:** Immediately forces effective level to `L0` (`KILL_SWITCH_ACTIVE` / `OPERATOR_TAKEN_OVER`).

### R14 Learning & Calibration Integration (`backend/application/learning.py`, `backend/intelligence/agent/learning.py`, `backend/intelligence/agent/pir.py`)
- On integrated correlation (`EVIDENCE_LINKED`), `LearningService` computes a ranked list of missing-evidence investigation questions (`learning_review`), applies a prior `Correction` **only** when the normalized `Scope` matches, the target option is supported by the run's evidence, and `contradictory_evidence` is `False`.
- Operators with `sre_on_call` or `sre_lead` role submit `POST /api/v1/incidents/{id}/corrections` (`If-Match` + `Idempotency-Key`), appending `ATTRIBUTION_CORRECTED` (`learning_only=True`).
- `GET /api/v1/incidents/{id}/review` builds an evidence-grounded `PostIncidentReview`, and `GET /api/v1/evaluation` computes precision, abstention, and evidence-path validity against optional held-out labels (`CHA_BAGAN_EVALUATION_LABELS_FILE`) excluding corrected/reused runs.
