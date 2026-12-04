# G1 Synthetic Incident Generation — Authenticated API Contract & `240e11a` Integration Guide

**Base Checkpoint:** `240e11a` (`origin/feat/platform-recovery`)  
**Integration Branch:** `feat/g1-synthetic-240e11a`  
**Owner:** Agentic AI & Generative Incidents  
**Consumers:** Sakib (Platform / API), Tahmid (Frontend & `plan_recovery`), Akib (`attribute`)

---

## 1. Overview & Provenance Rules

G1 adds deterministic, parameterized synthetic incident generation that feeds Sakib's canonical 8-stage `PipelineOrchestrator` (`signals_real` profile) without leaking generator ground-truth answers to attribution or agents.

### Provenance Distinction
Every run and evidence/impact response carries explicit provenance so judges, UI, and audit logs never conflate generated incidents with organizer fixtures or live telemetry:

| Source | `provenance` | `telemetry_source` | `adapter_profile` | `Scope.environment` |
| --- | --- | --- | --- | --- |
| Synthetic generator (`POST /api/v1/synthetic/incidents`) | `"synthetic_generated"` | `"synthetic_generated"` | `"synthetic-generated"` | `"synthetic-generated"` |
| Fixture replay (`POST /api/v1/runs`) | `"fixture"` | `"fixture"` | `"fixture-replay"` (or request profile) | `"fixture-replay"` |
| Live telemetry adapter | `"live"` | `"live"` | `"live"` | `"production"` / `"staging"` |

> [!IMPORTANT]
> Synthetic telemetry is bounded in memory (`SyntheticRunRegistry`, LRU `max_runs=64`, optional `CHA_BAGAN_SYNTHETIC_DIR`) and persisted via `synthetic_params` inside the `AuditStore` intake event (`ReplayIntake.start`), allowing deterministic byte-identical reconstruction verified against `run.source_hash` on cache miss or restart.

---

## 2. Authentication, Scope & Idempotency

Both endpoints use Sakib's existing `trusted_actor` and `require_scope` enforcement (`backend/api/app.py`):

- **Headers:**
  - `Authorization: Bearer <token>` (required; missing/invalid bearer returns `401`)
  - `Idempotency-Key: <string>` (recommended on `POST /api/v1/synthetic/incidents`; identical key + payload returns the existing run with `replayed: true`)
- **Required Scope (`POST /api/v1/synthetic/incidents`):**
  - `Scope(environment="synthetic-generated", service="payments-api")`
  - Insufficient role/scope returns `403`.
- **Read-Only Guarantee (`GET /api/v1/synthetic/catalog`):**
  - Authenticated via `trusted_actor`, zero mutations, zero LLM calls.

---

## 3. TypeScript Contracts (Frontend / Tahmid)

```ts
export type FailureMechanism =
  | "connection_pool_exhaustion"
  | "canary_regression"
  | "retry_amplification";

export type SupportedSyntheticService =
  | "ledger-service"
  | "kyc-service"
  | "fx-rates-service";

export interface SyntheticCatalogService {
  target_service: SupportedSyntheticService;
  edge_service: "payments-api";
  mechanisms: FailureMechanism[];
}

export interface NumericRange<T = number> {
  min: T;
  max: T;
  default?: T;
}

export interface SyntheticCatalogResponse {
  provenance: "synthetic_generated";
  supported_services: SyntheticCatalogService[];
  limits: {
    request_volume: NumericRange<number>;
    failure_rate: NumericRange<number>;
    duration_s: NumericRange<number>;
    seed: Omit<NumericRange<number>, "default">;
  };
}

export interface CreateSyntheticIncidentRequest {
  target_service: SupportedSyntheticService;
  mechanism: FailureMechanism;
  request_volume: number; // 100..60000
  failure_rate: number;   // 0.0..1.0
  duration_s: number;     // 300..3600
  seed: number;           // 0..2147483647
  reason?: string;
}

export interface PipelineStageState {
  stage: string;
  status: "complete" | "stopped" | "blocked" | "pending";
  mode?: string;
  reason?: string;
  gaps?: string[];
}

export interface SyntheticIncidentResponse {
  id: string;
  incident_id: string;
  provenance: "synthetic_generated";
  telemetry_source: "synthetic_generated";
  reading: "supplement" | "authoritative";
  clock_mode: "replay";
  adapter_profile: "synthetic-generated";
  seed: number;
  replayed: boolean;
  source_hash: string;
  impact_summary: {
    severity: string;
    severity_reason: string;
    observed: string;
    users_failed_requests: number;
    attempts: number;
    amplification: number;
    affected_routes: string[];
  };
  pipeline: {
    stages: Record<string, PipelineStageState>;
    termination_reason: string | null;
    remediation_enabled: false;
    store_mode: string;
  };
}
```

### Error Responses
- `401 Unauthorized`: missing or untrusted bearer token.
- `403 Forbidden`: actor lacks `Scope(environment="synthetic-generated", service="payments-api")`.
- `422 Unprocessable Entity` (`code: "INVALID_FIELD"`): unsupported `target_service` / `mechanism` combination or out-of-range `request_volume`, `failure_rate`, `duration_s`, or `seed`.

---

## 4. Captured `TestClient` Responses (`signals_real` Profile on `240e11a`)

### `GET /api/v1/synthetic/catalog` (`200 OK`)

```json
{
  "provenance": "synthetic_generated",
  "supported_services": [
    {
      "target_service": "ledger-service",
      "edge_service": "payments-api",
      "mechanisms": [
        "connection_pool_exhaustion",
        "canary_regression",
        "retry_amplification"
      ]
    },
    {
      "target_service": "kyc-service",
      "edge_service": "payments-api",
      "mechanisms": [
        "connection_pool_exhaustion",
        "canary_regression",
        "retry_amplification"
      ]
    },
    {
      "target_service": "fx-rates-service",
      "edge_service": "payments-api",
      "mechanisms": [
        "connection_pool_exhaustion",
        "canary_regression",
        "retry_amplification"
      ]
    }
  ],
  "limits": {
    "request_volume": { "min": 100, "max": 60000, "default": 10000 },
    "failure_rate": { "min": 0.0, "max": 1.0, "default": 0.14 },
    "duration_s": { "min": 300, "max": 3600, "default": 300 },
    "seed": { "min": 0, "max": 2147483647 }
  }
}
```

### `POST /api/v1/synthetic/incidents` (`202 Accepted`)
Request:
```json
{
  "target_service": "ledger-service",
  "mechanism": "connection_pool_exhaustion",
  "request_volume": 1000,
  "failure_rate": 0.14,
  "duration_s": 300,
  "seed": 4242,
  "reason": "Contract verification"
}
```

Actual response highlights captured against `signals_real` on `240e11a`:
```json
{
  "id": "run-syn-ef0fddab-8b28-4477-ac50-8f9d578db0ac",
  "incident_id": "inc-run-syn-ef0fddab-8b28-4477-ac50-8f9d578db0ac",
  "provenance": "synthetic_generated",
  "telemetry_source": "synthetic_generated",
  "reading": "supplement",
  "clock_mode": "replay",
  "adapter_profile": "synthetic-generated",
  "seed": 4242,
  "replayed": false,
  "source_hash": "185288cd278733671d1be679146066d6db47f08817e5e5f74476ecbc8c5e5409",
  "impact_summary": {
    "severity": "SEV-1",
    "severity_reason": "User-visible burn 140.0x >= page threshold 14.4x (tier-1, short window; long window unknown).",
    "observed": "Internal 140/1000 attempts failed (14.00%); user-visible 140/1000 (14.00%).",
    "users_failed_requests": 140,
    "attempts": 1000,
    "amplification": 1.0,
    "affected_routes": ["/v1/payments/charge"]
  },
  "pipeline": {
    "collect": { "status": "complete" },
    "observe": { "status": "complete", "mode": "integrated" },
    "correlate": {
      "status": "complete",
      "mode": "integrated",
      "gaps": [
        "SOURCE_NOT_IN_FIXTURE",
        "SOURCE_NOT_IN_FIXTURE",
        "SOURCE_NOT_IN_FIXTURE",
        "EXEMPLARS_UNAVAILABLE",
        "LONG_WINDOW_MISSING"
      ]
    },
    "attribute": { "status": "stopped", "reason": "ATTRIBUTOR_UNAVAILABLE" },
    "decide": { "status": "blocked" },
    "remediate": { "status": "blocked" },
    "verify": { "status": "blocked" },
    "learn": { "status": "blocked" },
    "termination_reason": "ATTRIBUTOR_UNAVAILABLE",
    "remediation_enabled": false,
    "store_mode": "non-durable-memory"
  }
}
```

---

## 5. Team Integration & Remaining Blockers

### A. `plan_recovery` Audit (Owner: **Tahmid**)
- **Contract Owner:** Tahmid (`docs/contracts/CHA-BAGAN_Contract_v0.1.md:40`: `attribution + impact + policy + safety snapshot -> Plan`).
- **Repository Status:** Protocol `PlanRecoveryFn` is defined in `backend/intelligence/agent/ports.py:41` and already wired in Sakib's `PipelineOrchestrator` (`backend/application/pipeline.py:59, 426, 435`). However, **0 production `def plan_recovery` implementations exist** across `origin/playground`, `origin/feat/signals-domain`, `origin/feat/platform-recovery`, and `origin/feat/evidence-engine`.
- **Integration Requirement:** Tahmid implements `plan_recovery(attribution, impact, policy, safety_snapshot)` returning a typed `Plan` and binds it into `RunComponents.plan_recovery` (without bypassing `remediation_enabled=False` or `MemoryAuthorization` / approval binding).

### B. `attribute` Integration (Owner: **Akib** & **Sakib**)
- **Current Stop Point:** `signals_real` cleanly completes `collect -> observe -> correlate -> impact` and stops at `attribute` with `ATTRIBUTOR_UNAVAILABLE`.
- **Important Pipeline Gap Note (`backend/application/pipeline.py:401`):** On compact fixtures and G1 telemetry, `correlate` reports non-fatal missing optional sources in `bundle.missing` (`SOURCE_NOT_IN_FIXTURE`, `EXEMPLARS_UNAVAILABLE`, `LONG_WINDOW_MISSING`). Currently `pipeline.py:401` checks `if simulated_output or not bundle.evidence or gaps:`, which will stop `attribute` with `EVIDENCE_INSUFFICIENT` even after Akib binds `attribute()`. Sakib and Akib should coordinate filtering non-blocking optional-source gaps vs hard evidence insufficiency in `pipeline.py:401`.

### C. Coordinated `/investigate` Auth Note (Owner: **Sakib**)
- On `240e11a`, `POST /api/v1/incidents/{incident_id}/investigate` is unauthenticated to match existing `tests/integration/platform/test_api.py` and `test_scenario_a_agent.py`. Adding bearer + scope auth to `/investigate` should be coordinated with Sakib once those existing tests are updated in the same commit.
