# Tahmid: architecture and runtime handoff

Prepared from the current platform checkout and a read-only probe of the local stack on 2026-12-05. The four presentation SVGs are [deployment](diagrams/deployment.svg), [hexagonal](diagrams/hexagonal.svg), [database](diagrams/database.svg), and [incident flow](diagrams/incident-flow.svg). Edit/regenerate them from [tools/render_architecture.ts](../../tools/render_architecture.ts). The [implementation map](implementation-map.md) lists all ten ports, mandatory patterns, owners, files, tests, and gaps. The existing [C4 context/container document](c4-architecture.md) and five ADRs remain in place.

## Exact platform API surface

Base URL in the observed stack: `http://127.0.0.1:18080` (HAProxy). Source: `backend/api/app.py`. The frontend may use a relative `/api/v1` base when served with a proxy.

| Route | Request | Response / status fields | Authority |
|---|---|---|---|
| `GET /livez` | none | `{status:"ok",service}` | Liveness only |
| `GET /readyz` | none | `{status,database,mode}`; PostgreSQL failure = 503 | Shared store readiness |
| `GET /api/v1/platform` | none | `status,durable_store,telemetry_mode,telemetry,kill_switch_enabled,kill_version,store_mode,alerts,alert_summary,deadman,platform_slo,workers_active,workers_stale,outbox_pending,outbox_ambiguous,oldest_outbox_age_seconds` (plus worker detail) | Platform health; does not imply incident PASS |
| `POST /api/v1/session` | `Authorization: Bearer <token>` | `{subject,role}`; missing/invalid = 403 | Server-validated identity. Roles: `sre_on_call`, `sre_lead`, `service_owner`, `mesh_owner`, `manager` |
| `GET /api/v1/scenarios` | none | `{reading:"corrected",scenarios:[{id,title,dataset_ref}]}` | Fixture catalog |
| `POST /api/v1/runs` | `{dataset_ref,reading?:"corrected"}`; optional `Idempotency-Key` | HTTP 202; Run fields plus `incident_id,provisional,replayed,pipeline,store_mode` | Fixture replay only; dynamic incident generation absent |
| `GET /api/v1/runs/{run_id}` | none | Run plus `incident_id,pipeline,store_mode` | Pipeline stage visibility; `pipeline.stages[]` carries `stage,status,source,reason,gaps,event_id`, plus `termination_reason,remediation_enabled` |
| `GET /api/v1/incidents/{id}` | optional bearer | Canonical `IncidentView`: `version,lifecycle,processing,decision,severity,scope,impact,sli_refs,attribution,verification,gaps,degraded_sources,allowed_actions` | Corrected attribution redacted if caller lacks scope |
| `GET /api/v1/history/{id}` and `GET /api/v1/incidents/{id}/corrections` | bearer | Ordered `{items,next_cursor}` | Scoped bearer access; rebuilt local API rejects unauthenticated history with 403 |
| `POST /api/v1/incidents/{id}/approvals` | bearer + `If-Match` + `Idempotency-Key`; `{decision,action_digest,plan_version,rationale,expires_at?}` | Outcome or canonical error | Human role and exact digest required |
| `POST /api/v1/incidents/{id}/corrections` | same headers; `{proposal_ref,after:{entity,mechanism,field?},evidence_refs,rationale,supersedes?}` | Outcome; correction event in PostgreSQL | Same-run proposal and measured linked evidence required |
| `POST /api/v1/incidents/{id}/actions` | same headers; `{plan_id,plan_version,action_id,target,operation,args,target_revision,policy_version,evidence_refs}` | Outcome / queued receipt or refusal | Safety chain, approval and simulated provider only |
| `POST /api/v1/incidents/{id}/verification` | same headers; `{action_ref,target?,provider_ref?}` | Canonical Verification with `cause_removed` and `symptom_resolved` independently | Server-owned post-fix evidence and sync; client rows cannot assert PASS |
| `POST /api/v1/incidents/{id}/closure` | same headers; `{verified_ref,rationale,config_version?}` | `IncidentClosure` or refusal | Trusted human, authoritative PASS and hold required |

The private principal file mounted read-only on both API replicas and the worker supplies token digests and exact `owned_services` / `owned_clusters` grants. SRE on-call/lead can access incident history and corrections; service/mesh owners require their exact scope grant; managers cannot read raw history or corrections. The browser client does not yet have credential entry or bearer forwarding. Please pass this contract to Navid before presenting authenticated history or correction UI; do not use an actor header or a backend fallback. Demo credentials remain outside the repository in private notes and must never enter a commit or presentation.

## Observed runtime fields

`/readyz`: 200, `status=ready`, `database=connected`, `mode=postgres`.

`/api/v1/platform`: 200, `status=ready`, `durable_store=true`, `telemetry_mode=disabled`, `kill_switch_enabled=true`, `workers_active=1`, `workers_stale=0`, `outbox_pending=0`, `outbox_ambiguous=0`, `deadman.status=unmonitored`, `platform_slo.status=healthy`. The stack's Prometheus, Loki, Tempo, and Gitea readiness/version probes returned 200. These values can change during a demonstration.

**Live recheck after authenticated rebuild:** six consecutive HAProxy session calls returned the trusted `demo-lead:sre_lead` identity; unauthenticated history returned 403, authenticated lookup of an absent incident returned 404, and the worker remained active. A corrected Scenario A replay persisted six history events, including two `EVIDENCE_LINKED` events with 26 evidence references, and projected a measured SEV-1 impact. Its pipeline stops at `ATTRIBUTOR_UNAVAILABLE`; decide, remediate, verify and learn remain blocked. Dynamic generation and recovery planning are not available in the synchronized checkout. Controller synchronization has no authoritative applied-revision source; a merged Git SHA alone cannot produce cause-removed PASS. Real remediation is disabled.
