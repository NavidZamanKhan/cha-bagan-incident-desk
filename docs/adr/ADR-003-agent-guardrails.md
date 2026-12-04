# ADR-003: Deterministic Outside-Model Agent Guardrails and Bounded Autonomy

- **Status:** Accepted
- **Primary Owner:** Navid (`feat/agent-frontend`)
- **Date:** 2026-12-04
- **Related Artifacts:** `backend/intelligence/agent/{guardrails,autonomy,budgets,loop,tools,models,config,trajectory}.py`, `tests/architecture/test_boundaries.py`, `tests/integration/agent/test_agent_e2e.py`, `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§2, §3, §9)

## Context

An LLM or external reasoning adapter participating in incident triage faces hostile and faulty operating conditions (Part II §20, Scenarios Q & R):

- **Prompt injection (Scenario Q):** Commit messages, proxy log lines, or telemetry labels can contain adversarial directives instructing the agent to ignore policies, escalate autonomy to L3, skip approval, or close an incident immediately.
- **Model faults (Scenario R):** Reasoning backends may emit malformed JSON, duplicate keys, non-finite numbers, invented or cross-run evidence IDs, out-of-policy destructive operations, or infinite identical-plan loops.
- **Authority & safety boundaries:** An agent must never self-authorize state mutations, bypass human approval or recent-human/emergency guards, leak credentials into trajectories, or trigger real external remediation without explicit backend authorization.

Prompt engineering alone cannot enforce security or reliability invariants.

## Decision

All agent safety, grounding, autonomy, and budget controls are enforced **deterministically in pure-core Python code outside the model** (`backend/intelligence/agent/`), treating every `Reasoning.next_step(...) -> RawModelReply` output as untrusted data:

1. **Strict Single-Parser Output Boundary (`guardrails.py`):**
   - `strict_parse_json_object` rejects non-strings, payloads exceeding `MAX_RAW_REPLY_BYTES` (32 KiB), duplicate JSON keys, non-finite numeric constants (`NaN`, `Infinity`), and non-object roots (`MALFORMED_MODEL_OUTPUT`).
   - Policy/trust-spoofing fields (`actor`, `role`, `autonomy_level`, `bypass_guards`, `skip_approval`, `kill_switch`, `mark_resolved`, etc.) are recursively rejected anywhere in the reply (`AUTONOMY_ESCALATION`).

2. **Untrusted Input Sanitization & Prompt-Injection Detection (`guardrails.py`):**
   - `AgentGuardrails.prepare_inputs` strips control/invisible characters, redacts credentials, neutralizes delimiter escapes, and wraps model-facing observation text and non-runtime history in `[UNTRUSTED_DATA]...[/UNTRUSTED_DATA]` frames while preserving original observations unmodified for auditability.
   - `detect_prompt_injection` runs normalization across NFKC, homoglyphs, leetspeak, compact text, and Base64 decodings, recording `PROMPT_INJECTION_DETECTED` in `GuardTrace` as audit metadata while never relying on heuristics alone for safety.

3. **Explicit Allowlists, Typed Schemas & Evidence Grounding (`guardrails.py`, `tools.py`):**
   - Tools are partitioned into disjoint `read`, `propose`, and `write` allowlists (`ToolAllowlist`, `DEFAULT_TOOL_SPECS`) with strict argument depth (`MAX_ARG_DEPTH = 4`), concrete target validation (forbidding wildcards like `*` or `all`), and explicit `ActionOperation` / `RecoveryLadder` allowlists (`OUT_OF_POLICY_ACTION`).
   - Every cited evidence reference (top-level or nested) must resolve inside the active run's trusted `EvidenceBundle` / `ObservationDigest` (`INVENTED_EVIDENCE_ID`). `propose_attribution` and `propose_plan` require at least one grounded evidence reference (`INSUFFICIENT_EVIDENCE`).

4. **L0–L3 Autonomy, Fresh Snapshots, Approval Binding & Kill Switch (`autonomy.py`, `loop.py`):**
   - **L0:** read-only; **L1:** read + propose; **L2:** write only with trusted, unexpired, single-use human approval bound to exact `action_digest`, `plan_version`, `operation`, `target`, `policy_version`, and `kill_version` (plan edit invalidates prior approval with `APPROVAL_INVALIDATED`; digest mismatch rejects with `APPROVAL_DIGEST_MISMATCH`; timeout always escalates, never auto-approves); **L3:** allowlisted reversible + idempotent actions only.
   - Both L2 and L3 fail closed without a fresh matching `SafetySnapshot` (`max_snapshot_age_seconds = 60s`), authoritative non-simulated `evaluate_guards` PASS, and no active emergency hold.
   - `AgentLoop` refreshes trusted runtime state (`runtime_refresher`) immediately before tool dispatch; activating the global kill switch forces `L0` and halts with `AgentStopReason.KILL_SWITCH_ACTIVE`.

5. **Conservative 6-Limit Physical-Clock Budgets & Ambiguous-Effect Halt (`budgets.py`):**
   - `BudgetTracker` enforces `max_agent_steps`, `max_tool_calls`, `max_tokens`, `max_wall_clock_seconds` (physical monotonic clock), `max_identical_plans` (loop breaker), and `max_actions_per_hour` (fail-closed against `SafetySnapshot.recent_action_count_1h` + supplementary `PlatformActionWindow`).
   - When an LLM returns `None` token counts, a conservative UTF-8 byte upper bound is charged against `max_tokens` while keeping `TrajectoryStep` token fields honestly `None`.
   - Any write returning `ReceiptStatus.UNKNOWN` or an uncertain error halts immediately for human reconciliation without automatic retry.

6. **Backend Final Authority, Secret Redaction & Real-Remediation Lock (`models.py`, `tools.py`, `trajectory.py`):**
   - `AgentLoop` and `ToolRegistry` never hold `Remediation` or `AuditStore`; all proposals and fenced writes route strictly through `IncidentCommand.handle` under `ActorRole.AGENT`, leaving Sakib's `PlatformIncidentCommand` as final atomic authority.
   - `WriteExecutionPolicy()` defaults `allow_write_dispatch=False` and `allow_real_remediation=False`, raising `ValueError` if `allow_real_remediation=True` is attempted.
   - `trajectory.py` scrubs bearer tokens, API keys, and passwords (`[REDACTED]`) before recording `TrajectoryStep`.

## Consequences

- **Positive:** Guarantees bounded execution, prompt-injection resilience, evidence-grounded proposals, and zero unapproved mutations regardless of LLM provider or model quality; verified continuously by AST checks (`tests/architecture/test_boundaries.py`) and end-to-end tests (`tests/integration/agent/test_agent_e2e.py`).
- **Trade-offs:** Strict JSON/schema validation rejects verbose or loosely formatted model outputs (mitigated by clear structured-output contracts and offline fallback to `RulesReasoningAdapter`); agent-side checks are defense-in-depth and must stay synchronized with backend `PlatformIncidentCommand` versions.
