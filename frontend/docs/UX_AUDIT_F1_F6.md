# Cha-Bagan Incident Desk — Operator UX Audit (Steps F1–F6)

**Scope Audited:** `frontend/src/` (`App.tsx`, `Layout.tsx`, `StatusStates.tsx`, `IncidentBadges.tsx`, `IncidentCard.tsx`, `IncidentList.tsx`, `ScenariosPage.tsx`, `IncidentDeskPage.tsx`, `SliPanel.tsx`, `ImpactPanel.tsx`, `TopologyView.tsx`, `EvidenceExplorer.tsx`, `AttributionPanel.tsx`, `TrajectoryPanel.tsx`, `AutonomyControls.tsx`, view-model stores, and `tokens.css`–`f6_autonomy.css`)

**Target Milestone:** Step F9 UX Polish (prioritizing **Scenario A**, followed by **Scenarios B, F, and M**)

**Constraint Alignment:** Every recommendation uses strictly existing backend/contract DTO fields (`IncidentView`, `SuppressedObservation`, `RunResponse`, `TrajectoryStep`, `EvidenceRef`, `KillSwitchState`, `PlatformHealth`) — **zero invented metrics, zero client-side recomputation, zero safety bypasses**.

---

## Executive Summary — Top 5 Highest-Leverage UX Upgrades Before 1:00 AM

The underlying F1–F6 architecture is unusually disciplined on safety invariants (strict `null` vs `0` fidelity, non-optimistic mutations, mode isolation, `If-Match`/`Idempotency-Key` hygiene). However, **the UI currently reads like a backend API test harness / generic admin panel rather than an operator command center.** Judges will spend 2–3 minutes clicking across 4 tabs, scrolling past stale developer roadmap notes, and decoding raw JSON and snake_case tokens to answer basic triage questions.

Executing these **5 highest-leverage upgrades** in F9 delivers ~80% of the judging UX lift:

1. **Add a 5-Second "Incident Command Brief" & Kill Stale Roadmap Placeholders (`IncidentDeskPage.tsx`):** Replace the 7-box `Unknown`-heavy scope grid and stale `"Step F4/F5/F6–F7 panel"` notes on Overview with a 4-slot command summary (**What's Broken** with `142x` burn, **Customer Impact**, **Likely Root Cause** with `attribution.reason` + primary diff, and **Next Action / Safety Gate** surfacing Scenario F's `HOLD` guards and Scenario M's `cause_removed` vs `symptom_resolved` split) plus direct tab jump links.
2. **Make Scenario B's Smart Suppression Self-Explanatory (`ScenariosPage.tsx`):** Scenario B currently prints `Exclusions Applied: 1` without showing *what* was excluded. Rendering `suppressed.sli.exclusions` (`active_canary`: removed `4,242` bad / `4,242` total) and burn (`0.70x` vs `14.4x` threshold → `No Page`) makes the judge immediately understand why Cha-Bagan refused to page.
3. **Wire Clickable Evidence Cross-Links & Auto-Select First Ref (`AttributionPanel.tsx`, `EvidenceExplorer.tsx`, `AutonomyControls.tsx`, `TrajectoryPanel.tsx`):** Turn dead monospace evidence chips (`mock-ev-A-chg`, `mock-ev-F-chg`) into clickable buttons that jump straight into `EvidenceExplorer` and fetch provenance immediately, and auto-select the first ref so the inspector never opens to an empty pane.
4. **Fix Command-Center Visibility & Ordering: Active Mode Toggle, Global Kill Switch & Trajectory First (`App.tsx`, `Layout.tsx`, `IncidentDeskPage.tsx`, `layout.css`):** Style `.btn-secondary[aria-pressed="true"]` (currently Mock/Live buttons look identical!), surface Global Kill Switch status & quick-jump in the topbar (removing hardcoded `"L1"`), and place **Active Plan Guardrails + AI Trajectory** *above* the Kill Switch/Autonomy config forms inside the 4th tab so Scenario A's investigation and Scenario F's refusal sit above the fold.
5. **Fix Inverted Diff Colors, Burn-Rate Table Cutoff & Plain-English SRE Glosses (`f5_evidence.css`, `SliPanel.tsx`, `layout.css`, `AutonomyControls.tsx`):** Fix the backwards diff colors (currently the *healthy* previous `200` is RED and the *broken* current `20` is GREEN!), widen `.main-content` + compact the 9-column burn table so `Page Decision` isn't clipped off-screen on 1366px laptops, and add plain-English labels for burn rate (`142x`), `null` (`Unknown ≠ 0`), `503 UO`, `L0–L3`, `Observed` vs `Inferred`, and ladder actions (`roll_back` → `Roll Back`).

---

## P0 — Demo-Critical (Coordinator MUST Fix in F9)

### P0-1. Incident Overview Fails the 5-Second Test & Shows Stale "Step F4–F7" Roadmap Notes
- **Location:** `frontend/src/pages/IncidentDeskPage.tsx:298–525`, `frontend/src/styles/dashboard.css:453–491`
- **Operator Problem:**
  1. Selecting Scenario A (`mock-inc-A`) or F (`mock-inc-F`) opens to a 7-box `Affected Scope` grid where 4 of 7 cells read `Unknown`, followed by 4 read-only summary cards whose footers still advertise unbuilt steps (`"Step F4 panel: full burn-rate tier breakdown..."`, `"Step F5 panel..."`, `"Steps F6–F7 panels..."`) even though those tabs exist right above them.
  2. **Key triage facts are missing from Overview:**
     - `SLI Summary` omits short-window burn (`142.0x`) and failure counts (`4,260 / 30,000`), showing only `Coverage`, `Tier Count: 1`, `Method`, `Objective`, `SLI Refs: 1`.
     - `Attribution Preview` omits `attribution.reason` (the actual plain-English summary) and the primary field diff (`maxConnections: 200 → 20`).
     - **Scenario F's active `HOLD` safety guards** (`RECENT_HUMAN_CHANGE`, `EMERGENCY_HOLD`) are completely invisible on Overview; operators see only `Plans Count: 1`, `Latest Approval State: pending`.
     - **Scenario M's split verdict** (`verification.cause_removed` vs `verification.symptom_resolved` + `remaining_gap`) is hidden — only raw `disposition` is displayed.
     - `Allowed Backend Actions (Read-Only)` renders inert snake_case chips (`request_review`) with no navigation cue.
- **Recommended Fix:**
  1. Remove all `.roadmap-note` developer text; replace each card footer with a clickable button (`Inspect SLI & Burn →`, `Inspect Root Cause & Evidence →`, `Open AI Trajectory & Guardrails →`) calling `setActiveTab(...)`.
  2. Add a top **Incident Command Brief** 4-card strip on Overview (populated verbatim from `incident`):
     - **What's Broken:** `scope.service` + `scope.route` (when non-null), `severity_reason`, and top tier `burn_short` vs `threshold` (e.g. `142x burn vs 14.4x threshold`).
     - **Customer Impact:** `impact.observed`, `impact.potential`, and `users_failed_requests`.
     - **Likely Root Cause:** `attribution.decision` badge + `attribution.reason` + top candidate `entity` and primary diff (`field: previous → current`).
     - **Next Action / Safety Gate:**
       - If any plan action has `guards.effective_decision !== "pass"` (Scenario F), show a high-contrast `HOLD / REFUSE` callout naming the guard `reason_code` (`RECENT_HUMAN_CHANGE`, `EMERGENCY_HOLD`), `required_role` (`sre_on_call`), and a button jumping directly to `trajectory_controls`.
       - If `incident.verification` is present (Scenario M), display **Cause Removed** (`Yes / No / Unknown`) and **Symptom Resolved** (`Yes / No / Unknown`) side-by-side plus `remaining_gap` (e.g., *"Cause removed, symptom persists — hold before closure"*).
       - Otherwise show plain-English `allowed_actions` plus a direct `"Run Bounded Investigation →"` button jumping to `trajectory_controls`.
  3. Collapse the 7-box `Affected Scope` grid into an inline tag strip in `detail-header` showing only populated scope dimensions (`env: prod`, `service: ledger-service`, `route: /v1/payments/authorize`, `cluster: prod-sylhet-1`), tucking unset (`null`) dimensions out of primary view.
- **Scenarios Benefiting Most:** **A, F, M** (primary demo entry screen).

---

### P0-2. Mock Fixtures / Live API Toggle Has No Active Visual State
- **Location:** `frontend/src/App.tsx:178–195`, `frontend/src/styles/layout.css:238–251`
- **Operator Problem:** Both `Mock Fixtures` and `Live API` buttons share `.btn-secondary` and set `aria-pressed`, but **no CSS rule styles `.btn-secondary[aria-pressed="true"]`**. Visually, both buttons look identically inactive — an operator or judge cannot tell which mode button is selected at a glance.
- **Recommended Fix:** Add explicit pressed-state styling in `layout.css`:
  ```css
  .btn-secondary[aria-pressed="true"] {
    background-color: var(--status-info-bg);
    border-color: var(--status-info-border);
    color: var(--status-info-fg);
    font-weight: 600;
  }
  ```
  Optionally add a `✓` indicator or segmented border wrapper around `[role="group"]` so active state is unmistakable via both text/weight and color.
- **Scenarios Benefiting Most:** **All (A, B, F, M)** — first visual impression on every screen.

---

### P0-3. Scenario B Suppressed Outcome Hides the Exclusion Rule & Burn Rate That Justify "No Page"
- **Location:** `frontend/src/pages/ScenariosPage.tsx:378–447`
- **Operator Problem:** After launching **Scenario B** (`Canary-only failure`), `ScenariosPage` displays `Decision: NO_FAST_PAGE`, `SLI Counts: 25740 / 18 / 25758`, and `Exclusions Applied: 1`. It **never renders `suppressed.sli.exclusions`** (`active_canary` removed `4,242` bad / `4,242` total requests) or **`suppressed.sli.tiers[0]`** (`burn_short: 0.698811x` vs `threshold: 14.4x`, `page_decision: false`), even though both arrays are already present in `SuppressedObservation`! A judge cannot verify *why* Cha-Bagan suppressed the page.
- **Recommended Fix:** Inside `.suppressed-observation-box` (`ScenariosPage.tsx:388–423`):
  1. Add a 1-line plain-English explanation header derived strictly from existing fields: *"No page opened: excluded traffic left user-visible burn below the fast-page threshold."*
  2. Render each exclusion from `suppressed.sli.exclusions` explicitly: rule name (`active_canary`), `removed_bad` (`4,242`), and `removed_total` (`4,242`).
  3. Render the primary tier burn vs threshold from `suppressed.sli.tiers[0]` (e.g., `Short burn: 0.70x vs 14.4x threshold → No Page`), preserving `null` long-window values as `Unknown` alongside `LONG_WINDOW_MISSING`.
- **Scenarios Benefiting Most:** **B** (core judging test for false-page suppression).

---

### P0-4. Evidence Refs Across Attribution, Guardrails & Trajectory Are Unclickable Dead Chips (and EvidenceExplorer Opens Empty)
- **Location:** `frontend/src/components/AttributionPanel.tsx:114–146, 336–343`, `frontend/src/components/EvidenceExplorer.tsx:35–98, 192–198`, `frontend/src/components/AutonomyControls.tsx:43–47`, `frontend/src/components/TrajectoryPanel.tsx:99–103`, `frontend/src/pages/IncidentDeskPage.tsx:550–564`
- **Operator Problem:**
  1. Every evidence reference chip (`mock-ev-A-met`, `mock-ev-A-log`, `mock-ev-A-chg`, `mock-ev-F-chg`) in `AttributionPanel`, `AutonomyControls`, and `TrajectoryPanel` is a static `<span>`/`<code>`. Operators cannot click a cited evidence ID to inspect it — they must scroll down to `EvidenceExplorer`, visually re-locate the ID in a second list, and click it manually.
  2. When opening the `Evidence & Root Cause` tab, `EvidenceExplorer`'s right-hand inspector renders an empty placeholder (`"Select an evidence reference"`) even though `allRefs` already has items ready to inspect.
- **Recommended Fix:**
  1. Lift a lightweight `requestedEvidenceRef: string | null` state into `IncidentDeskPage` and pass `onInspectEvidenceRef={(ref) => { setActiveTab("evidence_attribution"); setRequestedEvidenceRef(ref); }}` to `AttributionPanel`, `AutonomyControls`, and `TrajectoryPanel`.
  2. Render `f5-ref-chip` / `f6-ref-chip` as interactive `<button type="button">` controls with hover/focus affordances (`title="Inspect evidence provenance"`).
  3. In `EvidenceExplorer`, accept optional `requestedRef` (triggering `controller.inspectRef(requestedRef)` + `scrollIntoView({ behavior: "smooth", block: "nearest" })`) and **auto-select `allRefs[0]`** on mount/incident change when no ref is selected yet.
- **Scenarios Benefiting Most:** **A, F, M** (eliminates 2–3 clicks + scrolling per evidence audit).

---

### P0-5. AI Trajectory & Guardrails Tab Buries Investigation & Refusals Beneath Large Config Forms
- **Location:** `frontend/src/pages/IncidentDeskPage.tsx:566–586`, `frontend/src/components/AutonomyControls.tsx:213–552`
- **Operator Problem:** In the `AI Trajectory & Controls` tab, `AutonomyControls` renders *above* `TrajectoryPanel`. As a result, two tall multi-field forms (`Global Kill Switch` + `Incident Autonomy Level`) push both **Recovery Plan Action Guardrails** (Scenario F's `HOLD: RECENT_HUMAN_CHANGE`) and the **AI Agent Trajectory + "Run Bounded Investigation" button** (Scenario A's core AI demo) completely below the fold (~700px down).
- **Recommended Fix:**
  1. Reorder vertical hierarchy inside `trajectory_controls`:
     - **1st (Above the fold):** Active **Recovery Plan Action Guardrails** (when `actionGuards.length > 0`, e.g., Scenario F / M) so held/refused actions are unmistakable immediately.
     - **2nd:** **AI Agent Trajectory & Bounded Investigation** (`TrajectoryPanel`) so operators immediately see `"Run Bounded Investigation"` and chronological steps.
     - **3rd:** **Safety & Autonomy Controls** (`Incident Autonomy Level` + `Global Kill Switch`).
- **Scenarios Benefiting Most:** **A, F, M**.

---

### P0-6. Global Kill Switch Is Hardcoded in Topbar (`"L1"`), Visually Muted at `L0`, and Inaccessible Without Selecting an Incident
- **Location:** `frontend/src/App.tsx:162–170`, `frontend/src/components/Layout.tsx:45–49`, `frontend/src/components/StatusStates.tsx:48–53`
- **Operator Problem:**
  1. `App.tsx:162` sets `autonomyLevel={killSwitch?.kill_enabled ? "L0" : health ? "L1" : "L0"}`. It hardcodes `"L1"` even if an incident was confirmed at `L2`/`L3`, and `StatusStates.tsx:49` styles `"L0"` as neutral gray — failing to communicate emergency halt posture in the topbar!
  2. The crimson `killSwitchBanner` (`App.tsx:163–170`) spans every screen in mock mode (where `kill_enabled: true` by default) with **zero actionable button** to jump to Kill Switch controls.
  3. Because `AutonomyControls` only mounts inside a selected incident's 4th tab, an operator **cannot reach the Global Kill Switch at all** when on `Scenarios` or when the incident queue is empty!
- **Recommended Fix:**
  1. Add a dedicated topbar `Kill Switch` badge (`ACTIVE — L0` in `tone="critical"` vs `INACTIVE` in `tone="success"` vs `Unknown` in `tone="neutral"`) and clarify the autonomy badge label (`Kill-Switch L0` when active; `Default L1` or active incident's confirmed level when inactive — with `title` tooltip explaining L0–L3).
  2. Add a `"Manage Kill Switch"` button inside `.kill-switch-banner` (`App.tsx:164–169`) that navigates to the Command Desk's `trajectory_controls` tab (and scrolls to the Kill Switch card), or opens a lightweight Kill Switch modal/section accessible even with 0 incidents.
- **Scenarios Benefiting Most:** **All (A, F, M)** — directly addresses agentic kill-switch judging criterion.

---

### P0-7. Scenarios Page Duplicates Selection UI and Pushes `Launch Run` Below the Fold (18 Cards in Live Mode)
- **Location:** `frontend/src/pages/ScenariosPage.tsx:135–243`
- **Operator Problem:** `ScenariosPage` renders the full `.scenario-catalog-grid` (3 cards in mock, **18 cards A–R in live mode**) AND THEN renders a redundant `<select>` dropdown repeating all 18 scenarios below the grid, followed by `Reading`, `Seed`, and finally the `Launch Run` button at the bottom. On a 768px–900px laptop/projector, judges have to scroll past 18 cards just to click `Launch Run`.
- **Recommended Fix:**
  1. Move the **Launch Bar** (`Selected: A — Connection pool tightening (503 UO)` + primary **`Launch Run`** button + a compact inline `<details>` for optional `Reading` and `Seed`) **above** `.scenario-catalog-grid`, and remove the redundant `<select id="scenario-dataset-select">` dropdown.
  2. Fix invalid ARIA on `ScenariosPage.tsx:141–150`: never place `role="listitem"` directly on `<button>` (it overrides the button role for screen readers); wrap each `<button>` in `<div role="listitem">` matching `IncidentList.tsx:37–47`.
- **Scenarios Benefiting Most:** **A, B, F, M** (especially live mode with 18 scenarios).

---

### P0-8. Incomplete WAI-ARIA Tabs Pattern & Missing `role="tabpanel"` on Overview
- **Location:** `frontend/src/pages/IncidentDeskPage.tsx:276–296, 298–587`
- **Operator Problem:**
  1. The `Overview` tab panel (`lines 298–525`) is rendered in a React fragment `<>...</>` with **no `role="tabpanel"`, `id`, or `aria-labelledby`**.
  2. The 4 `<button role="tab">` elements lack `id`, `aria-controls`, roving `tabIndex={selected ? 0 : -1}`, and `ArrowLeft`/`ArrowRight`/`Home`/`End` keyboard navigation required by WAI-ARIA APG.
  3. The other 3 tabpanels (`lines 528, 551, 567`) lack `id` and `aria-labelledby` linking back to their tab.
- **Recommended Fix:**
  1. Add `id={`tab-${tab.id}`}`, `aria-controls={`panel-${tab.id}`}`, `tabIndex={selected ? 0 : -1}`, and an `onKeyDown` handler supporting `ArrowRight`, `ArrowLeft`, `Home`, and `End` (updating `activeTab` and focusing the target tab button).
  2. Wrap the `overview` branch in `<div id="panel-overview" role="tabpanel" aria-labelledby="tab-overview" className="desk-tab-stack">` and wire matching `id` + `aria-labelledby` on `slo_topology`, `evidence_attribution`, and `trajectory_controls`.
- **Scenarios Benefiting Most:** **All (A, B, F, M)** — accessibility & keyboard triage speed.

---

## P1 — High-Impact UX Polish (Coordinator SHOULD Fix in F9)

### P1-1. Backwards Color Semantics on Configuration Diff Chips (Broken Value Styled Green, Healthy Value Styled Red!)
- **Location:** `frontend/src/styles/f5_evidence.css:302–312`, `frontend/src/components/AttributionPanel.tsx:91–99, 310–331`
- **Operator Problem:** `.f5-diff-chip--previous` uses `--status-critical-*` (RED) and `.f5-diff-chip--current` uses `--status-success-*` (GREEN). In Scenario A (`tcp.maxConnections: 200 → 20`, `http1MaxPendingRequests: 1024 → 10`) and Scenario F (`200 → 20`), this renders the **healthy baseline (`200`) in RED** and the **fault-inducing current config (`20`) in GREEN**! Copying git-diff colors actively misleads incident responders.
- **Recommended Fix:**
  - Style `.f5-diff-chip--previous` with neutral baseline tokens (`--status-neutral-fg/bg/border`) and prefix/label `Was: 200`.
  - Style `.f5-diff-chip--current` with warning/changed tokens (`--status-warning-fg/bg/border`) and prefix/label `Now: 20` so operators immediately spot the suspected fault change without mistaking it for healthy green.
- **Scenarios Benefiting Most:** **A, F**.

---

### P1-2. Burn-Rate Tiers Table Overflows Horizontally & Workspace Cap Squeezes Detail Pane on 1280px–1440px Screens
- **Location:** `frontend/src/components/SliPanel.tsx:203–267`, `frontend/src/styles/layout.css:102–109`, `frontend/src/styles/dashboard.css:338–344`
- **Operator Problem:** `.main-content` is capped at `max-width: 1280px` (`layout.css:107`), while `.sidebar` takes `224px` and `.desk-list-pane` takes up to `370px`, leaving only **~610–650px** for the entire right-hand incident workspace! Inside that narrow pane, the 9-column `Multi-Window Burn-Rate Tiers` table clips columns 6–9 (`Long Burn`, `Threshold`, `Page Decision`, `Action`) off-screen behind a horizontal scrollbar — hiding the exact `142x` vs `14.4x` comparison and `Page Decision` badge!
- **Recommended Fix:**
  1. Increase `.main-content` `max-width` in `layout.css:107` to `1560px` (or `100%`) and tighten `.desk-grid` left column to `minmax(260px, 320px) minmax(0, 1fr)`.
  2. Consolidate the burn-rate table from 9 columns to **6 scannable columns**: `Tier & Windows`, `Short Burn (good / bad / total)`, `Long Burn (good / bad / total)`, `Threshold`, `Page Decision`, `Action`.
  3. Visually highlight any non-null burn rate `>= tier.threshold` with critical text emphasis (`--status-critical-fg`, `font-weight: 700`) so `142.0x` against `14.4x` stands out instantly.
- **Scenarios Benefiting Most:** **A, B, F, M**.

---

### P1-3. Missing Plain-English Glosses for Judge-Critical Technical Terms
- **Location:** `frontend/src/components/SliPanel.tsx:142–186, 204–266`, `frontend/src/components/AttributionPanel.tsx:72–75`, `frontend/src/components/AutonomyControls.tsx:524–531`, `frontend/src/components/IncidentBadges.tsx:90–101`, `frontend/src/components/TopologyView.tsx:28–43`
- **Operator Problem:** Judges and operators see dense raw tokens without plain-English context:
  - **Burn rate (`142x` vs `14.4x`):** No 1-line explanation that `142x` means burning the 30-day error budget 142× faster than sustainable.
  - **`null` vs `0` (`Unknown`):** When `burn_long`, `page_decision`, or `budget.spent` is `Unknown` due to `LONG_WINDOW_MISSING`, there is no inline note clarifying *"Unknown (`null`) means unmeasured/missing telemetry — never `0` or healthy."*
  - **Objective / Allowance / Coverage:** Raw decimals `0.999`, `0.001`, `1` require mental conversion instead of showing verbatim value + readable helper (`0.999 (99.9% SLO)`, `0.001 (0.1% budget)`, `1.0 (100% coverage)` — while strictly keeping `CauseCandidate.score` free of `%`!).
  - **`503 UO` / `http1_pending_overflow`:** Not explained in plain language (*"Envoy 503 UO = Upstream Overflow: caller connection/pending request pool exhausted"*).
  - **Gap codes (`LONG_WINDOW_MISSING`):** Printed raw in monospace (`IncidentBadges.tsx:95`) without plain-English meaning (*"1-hour history window missing — sustained multi-window burn cannot be confirmed"*).
  - **Recovery ladder enums (`roll_back`, `open_revert_pr`):** Contract §5 explicitly specifies *"UI shows ladder labels in plain English"*, yet `AutonomyControls.tsx:524–529` renders raw `roll_back` and `open_revert_pr`.
- **Recommended Fix:** Add a small pure lookup map (`src/state/plainEnglish.ts`) for known enum/gap glosses (falling back gracefully to the raw backend string for unknown values) and add a 1-line legend strip in `SliPanel` (`Burn rate` + `Unknown ≠ 0`) and `TopologyView` (`Observed = measured in scope; Inferred = deduced from attribution/plan`).
- **Scenarios Benefiting Most:** **A, B, F, M**.

---

### P1-4. Safety Refusals & Disabled Controls Lack Actionable "What To Do Next" Guidance
- **Location:** `frontend/src/components/AutonomyControls.tsx:260–318, 401–457, 516–549`, `frontend/src/components/AttributionPanel.tsx:387–438`, `frontend/src/components/StatusStates.tsx:99–114`
- **Operator Problem:**
  1. **Scenario F (`AutonomyControls.tsx:516–549`):** Plan action `open_revert_pr` shows `Effective: hold`, `RECENT_HUMAN_CHANGE`, and `EMERGENCY_HOLD`, but gives no clear operator guidance on the permitted safe path forward.
  2. **Disabled submit buttons fail silently (`AutonomyControls.tsx:308–317, 446–455`):** If an operator forgets either the audit rationale or the confirmation checkbox, the submit button sits disabled with zero hint explaining which input is missing.
  3. **Developer-jargon disabled banners (`AttributionPanel.tsx:403–406`):** Showing `"Controls Disabled (Backend Route Pending): POST /api/v1/incidents/{id}/attribution — OpenAPI contract route; pending backend wiring"` feels unfinished during a live demo rather than intentional governance.
  4. **Status badges lean heavily on color hue (`StatusStates.tsx:108–113`):** `hold`, `pending`, `partial`, and `degraded` all look identical amber pills; `completed`, `measured`, and `pass` all look identical green pills.
- **Recommended Fix:**
  1. Add an explicit **Safe Next Step** banner on any `hold`/`refuse` `GuardTrace` card: *"Automated action intentionally paused by safety guard. Review the cited change evidence and obtain named approval from required role (`sre_on_call`) — or escalate — before proceeding."* (Never suggests bypassing safety.)
  2. Beneath disabled Kill Switch / Autonomy submit buttons, show a dynamic 1-line checklist hint (e.g., *"Required to enable: enter audit rationale · check confirmation box"*).
  3. Add subtle non-color semantic glyphs (`aria-hidden="true"`) inside `StatusBadge` (`!` critical, `▲` warning/hold, `✓` success/pass, `●` info/active, `?` neutral/unknown) so `success`, `failure`, `waiting`, `blocked`, and `unknown` are unmistakable even in grayscale or projector glare.
  4. Rewrite `AttributionPanel` disabled banner copy in operator-friendly language (e.g., *"Attribution review is currently read-only until the live attribution review command endpoint is enabled"*, tucking the raw HTTP route into a subtle monospace sub-note).
- **Scenarios Benefiting Most:** **F, M** (safety refusal & governance showcase).

---

### P1-5. Excessive Raw JSON, Digests & Technical Boilerplate Above the Fold (Progressive Disclosure Needed)
- **Location:** `frontend/src/components/TrajectoryPanel.tsx:154–176`, `frontend/src/components/EvidenceExplorer.tsx:226–283`, `frontend/src/pages/ScenariosPage.tsx:459–494`, `frontend/src/components/AttributionPanel.tsx:230–264`
- **Operator Problem:**
  - `TrajectoryPanel.tsx:173–176` renders an open `<pre>` of `Redacted Arguments (JSON)` and a 4-cell metric grid (with `Input Tokens: Unknown` / `Output Tokens: Unknown` in mock mode!) on **every single step**, burying the reasoning summary and `GuardTrace`.
  - `AttributionPanel.tsx:230–276` repeats `Decision`, `Ranking Version`, and `Ranking Basis` (`deterministic_feature_order v1`) **three separate times** (header badge, summary grid, ranking notice, and every candidate score card).
  - `ScenariosPage.tsx:459–494` displays an 8-box technical metadata grid (`Clock Mode`, `Adapter Profile`, `Config Version`, etc.) fully expanded below the outcome banner.
  - Primary subtitles across `ScenariosPage.tsx:348`, `EvidenceExplorer.tsx:107`, and `AutonomyControls.tsx:205–207` read like API docs (`GET /api/v1/evidence/{ref}`, `If-Match`, `Idempotency-Key`) rather than command-center instructions.
- **Recommended Fix:**
  - In `TrajectoryPanel.tsx`: Keep `Step #`, tool name, `reasoning_summary`, `Step Error / Refusal`, and non-pass `GuardTrace` visible; wrap `Redacted Arguments (JSON)` + token/duration/result-ref metrics inside a collapsed-by-default `<details>` (`"Inspect step arguments & telemetry"`).
  - In `ScenariosPage.tsx`: Wrap `.detail-meta-grid` inside a collapsed `<details>` (`"Run provenance & configuration metadata"`).
  - In `AttributionPanel.tsx`: Remove duplicate `Decision`, `Ranking Version`, and `Ranking Basis` cells from the summary `<dl>` (show `Reviewer`, `Alternative Explanation`, and `Correction Ref` only when populated).
  - In `EvidenceExplorer.tsx`: Lead with a plain-English provenance sentence (`kind`, `entity_ref`, `quality`, `observed_at`), then tuck `Raw Digest`, `Run ID`, `Join Method`, and `Raw Payload Preview` into clean collapsible `<details>` (keeping raw JSON expanded only when `raw` exists, or one-click expandable).
  - Rewrite technical subtitles into plain operational phrasing while preserving `If-Match v{n}` and `Idempotency-Key` in mutation confirmation/retry lines where audit visibility matters.
- **Scenarios Benefiting Most:** **A, F, M**.

---

### P1-6. Incident Queue Cards Lead With Opaque IDs & Zero-Count Clutter Instead of Triage Signals
- **Location:** `frontend/src/components/IncidentCard.tsx:16–54`, `frontend/src/styles/dashboard.css:239–296`
- **Operator Problem:** Every queue card leads with `mock-inc-A` instead of `ledger-service · /v1/payments/authorize`, wraps 3 full prefixed status pills (`Lifecycle: ATTRIBUTED`, `Processing: completed`, `Decision: pending`) inside a narrow column, hides `impact.observed`, and prints zero-value noise (`Degraded: 0`, `Plans: 0`) on every card.
- **Recommended Fix:**
  1. Lead line 1 with **Severity badge + Service** (and Route if present), putting `incident_id` as a smaller monospace tag.
  2. Display a single-line truncated summary of `impact.observed` (fallback: `severity_reason`) directly on the card so judges can distinguish Scenario A (`ATTRIBUTED`) vs Scenario F (`AWAITING_APPROVAL` — emergency hold) before clicking.
  3. On compact cards, always show `lifecycle` badge; only show `processing` when `!== "completed"`, and only show `Gaps` / `Degraded` / `Plans` chips when their count is `> 0`.
  4. Use `aria-current={selected ? "true" : undefined}` (instead of `aria-pressed`) for single-select master-detail navigation clarity.
- **Scenarios Benefiting Most:** **A, F, M**.

---

### P1-7. Cross-Panel Redundancy (6× Mode Labels, 3× Gaps Notices, 2× Scope Grids)
- **Location:** `frontend/src/App.tsx:161, 198–203`, `frontend/src/pages/IncidentDeskPage.tsx:166–168, 258–274, 300–334`, `frontend/src/components/ImpactPanel.tsx:34, 80–120`, `frontend/src/components/SliPanel.tsx:127–140, 182–185`, `frontend/src/components/TopologyView.tsx:46–51`, `frontend/src/components/EvidenceExplorer.tsx:116–119`, `frontend/src/components/AutonomyControls.tsx:210`
- **Operator Problem:**
  - `MOCK MODE` / `LIVE API` is repeated up to **6 times simultaneously** on one screen (topbar, mode banner, desk filter meta, EvidenceExplorer, AutonomyControls, TrajectoryPanel).
  - `Affected Scope` (7–8 stat boxes, mostly `Unknown`) is duplicated identically in `Overview` and `ImpactPanel`.
  - `Gaps` / `Degraded Sources` banners appear permanently above the tabs AND again inside `SliPanel` and `TopologyView`.
  - `SLI Refs` count appears both as a header badge and as a stat box in `SliPanel`.
- **Recommended Fix:** Keep Mode indicator in the topbar + top mode banner only; keep full populated Scope as a compact inline strip in `detail-header` (removing duplicate 8-box grids from Overview and ImpactPanel); remove duplicate `SLI Refs Count` stat box in `SliPanel` and duplicate `SeverityIndicator` in `ImpactPanel`.
- **Scenarios Benefiting Most:** **A, F, M** (major visual decluttering & command-center polish).

---

### P1-8. TopologyView Displays Three Disconnected Lists Instead of a Scannable Dependency Flow
- **Location:** `frontend/src/components/TopologyView.tsx:53–188`, `frontend/src/styles/f4_sli.css:278–359`
- **Operator Problem:** Operators must mentally join three separate sections (`Affected Routes`, flat `Reported Entities` grid, and a 5-column `Dependency Edges` table with snake_case `observed_route_target` / `inferred_attribution_target`) to see the simple causal chain `Route → Service → Suspected Target`.
- **Recommended Fix:** Using the exact `graph.nodes` and `graph.edges` already returned by `buildTopologyGraph` (zero new libraries, zero fabricated edges), render a 3-column CSS **Observed → Inferred Flow Strip** (`Routes [Observed]` `→` `Service & Infra [Observed]` `→` `Suspected / Planned Targets [Inferred]`), humanize edge labels (`observed_route_target` → `routes to`, `inferred_attribution_target` → `suspected cause`, `inferred_plan_target` → `remediation target`), and place the full `Dependency Edges` audit table in a collapsible `<details>` below.
- **Scenarios Benefiting Most:** **A, F, M**.

---

### P1-9. Bootstrap Platform/Kill-Switch Errors Are Silently Swallowed on Desk & Scenarios Pages
- **Location:** `frontend/src/App.tsx:212–219`
- **Operator Problem:** `App.tsx:212` gates the bootstrap `ErrorBanner` behind `&& isPlaceholderSection`. In `live` mode, if `/api/v1/platform` or `/api/v1/controls/kill-switch` fails while the operator is on `Command Desk` or `Scenarios`, the error is completely hidden — leaving `Kill Switch` silently `Unknown` with no explanation or Retry button!
- **Recommended Fix:** Render a compact, non-blocking warning/error strip with `Retry` whenever `!loading && apiError` occurs on *any* section (not just `isPlaceholderSection`), so live backend control/health probe failures are always transparent and recoverable.
- **Scenarios Benefiting Most:** **All live-mode demos**.

---

### P1-10. Internal Sprint Labels ("Step F2 / F4 / F8") Leak Into User-Facing Copy
- **Location:** `frontend/src/App.tsx:45–54`, `frontend/src/pages/IncidentDeskPage.tsx:383–386, 468–471, 510–513`
- **Operator Problem:** User-visible descriptions literally reference internal task IDs (`"will be wired in Step F8"`, `"active via Step F2"`, `"Step F4 panel"`), which immediately breaks command-center immersion for judges.
- **Recommended Fix:** Scrub all `"Step F*"` / internal roadmap phrasing from every rendered string across `App.tsx` and `IncidentDeskPage.tsx`.
- **Scenarios Benefiting Most:** **All**.

---

## P2 — Nice-to-Have / Post-Judging Polish

### P2-1. Contrast Polish on Small Badge Prefixes (`opacity: 0.75`)
- **Location:** `frontend/src/styles/layout.css:153–156`
- **Operator Problem:** `.status-badge-prefix { opacity: 0.75; }` reduces contrast of 12px prefixed text on semi-transparent status pills (e.g., `tone-info` and `tone-warning`) to borderline WCAG AA (~4.2:1) on lower-contrast projectors.
- **Recommended Fix:** Increase `.status-badge-prefix` opacity to `0.9` (or use `var(--text-secondary)` / `font-weight: 500` without dimming below 4.5:1).
- **Scenarios Benefiting Most:** **All**.

---

### P2-2. Responsive Breakpoint Mismatch Crushes Split Panes at 961px–1150px
- **Location:** `frontend/src/styles/layout.css:265`, `frontend/src/styles/dashboard.css:736`, `frontend/src/styles/f4_sli.css:363`, `frontend/src/styles/f5_evidence.css:576`, `frontend/src/styles/f6_autonomy.css:502`
- **Operator Problem:** `layout.css` stacks the sidebar at `900px`, while all page grids stack at `960px`. On 1024px tablets or half-screen judging windows (`961px–1150px`), the 224px sidebar + 290px incident list leaves only ~450px for 2-column summary cards and autonomy forms.
- **Recommended Fix:** Collapse `.desk-grid`, `.summary-cards-grid`, `.f6-controls-grid`, and `.f4-two-col` to single-column at `max-width: 1120px` (keeping `900px` for shell sidebar collapse).
- **Scenarios Benefiting Most:** **All** (split-screen demo resilience).

---

### P2-3. Compact Timestamp Formatting & Filter Bar Density
- **Location:** `frontend/src/components/IncidentCard.tsx:47`, `frontend/src/pages/IncidentDeskPage.tsx:85–174, 248–250`, `frontend/src/components/SliPanel.tsx:161–169`
- **Operator Problem:** Full millisecond ISO strings (`2026-12-04T17:39:33.123Z`) clutter compact cards and the desk filter bar, and the 2-row filter bar consumes ~120px of top viewport height even with 2 incidents.
- **Recommended Fix:** Format timestamps cleanly (`2026-12-02 20:05:00 UTC`, preserving raw RFC3339 in `title` tooltip), collapse the filter bar into a single compact toolbar row, and hide `Reset Filters` unless `hasActiveFilters` is true.
- **Scenarios Benefiting Most:** **A, F, M**.

---

### P2-4. Focus Management & Power-Operator Keyboard Shortcuts
- **Location:** `frontend/src/App.tsx:143–146`, `frontend/src/pages/IncidentDeskPage.tsx:131–138, 242`
- **Operator Problem:** Navigating from `ScenariosPage` (`Open in Command Desk`) leaves keyboard focus at the top of the document instead of the opened incident header; keyboard-only triage lacks quick search focus (`/`).
- **Recommended Fix:** Focus `#detail-incident-heading` (`tabIndex={-1}`) when transitioning from `Scenarios` to an opened incident, and optionally bind `/` (when not typing in an input) to focus `#desk-query-filter`.
- **Scenarios Benefiting Most:** **A, F**.

---

## Scenario A / B / F / M Operator Journey Walkthrough Friction Table

Measured from opening the app to completing full operator comprehension + primary verification action:

| Scenario & Operator Goal | Current Journey (Before F9) | Clicks / Scrolls Before | Optimized Journey (After F9 P0+P1 Fixes) | Clicks / Scrolls After | Primary Fixes Driving Gain |
|---|---|---|---|---|---|
| **Scenario A** — Launch A, understand 503 UO / `142x` burn / `200→20` diff, inspect evidence `mock-ev-A-chg`, run bounded investigation | 1) Click `Scenarios` → 2) Click card A → *(scroll past cards)* → 3) Click `Launch Run` → 4) Click `Open in Command Desk` → *(Overview hides `142x`, `reason`, diff)* → 5) Click `SLO, Impact & Topology` → *(h-scroll burn table)* → 6) Click `Evidence & Root Cause` → *(scroll down to Explorer)* → 7) Click `mock-ev-A-chg` → 8) Click `AI Trajectory & Controls` → *(scroll past Kill Switch & Autonomy forms)* → 9) Click `Run Bounded Investigation` | **9 clicks** + **4 heavy scrolls** (3 tabs required just to answer basic 4 questions) | 1) Click `Scenarios` → 2) Click card A + click top `Launch Run` → 3) Click `Open in Command Desk` → **5-second Overview Command Brief immediately answers all 4 questions** (`142x`, 14.2% failed, `200→20` diff, next action) → 4) Click `"Inspect Root Cause & Evidence"` → click `mock-ev-A-chg` chip directly (auto-focused in Explorer) → 5) Click `"Run Bounded Investigation →"` (now above the fold) | **6 clicks** (**0 blind scrolls**; **0 extra clicks** for 5-second triage!) | P0-1, P0-4, P0-5, P0-7, P1-1, P1-2 |
| **Scenario B** — Launch B, confirm smart no-page suppression (`active_canary` excluded `4,242` bad, burn `0.70x` < `14.4x`) | 1) Click `Scenarios` → 2) Click card B → *(scroll to form)* → 3) Click `Launch Run` → *(Sees only `Exclusions Applied: 1` and `25740/18/25758` — **cannot see rule name `active_canary`, `4,242` removed, or `0.70x` burn anywhere in UI!**)* | **3 clicks** + **dead end** (missing proof of why suppressed) | 1) Click `Scenarios` → 2) Click card B + top `Launch Run` → **Suppressed banner immediately displays `active_canary` (-4,242 bad / -4,242 total), `0.70x` vs `14.4x` threshold (`No Page`), and plain-English reason** | **3 clicks** (**100% immediate comprehension**) | P0-3, P0-7, P1-3 |
| **Scenario F** — Inspect emergency change hold, understand `RECENT_HUMAN_CHANGE` + `EMERGENCY_HOLD`, verify `sre_on_call` path & evidence | 1) Select `mock-inc-F` in queue *(must guess which card is F from `mock-inc-F` ID)* → *(Overview hides both `HOLD` guards!)* → 2) Click `AI Trajectory & Controls` → *(scroll ~700px past Kill Switch + Autonomy forms)* → 3) Read `Recovery Plan Action Guardrails` *(no safe next-step guidance; `mock-ev-F-chg` unclickable)* → 4) Click `Evidence & Root Cause` → 5) Scroll & click `mock-ev-F-chg` | **5 clicks** + **3 scrolls** (safety hold invisible on Overview) | 1) Queue card immediately shows `SEV-1 · ledger-service · AWAITING_APPROVAL` + observed impact → click card → **Overview Command Brief immediately highlights `HOLD: RECENT_HUMAN_CHANGE & EMERGENCY_HOLD` + safe next step (`sre_on_call`)** → 2) Click `"Inspect Guardrails & Trajectory"` (Guardrails sit at top of tab) → 3) Click `mock-ev-F-chg` chip directly to inspect emergency commit evidence | **3 clicks** (**0 blind scrolls**; immediate safety clarity) | P0-1, P0-4, P0-5, P1-4, P1-6 |
| **Scenario M** — Verify *"cause removed, symptom persists"* (`cause_removed: true`, `symptom_resolved: false`), inspect held load-shedding guard | 1) Open Scenario M incident → *(Overview shows only `Verification Disposition: hold` — hides `cause_removed` vs `symptom_resolved` entirely!)* → 2) Hunt across `SLO`, `Evidence`, `AI Trajectory & Controls` *(scroll past forms to see held load-shedding plan guard)* | **4+ clicks** + **incomplete visibility** (two verdicts never surfaced!) | 1) Open Scenario M incident → **Overview Command Brief displays `Cause Removed: Yes` vs `Symptom Resolved: No` + `remaining_gap` + held load-shedding guard banner** → 2) Click `"Open Guardrails & Trajectory"` to inspect non-looping trajectory & held step above the fold | **2 clicks** (**0 blind scrolls**; two verdicts unmistakable) | P0-1, P0-5, P1-3, P1-4 |

---

## Implementation Safety Guardrails for F9 Execution

- **Do NOT alter any API contract, store safety invariant, or test assertion** (`null` must always remain `"Unknown"`, `CauseCandidate.score` must NEVER show `%`, live mode must NEVER fall back to mock, mutations must remain strictly non-optimistic with `If-Match` and single-attempt `Idempotency-Key`).
- **Keep pure view-model helpers pure** (zero JSX/React imports in `frontend/src/state/*.ts` so Node v26 native TypeScript unit tests continue passing cleanly).
- **Use only CSS tokens from `tokens.css`** (zero hardcoded hex colors).
