# Cha-Bagan Incident Desk — Generative Incidents & AI Frontend Handoff (G1–G9)

**Target Owner:** Tahmid (Frontend & Signals)  
**Backend Branch:** `feat/generative-ai`  
**Status:** G1 contract published immediately; G3–G8 contracts and actual `TestClient`-captured JSON responses will be appended incrementally as each feature completes.

---

## 1. Provenance Distinction (Mandatory UI Rule)

Every incident, run, brief, analytics response, and evidence record explicitly identifies its telemetry source:

- `"synthetic_generated"` (`scope.environment = "synthetic-generated"`, `adapter_profile = "synthetic-generated"`, `reading = "supplement"`): Dynamically generated synthetic telemetry processed through the real SLI, impact, correlation, and agent pipelines.
- `"fixture"` (`scope.environment = "fixture-replay"`, `adapter_profile = "fixture-corrected"`, `reading = "corrected"`): Predefined organizer scenario fixture.
- `"live"`: Live production/OTLP telemetry (when mounted).

UI badges MUST clearly distinguish **Synthetic Generated** from **Fixture Replay** and **Live Production**.

---

## 2. G1 — Parameterized Synthetic Incident Generation Contract

### `GET /api/v1/synthetic/catalog` (Public Read-Only)

Returns supported target services, failure mechanisms, and parameter bounds so the UI never hardcodes limits:

```ts
export interface SyntheticCatalogResponse {
  provenance: "synthetic_generated";
  supported_services: Array<{
    id: string;           // "ledger-service" | "kyc-service" | "fx-rates-service"
    edge_service: string; // "payments-api"
    mechanisms: string[];
  }>;
  mechanisms: Array<{
    id: string;           // "connection_pool_exhaustion" | "canary_regression" | "retry_amplification"
    label: string;
    description: string;
  }>;
  limits: {
    request_volume: { min: number; max: number; default: number }; // 100 .. 60000
    failure_rate: { min: number; max: number; default: number };   // 0.0 .. 1.0
    duration_s: { min: number; max: number; default: number };     // 300 .. 3600
    seed: { min: number; max: number };                            // 0 .. 2147483647
  };
}
```

### `POST /api/v1/synthetic/incidents` (`202 Accepted` — Bearer Auth Required)

- **Headers:**
  - `Authorization: Bearer <token>` *(required — obtained from `POST /api/v1/session`; missing/invalid returns `403 FORBIDDEN`)*
  - `Idempotency-Key: <string <= 256 chars>` *(recommended; duplicate key + same payload replays with `replayed: true`; duplicate key + different payload returns `409 IDEMPOTENCY_CONFLICT`)*

```ts
export interface SyntheticIncidentRequest {
  target_service: "ledger-service" | "kyc-service" | "fx-rates-service";
  mechanism: "connection_pool_exhaustion" | "canary_regression" | "retry_amplification";
  request_volume: number; // integer 100 .. 60000
  failure_rate: number;   // float 0.0 .. 1.0
  duration_s: number;     // integer 300 .. 3600
  seed?: number | null;   // optional integer 0 .. 2147483647 (server generates if omitted)
}

export interface SyntheticIncidentResponse {
  id: string;             // unique run_id: "run-syn-..."
  incident_id: string;    // "inc-run-syn-..."
  provenance: "synthetic_generated";
  telemetry_source: "synthetic_generated";
  dataset_ref: string;    // "synthetic/run-syn-..."
  reading: "supplement";
  clock_mode: "replay";
  adapter_profile: "synthetic-generated";
  source_hash: string;    // sha256 digest of generated telemetry
  config_version: string;
  seed: number;
  status: string;
  provisional: boolean;
  replayed: boolean;
  parameters: {
    target_service: string;
    edge_service: string;
    mechanism: string;
    request_volume: number;
    failure_rate: number;
    duration_s: number;
    seed: number;
  };
  original_window: { start: string; end: string; step_s: number | null };
  mapped_window: { start: string; end: string; step_s: number | null };
  sli_summary: Record<string, unknown> | null;
  impact_summary: {
    severity: "SEV-1" | "SEV-2" | "SEV-3" | "UNATTRIBUTED";
    severity_reason: string;
    observed: string;
    potential: string;
    users_failed_requests: number | null;
    attempts: number | null;
    merchant_count: number | null;
    amplification: number | null;
    affected_routes: string[];
  } | null;
  pipeline: Record<string, unknown>;
  learning_review: Record<string, unknown> | null;
  store_mode: string;
}
```

- **Error Responses (Canonical `ErrorBody` `{ error, message, detail }`):**
  - `403 FORBIDDEN`: missing or invalid bearer token.
  - `409 IDEMPOTENCY_CONFLICT`: `Idempotency-Key` reused with different parameters.
  - `422 INVALID_FIELD`: unsupported service/mechanism, out-of-bounds volume/rate/duration/seed, or unknown fields.

---

## 3. G3 — Read-Only Incident Brief (`GET /api/v1/incidents/{incident_id}/brief`)

Strictly deterministic, read-only (`GET` never calls an LLM or mutates state).

```ts
export interface IncidentBriefResponse {
  incident_id: string;
  run_id: string;
  provenance: "synthetic_generated" | "fixture" | "live";
  generated_by: "deterministic";
  as_of: string;
  version: number;
  problem: string;
  impact: string;
  cause: string;
  uncertainty: string[];
  next_action: string;
  evidence_refs: string[];
}
```

**Actual Captured Response (`TestClient`):**
```json
{
  "incident_id": "inc-run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
  "run_id": "run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
  "provenance": "synthetic_generated",
  "generated_by": "deterministic",
  "as_of": "2026-12-04T23:11:47Z",
  "version": 6,
  "problem": "SEV-1 incident in synthetic-generated, service=payments-api (lifecycle=DETECTED). Measured SLI: 140/1000 bad requests (860 good); tier tier-1 short burn 140.0x vs threshold 14.4x; 3 exclusion(s) applied.",
  "impact": "Observed: Internal 140/1000 attempts failed (14.00%); user-visible 140/1000 (14.00%).; Potential: 30-day budget gone in about 0.2 days at this rate; failed requests=140; attempts=1000; amplification=1.0x",
  "cause": "Root cause not yet attributed (ATTRIBUTOR_UNAVAILABLE)",
  "uncertainty": [
    "ATTRIBUTOR_UNAVAILABLE: root cause attribution is not yet confirmed.",
    "Gap: INVESTIGATION_ENGINE_PENDING",
    "Missing long burn window (burn_long is None)."
  ],
  "next_action": "Continue read-only evidence collection to resolve ATTRIBUTOR_UNAVAILABLE and confirm root cause before proposing a recovery plan for human approval.",
  "evidence_refs": [
    "sli-run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
    "ev-run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07-metric-MET-SYN-1"
  ]
}
```

---

## 4. G4 — Authenticated Incident-Scoped Interactive Investigation (`POST /api/v1/incidents/{incident_id}/investigate`)

- **Auth:** Requires `Authorization: Bearer <token>` (`sre_on_call`, `sre_lead`, `mesh_owner`, `service_owner`, `manager`). Returns `403 FORBIDDEN` if unauthenticated.
- **Request Body (Optional, `extra="forbid"`):**
```ts
export interface InvestigateRequest {
  question?: string | null; // max 500 chars; framed as untrusted input through AgentGuardrails
  focus?: "all" | "metrics" | "logs" | "traces" | "changes";
}
```

**Actual Captured Response (`TestClient` with `rules` fallback, L0 kill switch active):**
```json
{
  "incident_id": "inc-run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
  "run_id": "run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
  "stop_reason": "completed",
  "kill_switch_active": true,
  "autonomy_level": "L0",
  "budget_used": {
    "steps": 4,
    "tool_calls": 3,
    "tokens": 0,
    "wall_clock_seconds": 0.0035893,
    "actions_this_hour": 0
  },
  "proposal_refs": [],
  "trajectory_count": 4,
  "real_remediation_enabled": false,
  "reasoning_adapter": "rules",
  "reasoning_model": "deterministic-rules-v1",
  "fallback_used": false,
  "provider_failures": [],
  "causal_explanation": "Read-only triage complete with explicit gaps.",
  "recommended_actions": [
    "Global kill switch (L0) is active: review read-only evidence before lifting L0 via an authorized lead."
  ],
  "question": "Which config change preceded the 503 overflow?",
  "focus": "changes",
  "requested_by": "sre-oncall-1"
}
```
> **AI State Guidance for UI:** Display `reasoning_adapter` (`llm:gemini` / `llm:openai_compatible` / `llm:ollama` / `rules` / `llm:fallback:rules`), `fallback_used` warning badge when `true`, `kill_switch_active` (`L0`), `causal_explanation`, `recommended_actions`, and `learning_review`.

---

## 5. G5 — Read-Only Grounded Recovery Recommendations (`GET /api/v1/incidents/{incident_id}/recommendations`)

Strictly read-only; separates **advisory eligibility** (`advisory_status`) from **execution authorization** (`execution_authorized: false`, `real_remediation_enabled: false`).

```ts
export interface RecommendationItem {
  advisory_status: "eligible_for_proposal" | "held_by_policy" | "refused_by_policy";
  execution_authorized: false;
  real_remediation_enabled: false;
  execution_blockers: string[]; // always includes "REAL_REMEDIATION_DISABLED"
  required_roles: string[];
  operator_guidance: string;
  effective_decision: "pass" | "hold" | "refuse";
  action: Record<string, unknown>;
  guard_trace: Record<string, unknown>;
}
```

**Actual Captured Response Excerpt (`TestClient`):**
```json
{
  "incident_id": "inc-run-syn-bdc653f4-ee68-482c-bc7b-5b69cb649f07",
  "provenance": "synthetic_generated",
  "real_remediation_enabled": false,
  "kill_switch_active": true,
  "autonomy_level": "L0",
  "recommendations": [
    {
      "advisory_status": "refused_by_policy",
      "execution_authorized": false,
      "real_remediation_enabled": false,
      "execution_blockers": [
        "REAL_REMEDIATION_DISABLED",
        "APPROVAL_REQUIRED",
        "KILL_SWITCH_ACTIVE_L0",
        "RECENT_HUMAN_CHANGE",
        "CONTROLLER_CONFLICT",
        "AUTONOMY_LEVEL"
      ],
      "required_roles": ["mesh_owner", "sre_lead", "sre_on_call"],
      "effective_decision": "refuse"
    }
  ]
}
```

---

## 6. G6 — Read-Only Measured Analytics & Topology (`GET /api/v1/incidents/{incident_id}/analytics`)

Computes per-minute buckets strictly from observed requests (preserving `p95_latency_ms: null` when latency is unmeasured) and distinguishes `observation_type: "observed"` (spans/metrics) from `"inferred"` (config revision target).

```ts
export interface IncidentAnalyticsResponse {
  incident_id: string;
  run_id: string;
  provenance: "synthetic_generated" | "fixture" | "live";
  sli_summary: Record<string, unknown> | null;
  impact_summary: Record<string, unknown> | null;
  time_series: Array<{
    timestamp: string;
    total: number;
    errors: number;
    error_rate: number | null;
    p95_latency_ms: number | null; // NEVER coerce null to 0 in charts!
  }>;
  topology: {
    nodes: Array<{ id: string; kind: string; observation_type: "observed" | "inferred" }>;
    edges: Array<{
      source: string;
      target: string;
      observation_type: "observed" | "inferred";
      evidence_refs: string[];
      error_count?: number | null;
      rationale?: string;
    }>;
  };
  gaps: string[];
}
```

---

## 7. G7 & G8 — R14 Learning, Corrections, Calibration & Grounded PIR

- `GET /api/v1/incidents/{id}/learning` → `{ incident_id, run_id, incident_version, learning_review }`
- `POST /api/v1/incidents/{id}/corrections` *(Bearer `sre_on_call`/`sre_lead` + `If-Match` + `Idempotency-Key`)* → `201 Correction`
- `GET /api/v1/incidents/{id}/review?include_markdown=true` → `PostIncidentReview` + optional `markdown` string (zero invented citations; preserves `null` as `"Unknown"`)
- `GET /api/v1/evaluation` → `{ dataset_version, labelled_runs, metrics }` (`null` rates when `labelled_runs == 0`)

---

## 8. Meaningful Metrics & AI States Checklist for UI Integration

1. **Provenance Badge:** Always show `"Synthetic Generated"` vs `"Fixture Replay"` vs `"Live"` from `provenance` / `scope.environment`.
2. **SLI & Impact Fidelity:** Render `burn_short` vs `threshold`, `exclusions`, `amplification`, and preserve `null` (`burn_long`, `p95_latency_ms`, unlabelled calibration rates) as `"Unknown"` — never `0`.
3. **Honest Uncertainty:** Surface `ATTRIBUTOR_UNAVAILABLE` clearly until Akib's deterministic `attribute()` lands.
4. **AI Governance:** Highlight `reasoning_adapter`, `fallback_used`, `kill_switch_active` (`L0`), `execution_authorized: false`, and `execution_blockers` so operators never confuse advisory eligibility with execution permission.

---

## 9. Platform Checkpoint `240e11a` Integration & Coordination Status

- **Merged Checkpoint:** `origin/feat/platform-recovery` (`240e11a`) is integrated into `feat/generative-ai`, preserving `measure_impact` (`SEVERITY_CHANGED`), `plan_recovery` (`PLAN_PROPOSED`), `postfix_live`, `visible_view`/`require_scope`, and Sakib's `record_correction` alongside G1–G8 + R14.
- **Dual-Compatible Corrections Endpoint:** `POST /api/v1/incidents/{id}/corrections` accepts both Sakib's proposal correction payload (`proposal_ref` / `after` → `200 Outcome`) and R14 learning review correction payload (`before_ref` / `after_ref` → `201 Correction`). An explicit alias `POST /api/v1/incidents/{id}/learning/corrections` is also mounted.
- **Verified SEV-1 & Multi-Window Paging Semantics:**
  - `backend/domain/signals/evaluation.py`: `evaluate_tier` sets `page_decision=None` when `burn_long` is absent (`None`) and `page_decision=False` when any available window is below `threshold`, preserving strict multi-window paging.
  - `backend/domain/signals/impact.py`: `decide_severity` classifies `Severity.SEV_1` when `tier.burn_short >= tier.threshold` and `tier.page_decision is not False`, explicitly stating `"short window; long window unknown"` when `burn_long` is unavailable.
  - `backend/application/alerts.py`: evaluates multi-window `page_decision` when populated and falls back to `short_window_replay_5m` only when `burn_long` is absent.
- **Remaining Coordination Dependencies (External to `feat/generative-ai`):**
  1. **`plan_recovery` (Implemented & Bound):** Canonical pure-domain planner implemented at `backend/domain/safety/planner.py`, exported from `backend.domain.safety`, and bound into `signals_real` (`backend/api/app.py`) and `SyntheticIncidentService` (`backend/application/synthetic.py`). Enforces confirmed attribution, measured impact, grounded evidence refs, and all `SAFETY_CHAIN` guards (`RECENT_HUMAN_CHANGE`, `EMERGENCY_HOLD`, `CONTROLLER_CONFLICT`, `SYNC_WINDOW`, `ACTION_BUDGET_EXHAUSTED`, `AUTONOMY_LEVEL`, `APPROVAL_REQUIRED`).
  2. **`attribute` + `gaps` Filter (Akib & Sakib):** Once Akib's `attribute()` is bound into `signals_real`, coordinate `backend/application/pipeline.py` optional-source `gaps` filtering (`SOURCE_NOT_IN_FIXTURE`, `EXEMPLARS_UNAVAILABLE`, `LONG_WINDOW_MISSING`) so `correlate` gaps do not prematurely trigger `EVIDENCE_INSUFFICIENT`.
  3. **Genuine LLM Inference:** Configure `CHA_BAGAN_LLM_PROVIDER` (`ollama` / `openai_compatible` / `gemini`), `CHA_BAGAN_LLM_MODEL`, `CHA_BAGAN_LLM_ENDPOINT`, and `CHA_BAGAN_LLM_API_KEY` (if remote) in the runtime environment to exercise live evidence-grounded inference via `LLMReasoningAdapter`.
  4. **PostgreSQL Integration Suite:** Run `pytest tests/integration/platform/ -q` against Sakib's PostgreSQL/Docker stack (`CHA_BAGAN_STORE_BACKEND=postgres` + `DATABASE_URL` / `CHA_BAGAN_PG_DSN`).


