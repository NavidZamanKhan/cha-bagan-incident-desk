# ADR-002: Dual-Clock Architecture (Replay Event Clock vs. Physical Monotonic Clock)

- **Status:** Proposed — Drafted during pre-deadline architecture sprint for Tahmid sign-off
- **Primary Owner:** Tahmid (`feat/signals-domain`)
- **Date:** 2026-12-04
- **Related Artifacts:** `backend/contracts/clock.py`, `backend/contracts/ports.py`, `backend/intelligence/agent/budgets.py`, `backend/intelligence/agent/autonomy.py`, `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§2, §5, §9)

## Context

Cha-Bagan Incident Desk operates in two modes: **historical fixture replay** (`ClockMode.REPLAY`, where incidents occur on past dates such as `2026-12-02T20:00:00Z`–`20:05:00Z` or `2026-12-03T02:05:00Z`) and **live operation** (`ClockMode.LIVE`). Using a single wall-clock source for both incident analysis and runtime control causes immediate failures:

- Checking human-change recency against `datetime.now()` during a replay of Scenario F would compute days of age instead of the true 22-minute age between `01:43` and `02:05`, falsely bypassing the `RECENT_HUMAN_CHANGE` guard.
- Conversely, governing agent wall-clock timeouts (`max_wall_clock_seconds`), approval expiry, snapshot freshness, or PostgreSQL outbox worker leases with frozen replay event time would prevent timeouts and leases from ever expiring.
- Compact fixture request rows store timestamps as integer seconds relative to `window.start`, not Unix epoch seconds, and live observability backends (Prometheus/Loki/Tempo) may require time-shifted ingestion windows.

## Decision

1. **Explicitly Separate `Clock` Port Methods (`backend/contracts/ports.py`, `backend/contracts/clock.py`):**
   - **Physical / runtime time:**
     - `now_utc() -> str`: UTC RFC 3339 wall-clock timestamp for audit `recorded_at`, `SafetySnapshot.evaluated_at`, approval `expires_at`, and lease calculations.
     - `monotonic_elapsed() -> float`: strictly monotonic physical seconds for `BudgetTracker` elapsed wall-clock deadlines (`max_wall_clock_seconds`), step `duration_ms`, and `PlatformActionWindow` rolling 1-hour counters.
   - **Incident / replay event time:**
     - `event_now(context: RunContext) -> str`: authoritative incident decision timestamp (driven by `SimulationClock._event_dt` or `RunContext.as_of`).
     - `offset_to_event_time(window_start: str, offset_s: int) -> str`: deterministic conversion of compact fixture relative offsets into UTC RFC 3339 `observed_at` timestamps.

2. **Two Interchangeable Clock Implementations:**
   - `SystemClock`: production clock backed by `datetime.now(timezone.utc)` and `time.monotonic()`, while preserving `RunContext.as_of` for `event_now`.
   - `SimulationClock`: deterministic virtual clock with independent `advance_physical(seconds)` and `advance_event(seconds)` controls (rejecting negative backward steps), enabling reproducible unit, integration, and timeout tests without `sleep()`.

3. **Strict Domain vs. Infrastructure Clock Assignment:**
   - **Event time governs:** SLI `[start, end)` intervals, burn-rate windows, `EventEnvelope.occurred_at`, human-change recency guards (Scenario F), and post-remediation verification hold intervals (`hold_start` / `hold_end`).
   - **Physical / database time governs:** `EventEnvelope.recorded_at`, PostgreSQL outbox `lease_until` (using DB `now()`), agent `max_wall_clock_seconds` & step `duration_ms`, `SafetySnapshot` staleness (`max_snapshot_age_seconds = 60s`), and human approval expiration windows (`timeout_minutes`).

4. **Preserve Both `original_window` and `mapped_window`:**
   - `Run` and `QueryRef` record both `original_window` (the verbatim source/fixture time range) and `mapped_window` (the time range mapped into a live backend when replaying into Prometheus/Loki/Tempo). Drill-down queries and evidence provenance always expose both bounds without overwriting source timestamps.

5. **Deterministic Seed Replay:**
   - `Run` records `dataset_ref`, `reading`, `seed`, `source_hash`, and `clock_mode`. Because all pure-core modules receive `Clock` and `RunContext` via dependency injection (never calling `time.time()` or `datetime.now()` directly for domain decisions), replaying fixtures regenerated with any `--seed` yields deterministic SLI, guard, and trajectory outputs.

## Consequences

- **Positive:** Eliminates replay-vs-wall-clock bugs in human-recency and verification-hold guards; guarantees agent timeouts and DB leases remain live during historical replays; enables fast, flake-free deterministic tests.
- **Trade-offs:** Callers and adapters must consciously choose `event_now` vs. `now_utc`/`monotonic_elapsed` at every boundary, and tests must verify that advancing event time does not bypass physical wall-clock budgets (and vice versa).
