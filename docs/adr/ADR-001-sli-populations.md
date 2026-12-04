# ADR-001: SLI Populations, Exclusions, Multi-Window Burn Rates, and Data Quality

- **Status:** Proposed — Drafted during pre-deadline architecture sprint for Tahmid sign-off
- **Primary Owner:** Tahmid (`feat/signals-domain`)
- **Date:** 2026-12-04
- **Related Artifacts:** `backend/domain/signals/sli.py`, `backend/domain/signals/models.py`, `backend/contracts/models.py`, `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§2, §5, §6)

## Context

Cha-Bagan Incident Desk evaluates service reliability over the Kolapata Pay service mesh, where both client-side (`reporter="source"`) and server-side (`reporter="destination"`) Envoy proxies emit request telemetry, and where canary traffic, mesh load-shedding, and automatic retries can severely distort naive raw error ratios:

- In **Scenario A/I/L**, distinguishing caller-side connection-pool exhaustion (`UO` / `upstream_rq_pending_overflow` at `reporter="source"`) from genuine application 503s visible at both reporters is essential to avoid misattributing mesh configuration faults to pods or upstream databases.
- In **Scenario B**, an isolated canary route fails heavily while user-visible production traffic remains within budget.
- In **Scenario C**, mesh local rate limiting sheds overload traffic; conflating intentional shedding with service failure misprices the user-visible SLI.
- In **Scenario D**, automatic retries amplify internal error counts (`upstream_rq_retry` / `upstream_rq_total`) relative to user-visible requests; charging the error budget on raw attempts overstates customer impact.
- In compact 5-minute replay fixtures, long-window (1h / 6h / 24h / 72h) history is absent and must never be fabricated as a clean zero-error baseline.

## Decision

1. **Separate Reporter Populations:**
   - User-visible availability and latency SLIs are computed over the **edge / user-visible request population** with explicit scope dimensions (`environment`, `service`, `route`, `reporter`, `subset`).
   - Source-reporter (`reporter="source"`) and destination-reporter (`reporter="destination"`) populations are preserved distinctly so evidence correlation can discriminate mesh-local rejections (`UO`, `RL`) from application failures observed at both proxies.

2. **Configurable, Auditable Exclusion Rules:**
   - Every exclusion rule (`ExclusionRule` in `backend/domain/signals/sli.py`) is explicit, versioned, toggleable, and evaluated deterministically against normalized `RequestObservation` rows:
     - Non-user traffic exclusions: health probes (`/livez`, `/readyz`), metrics scrapes (`/metrics`), and client-caused `4xx` responses (where policy defines server-side availability).
     - Mesh/traffic exclusions: active canary route (`canary-route` / `is_canary`), mesh local rate limiting (`mesh-local-rate-limit` / `mesh_rejected`), and retried attempts (`retried-attempt` / `attempt_number > 1`).
   - Both `raw` counts and `user_visible` counts are returned alongside per-rule removal counts (`removed_total`, `removed_bad`). Shed rate and retry amplification (`attempts_per_failed_request`, `load_amplification`) are reported separately rather than hidden inside the user-visible error budget.

3. **Counterfactual Attribution of Exclusions:**
   - For every active exclusion rule, the evaluator computes the counterfactual error rate without that rule (`ExclusionResult.rate_without_this_rule` / `CounterfactualSummary`) so operators can verify the quantitative effect of each rule and recompute SLIs immediately when objectives or rules change.

4. **Multi-Window Burn-Rate Ladder:**
   - Burn rate is dimensionless: `burn_rate = error_rate / (1 - objective)` (e.g., `0.142 / 0.001 = 142` for a `99.9%` objective).
   - Paging tiers pair a short confirmation window and a long sustained window (e.g., `5m` + `1h` fast burn, `30m` + `6h`, `2h` + `24h`, `6h` + `72h`).
   - A tier triggers a page **only when both required windows have valid measurements exceeding their thresholds**. If the short window is already below threshold (Scenario B), `page_decision` is `false` (`NO_FAST_PAGE`); if the short window exceeds threshold while the long window is absent (compact Scenario A/F), `page_decision` remains `null` until supplemental or live history is supplied.

5. **Strict `null` vs. `0` Quality Semantics:**
   - Every `SliEvaluation` carries `DataQuality` (`measured`, `partial`, `projected`, `unavailable`), `coverage`, and `BudgetBasis` (`measured`, `partial`, `projected`).
   - Missing denominators (`total == 0`), scrape gaps, or absent long windows emit JSON `null` (`None` in Python) paired with explicit `Gap` codes (e.g., `LONG_WINDOW_MISSING`)—never artificial `0` values.

## Consequences

- **Positive:** Prevents false pages on canary failures, intentional shedding, and retry storms; prevents synthetic history fabrication; makes every exclusion and objective change auditable and reproducible across regenerated fixture seeds.
- **Trade-offs:** Compact 5-minute fixtures naturally yield `quality="partial"` and `page_decision=null` on fast burn unless labeled supplemental 72h series are provided; UI and agent stages must handle `null` burn rates and `partial` quality honestly without coercing them to zero.
