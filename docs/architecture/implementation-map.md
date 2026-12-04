# Architecture implementation map

Source of requirements: official statement Sections 18-20 (R7-R14, R17, ten ports, pattern table, agent checkpoints). This map describes the `feat/platform-recovery` checkout at `956c1e6` and the separately observed local stack on 2026-12-05. An implemented module is not automatically a live connection.

## Presentation diagrams

| Diagram | SVG | Editable source |
|---|---|---|
| Deployment | [deployment.svg](diagrams/deployment.svg) | [render_architecture.ts](../../tools/render_architecture.ts) |
| Hexagonal | [hexagonal.svg](diagrams/hexagonal.svg) | same source |
| Database relationships | [database.svg](diagrams/database.svg) | same source |
| Incident data flow | [incident-flow.svg](diagrams/incident-flow.svg) | same source |

Regenerate with `bun tools/render_architecture.ts`. The four SVGs were rendered in Edge at 1600 x 900 and visually checked. Solid lines denote present wiring; dashed lines denote capability or an unavailable handoff. Color marks implemented, simulated, degraded and unavailable parts.

## Existing architecture records

All five ADRs exist: [001 SLI populations](../adr/ADR-001-sli-populations.md), [002 dual clocks](../adr/ADR-002-replay-clock.md), [003 agent guardrails](../adr/ADR-003-agent-guardrails.md), [004 GitOps safety](../adr/ADR-004-gitops-safe-remediation.md), and [005 event/outbox](../adr/ADR-005-atomic-event-outbox.md). ADR-003 is marked Accepted; the other four remain Proposed and require their owners' sign-off. [C4 context and container diagrams](c4-architecture.md) exist, but are marked Proposed. They include possible Argo/controller and LLM connections; those are not observed in the running stack.

## Ten required ports

| Port | Contract | Implemented adapters / seam | Test evidence | Current state |
|---|---|---|---|---|
| MetricsQuery | `backend/contracts/ports.py` | `contracts/doubles.py`; fixture queries via `application/agent_bridge.py`; separate live post-fix Prometheus query in `adapters/verification/live_queries.py` | `tests/contracts/test_ports_and_doubles.py`, `tests/unit/test_postfix_live_queries.py` | Fixture integrated; live query is a recovery-specific seam, not a general MetricsQuery adapter |
| LogQuery | same | In-memory/fixture queries; separate live post-fix Loki query | same plus `tests/unit/test_postfix_live_queries.py` | Fixture integrated; general live port unavailable |
| TraceQuery | same | In-memory/fixture queries; Tempo stack stores traces | `tests/contracts/test_ports_and_doubles.py`, correlator tests | Fixture integrated; Tempo not wired as a general TraceQuery adapter |
| ChangeEvent | same | `adapters/changes/fixture_adapter.py` | change-adapter and pipeline tests | Fixture four-source data; general live port unavailable |
| Remediation | same | `adapters/remediation/simulated.py`, `adapters/remediation/gitops.py` | `tests/integration/platform/test_gitops_remediation.py`, `test_saga.py` | Worker uses simulated provider; Gitea capability tested; real dispatch disabled |
| Reasoning | same | `adapters/reasoning/{rules_adapter,llm_adapter,fault_adapter}.py` | `tests/unit/agent/`, `tests/integration/agent/` | Rules selected by default; LLM optional, no live endpoint demonstrated |
| Notification | same | `adapters/notification/local.py`, in-memory double | `tests/integration/platform/test_notifications_deadman.py` | Local sink and durable delivery receipts |
| AuditStore | same | `adapters/persistence/{_postgres,memory}.py` | `tests/integration/platform/test_audit_store.py`, `test_r14_corrections.py` | PostgreSQL authoritative; memory explicitly non-durable |
| Clock | same | `contracts/clock.py` SystemClock / SimulationClock | clock and replay tests | Both implemented; event and physical time distinct |
| IncidentCommand | same | `application/commands.py` via `api/app.py` | auth, safety, correction and action tests | Sole state-mutation gate; human auth enforced in checkout |

The contract doubles test covers all ten protocol shapes. The official Section 19 requirement for both fixture and live adapters on each telemetry port is not yet met. Configuration switches the current pipeline profile (`CHA_BAGAN_PIPELINE_PROFILE`), but the same incident has not been demonstrated with a second live adapter by config alone.

## Mandatory pattern table

| Pattern | Code and verification | Status |
|---|---|---|
| Pipes and Filters | `application/pipeline.py` eight stages and `pipeline_progress`; pipeline integration tests | Implemented; current integrated run stops at attribution |
| Strategy + Specification | `domain/signals/sli.py` exclusions and `slo_policy.py`; canonical SLI tests | Implemented for SLI; whole ladder/config switch demonstration incomplete |
| Chain of Responsibility | `domain/safety/{chain,checks}.py`; `tests/integration/platform/test_safety_wiring.py` | Implemented ordered safety trace |
| State | `application/commands.py` lifecycle gate and event projector; auth/closure tests | Implemented for guarded transitions; full lifecycle demo incomplete |
| Command + Saga | `application/{commands,saga}.py`, `adapters/persistence/saga.py`; saga tests | Implemented, GitOps tested in sandbox |
| Transactional Outbox | `adapters/persistence/{_postgres,authorization}.py`, `application/worker.py`; outbox/failover tests | Implemented, simulated effects only |
| Event Sourcing + CQRS | `platform_audit.events`, `application/intake.py` projector; audit/replay/R14 tests | Implemented with validated correction replay |
| Anti-Corruption Layer | `adapters/telemetry/normalize.py`, `intelligence/agent/guardrails.py`; normalization/guardrail tests | Implemented for fixture and model boundaries |
| Circuit Breaker, Bulkhead, Retry Budget | Agent budgets and bounded LLM calls exist; no generic outbound-adapter breaker/bulkhead found | Partial |
| Observer / Domain Events | Event append and `application/alerts.py` delivery; R13 tests | Partial: API invokes alert evaluation; no general subscriber bus |

## Observed local deployment

`/readyz` returned HTTP 200 with `status=ready`, `database=connected`, `mode=postgres`. `/api/v1/platform` returned HTTP 200, `status=ready`, `durable_store=true`, `telemetry_mode=disabled`, `kill_switch_enabled=true`, `workers_active=1`, `workers_stale=0`, `outbox_pending=0`, `outbox_ambiguous=0`, `deadman.status=unmonitored`, and `platform_slo.status=healthy`. Prometheus, Loki, Tempo and Gitea readiness/version endpoints returned HTTP 200. These are point-in-time observations, not a live incident PASS.

**Authenticated rebuild:** the prior local API image returned HTTP 200 to an unauthenticated history request. After rebuilding only the two API replicas and worker with one private read-only principal mount, HAProxy returned six trusted sessions, unauthenticated history returned 403, authenticated absent history returned 404, readiness remained connected and one worker was active. PostgreSQL and telemetry containers were preserved. A live corrected Scenario A fixture replay now persisted linked evidence and measured impact, then stopped at `ATTRIBUTOR_UNAVAILABLE`; no attribution or plan implementation was available in the synchronized checkout. The reference stack still lacks an authoritative deployment controller: Gitea revision equality cannot prove applied revision or satisfy live cause-removed verification.

## Requirement evidence and open gaps

| Requirement | Current evidence | Remaining limit |
|---|---|---|
| R7, SLI and impact | Canonical SLI and impact production path covered by `test_canonical_slo_integration.py`; corrected Scenario A replay projected SEV-1 from measured request observations and linked evidence | Fixture replay, not a live 72-hour service history |
| R11, safe remediation | `test_gitops_remediation.py` exercised preview, duplicate gating, merge, compensation and honest sync against Gitea; six live Gitea-backed tests passed | No deployment controller observation; live action dispatch remains disabled |
| R12, dual recovery verdict | `test_verification_closure.py` covers post-fix authority, Scenario M, missing provenance and human closure; live telemetry retrieval has a separate probe | No trusted controller sync to authorize live cause-removed PASS |
| R13, platform health | `test_notifications_deadman.py`, worker and telemetry tests passed; `/api/v1/platform` showed one active worker, zero stale workers, zero pending outbox, and `deadman.status=unmonitored` | Telemetry mode is disabled on the API; deadman is not presently monitored end-to-end |
| R17, distributed runtime | Two authenticated API replicas behind HAProxy, PostgreSQL ready, worker active; full PostgreSQL regression passed, including worker crash/restart and concurrency tests | This checkpoint did not repeat a deliberate replica failover; prior runtime evidence is not a new live failover claim |

Configuration selects `contract_double` or `signals_real` through `CHA_BAGAN_PIPELINE_PROFILE` in `backend/api/app.py`; unknown values fail startup. The integrated `signals_real` profile now binds normalization, canonical SLI, correlation and impact. The official requirement for configuration-only switching across fixture and live telemetry implementations is still open: generic live MetricsQuery, LogQuery, TraceQuery and ChangeEvent adapters are not bound to that profile.
