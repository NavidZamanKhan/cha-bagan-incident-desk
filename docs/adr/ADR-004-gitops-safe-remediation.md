# ADR-004: GitOps-Safe Remediation, 9-Check Guard Chain, and Dual-Verdict Verification

- **Status:** Proposed — Drafted during pre-deadline architecture sprint for Sakib sign-off
- **Primary Owner:** Sakib (`feat/platform-recovery`)
- **Date:** 2026-12-04
- **Related Artifacts:** `backend/adapters/remediation/gitops.py`, `backend/adapters/remediation/simulated.py`, `backend/application/saga.py`, `backend/application/commands.py`, `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§2, §4, §5, §9)

## Context

Automated or assisted remediation in a GitOps-managed service mesh introduces severe operational hazards if executed naively:

- **Fighting controllers (Scenario G):** Patching live cluster objects while Argo CD `self_heal` is active or during a `deny_window` / sync window causes rapid 0.7%–14% error-rate flapping with exponential controller backoff.
- **Overwriting emergency human actions (Scenario F):** Reverting a 22-minute-old `EMERGENCY-` commit committed by an operator without explicit human sign-off can undo an intentional mitigation.
- **Premature closure / infinite retries (Scenarios H & M):** Declaring an incident resolved merely because a PR merged—or blindly retrying a revert when secondary retries sustain overload—masks unresolved customer impact (`cause_removed=true, symptom_resolved=false`).
- **Crash recovery during multi-step Git workflows:** A worker crash between creating a branch/PR and recording the receipt must reconcile provider state rather than opening duplicate PRs.

## Decision

1. **Graduated Recovery Ladder (`RecoveryLadder` vs. `ActionOperation`):**
   - Plans classify actions along the graduated ladder: `retry_with_backoff` → `refresh` → `circuit_break` → `fall_back` → `roll_back` → `quarantine` → `escalate`.
   - Every `PlannedAction` separates its ladder category from its concrete executor operation (`open_revert_pr`, `apply_simulated_action`, `request_review`), explicitly recording `idempotency_class`, `reversible`, `undo_description`, `radius`, `precondition`, `evidence_refs`, and canonical `digest`.

2. **GitOps Revert PR Saga (`backend/adapters/remediation/gitops.py`, `backend/application/saga.py`):**
   - Remediation mutates desired Git state via isolated, deterministic branches (`remediation/<sha256_prefix>`) and pull requests in allowlisted loopback Gitea repositories (`GitOpsConfig`), strictly validating relative POSIX paths, permitted config extensions (`.yaml`, `.yml`, `.json`), permitted leaf fields, and exact base SHA.
   - Every PR/commit carries a deterministic `Effect-Key: <effect_key>` marker for crash-safe `lookup()` reconciliation; no database transaction is held open during outbound Gitea calls.
   - **Reverse-order Saga compensation:** Before merge, compensation safely closes the PR and deletes the owned temporary branch; after merge, compensation never force-pushes or bypasses policy—it proposes a compensating PR subject to fresh guards and approval, holding for human review if conflicts arise.

3. **GitOps Controller & Sync-Window Guardrails:**
   - Before admitting or compensating a change, `SafetySnapshot.controller_state` and `Remediation.sync_status` are inspected against conflicting controller states (`conflict`, `controller_conflict`, `self_heal`, `self_heal_active`, `deny_window`, `reconciling`).
   - Any active `self_heal` contention or `sync_window` deny state refuses automatic mutation (`CONTROLLER_CONFLICT` / `SYNC_WINDOW`, HTTP 409) and escalates with controller evidence (Scenario G).

4. **Authoritative 9-Check `GuardTrace` Safety Chain:**
   - Every executable action is evaluated against an ordered 9-check `GuardTrace` (`evaluate_guards(action, snapshot, policy)`), re-evaluated atomically by `PlatformIncidentCommand` at dispatch:
     1. Global kill-switch and incident autonomy level (`L0`–`L3`)
     2. Human-change recency window (`RECENT_HUMAN_CHANGE`)
     3. Declared emergency-change hold (`EMERGENCY_HOLD`)
     4. Approval existence, trusted role, expiry, and exact digest/plan-version binding (`APPROVAL_REQUIRED` / `APPROVAL_DIGEST_MISMATCH`)
     5. Policy-version and kill-version freshness (`POLICY_VERSION_CHANGED` / `KILL_VERSION_CHANGED`)
     6. GitOps controller contention & `self_heal` / `sync_window` status (`CONTROLLER_CONFLICT` / `SYNC_WINDOW`)
     7. Target revision / base-SHA match against previewed diff (`STALE_VERSION`)
     8. Action reversibility, idempotency class, and blast-radius allowlist (`L3_REQUIRES_REVERSIBLE_IDEMPOTENT`)
     9. Platform-wide hourly action rate limit (`max_actions_per_hour`)
   - Unknown or missing guard inputs fail closed (`HOLD`/`REFUSE`); simulated traces (`simulated=True`) can never authorize execution.

5. **Independent Post-Action Dual-Verdict Verification (`Verification`):**
   - Verification tracks two distinct tri-state verdicts (`true` / `false` / `null`):
     - `cause_removed`: verified from desired vs. applied revision, field-level diff, and `SyncObservation` (`deployment_synced`).
     - `symptom_resolved`: verified independently over post-effect SLI intervals using identical R8 populations/exclusions, minimum sample volume/coverage, no new competing fault, and a continuous hold window (e.g., 3 complete 1-minute valid intervals over a 5-minute hold).
   - If `cause_removed=true` while `symptom_resolved=false` (Scenario M), disposition is `HOLD` (`CAUSE_REMOVED_SYMPTOM_PERSISTS`); the platform surfaces a held load-shedding/escalation step and refuses to loop on the already-applied revert.

6. **Explicit Human Closure Gate (`IncidentClosure`):**
   - Transitioning `VERIFYING → RESOLVED` requires both a valid `Verification` reference (`VERIFICATION_REQUIRED` 409 if missing/stale) and an authenticated human closure command recording `actor`, `rationale`, `config_version`, and server-computed `incident_budget` cost.

## Consequences

- **Positive:** Eliminates GitOps controller fights, protects emergency human interventions, supports crash-resumable PR workflows, and prevents false incident closures when symptoms outlive the root change.
- **Trade-offs:** Multi-step PR creation, CI verification, sync observation, and hold windows increase time-to-verify compared to direct cluster patches; real external remediation remains disabled by default (`WriteExecutionPolicy.allow_real_remediation = False`) until full live Gitea + guard wiring is promoted.
