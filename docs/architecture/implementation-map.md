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

**Deployment/source mismatch:** the running API returned HTTP 200 to an unauthenticated history request, while checkout `956c1e6` requires bearer authentication for that route. The running API image therefore has not yet been verified as the corrected source and must not be presented as passing Step 16F authorization. The reference stack also lacks an authoritative deployment controller: Gitea revision equality cannot prove applied revision or satisfy live cause-removed verification.
