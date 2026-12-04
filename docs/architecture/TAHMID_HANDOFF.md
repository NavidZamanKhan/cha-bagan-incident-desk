# Frontend architecture and API handoff

Verified against `feat/platform-recovery` at `2608295` and the local stack on 2026-12-05. Base URL: `http://127.0.0.1:18080` via HAProxy; a frontend proxy may use relative `/api/v1` paths. Runtime values are a point-in-time observation, separate from historical failover test results.

## Presentation assets

| Asset | SVG | Editable source |
|---|---|---|
| Deployment | [deployment.svg](diagrams/deployment.svg) | [render_architecture.ts](../../tools/render_architecture.ts) |
| Hexagonal | [hexagonal.svg](diagrams/hexagonal.svg) | same source |
| Database relationships | [database.svg](diagrams/database.svg) | same source |
| Incident data flow | [incident-flow.svg](diagrams/incident-flow.svg) | same source |

Regenerate with `bun tools/render_architecture.ts`. The [implementation map](implementation-map.md) identifies all ten ports, mandatory patterns and unavailable connections.

## Platform health: `GET /api/v1/platform`

No request body or authentication. Exact top-level response schema (source: `backend/api/app.py:1067`; worker counters: `backend/adapters/persistence/authorization.py:853`):

| Fields | Type and meaning |
|---|---|
| `status` | `"ready"` or `"degraded"`; PostgreSQL mode and active alerts, **not** proof that all dependencies work |
| `durable_store`, `store_mode` | boolean; `"postgres"` or `"non-durable-memory"` |
| `telemetry_mode`, `telemetry` | string; object with `mode,trace_delivery,last_trace_delivery_at,collector_reachable,metrics_endpoint_available`; null reachability = UNKNOWN |
| `kill_switch_enabled`, `kill_version` | boolean, integer |
| `alerts`, `alert_summary` | array of `{code,severity,detail}`; object with `active_count,cleared_count,notifications_applied,notifications_failed,notifications_pending` |
| `deadman` | `{status,monitors_active,monitors_stale,last_checked_at,age_seconds,stale}`; `unmonitored` is not healthy |
| `platform_slo` | `{service,objective,good_requests,bad_requests,total_requests,availability_sli,burn_rate,page_threshold,budget_remaining_ratio,status}`; API request SLO only |
| `worker_status,workers_active,workers_stale,workers_total,stale_worker_ids` | heartbeat status/counts; status `healthy`, `stale`, `none`, or `disabled-in-memory` |
| `outbox_pending,outbox_leased,oldest_outbox_id,oldest_outbox_age_seconds,outbox_failed,outbox_ambiguous` | queue/execution counts; oldest ID/age null when empty |

Redacted observed example (opaque IDs omitted; counters may change):

```json
{
  "status":"ready","durable_store":true,"telemetry_mode":"disabled",
  "telemetry":{"mode":"disabled","trace_delivery":"disabled","last_trace_delivery_at":null,"collector_reachable":null,"metrics_endpoint_available":true},
  "kill_switch_enabled":true,"kill_version":1252,"store_mode":"postgres","alerts":[],
  "alert_summary":{"active_count":0,"cleared_count":1,"notifications_applied":2,"notifications_failed":0,"notifications_pending":0},
  "deadman":{"status":"unmonitored","monitors_active":0,"monitors_stale":0,"last_checked_at":null,"age_seconds":null,"stale":false},
  "platform_slo":{"service":"cha-bagan-platform","objective":0.999,"good_requests":498,"bad_requests":0,"total_requests":498,"availability_sli":1.0,"burn_rate":0.0,"page_threshold":14.4,"budget_remaining_ratio":1.0,"status":"healthy"},
  "worker_status":"healthy","workers_active":1,"workers_stale":0,"workers_total":1,"stale_worker_ids":[],
  "outbox_pending":0,"outbox_leased":0,"oldest_outbox_id":null,"oldest_outbox_age_seconds":null,"outbox_failed":0,"outbox_ambiguous":0
}
```

Current separate probes: `GET /readyz` returned `{"status":"ready","database":"connected","mode":"postgres"}`; both API containers were running and HAProxy's Docker healthcheck was healthy. Prometheus `/-/ready`, Loki `/ready`, Tempo `/ready`, and Gitea `/api/v1/version` returned HTTP 200. The platform API exposes no per-replica health or dependency readiness aggregate. Collector delivery, controller sync and individual replica request success remain **UNKNOWN** through this endpoint. HTTP readiness does not prove telemetry delivery or deployment sync.

Configured API profile: `CHA_BAGAN_PIPELINE_PROFILE=signals_real`. Current fixture replay binds canonical normalization/SLI, correlator and impact to run-scoped fixture metrics, logs, traces and changes. `contract_double` is another selectable profile; generic live MetricsQuery/LogQuery/TraceQuery/ChangeEvent bindings are unavailable. Recovery verification separately has Prometheus and Loki query URLs configured. The worker uses a simulated remediation provider; real remediation remains disabled.

## Session and eight-stage progress

`POST /api/v1/session` requires `Authorization: Bearer <private-token>` and no body. HTTP 200: `{"subject":"<trusted subject>","role":"sre_lead"}`; missing/invalid bearer: 403. Roles: `sre_on_call`, `sre_lead`, `service_owner`, `mesh_owner`, `manager`. Forward bearer on protected history, correction and recovery requests. Never send a token in a URL, actor header or JSON body. Service/mesh owners require exact server-side grants; do not infer authority from frontend state. Demo secrets are outside Git.

`GET /api/v1/scenarios` lists corrected fixture `dataset_ref` values. `POST /api/v1/runs` with `{"dataset_ref":"corrected/scenario-A.compact.json","reading":"corrected"}` (optional `Idempotency-Key`) returns HTTP 202 with a Run, `incident_id,provisional,replayed,pipeline,store_mode`. This is fixture replay, not dynamic incident generation. Poll `GET /api/v1/runs/{run_id}` for Run fields plus `incident_id,provisional,pipeline,store_mode`. `GET /api/v1/incidents/{incident_id}` returns the projected view, including `version,lifecycle,severity,scope,impact,attribution,verification,gaps,allowed_actions`.

`pipeline` is `{stages:[{stage,status,source,reason,gaps,event_id}],termination_reason,remediation_enabled}`. Stage order: `collect, observe, correlate, attribute, decide, remediate, verify, learn`. Unreached stages are `pending` or `blocked` with null source/reason/event ID; persisted stages have an event ID. Current corrected Scenario A: collect/observe/correlate complete, attribute stopped with `ATTRIBUTOR_UNAVAILABLE`, later stages blocked, `remediation_enabled:false`. Impact and severity are in the incident view. Never render blocked stages as successful.

## Human recovery and verification

Send `Authorization: Bearer <token>`, `If-Match: <incident version>`, `Idempotency-Key: <unique key>`, and `Content-Type: application/json` on mutations. The verification route currently supplies a current-version and random-key default if those two headers are omitted; send both for a stable retry contract. Refusals use canonical 403/404/400/409 errors. `GET /api/v1/history/{id}` and `GET /api/v1/incidents/{id}/corrections` require scoped bearer access.

| Route | Request JSON | Success and authority |
|---|---|---|
| `POST /api/v1/incidents/{id}/approvals` | `{decision:"approve"|"reject"|"edit"|"correct",action_digest,plan_version,rationale,expires_at?}` | `Outcome`; trusted human role and exact proposal digest |
| `POST /api/v1/incidents/{id}/actions` | `{plan_id,plan_version,action_id,target,operation,args,target_revision,policy_version,evidence_refs}` | `Outcome` with receipt/guard trace; simulated effect only |
| `POST /api/v1/incidents/{id}/verification` | `{action_ref,target?,provider_ref?}`; see replay-only inputs below | `Verification` with `id,action_ref,cause_removed,symptom_resolved,hold_start,hold_end,coverage,sli_refs,disposition,sync_ref,remaining_gap` |
| `POST /api/v1/incidents/{id}/closure` | `{verified_ref,rationale,config_version?}` | `IncidentClosure` with `verified_ref,actor,at,rationale,incident_budget,config_version`; trusted human and authoritative PASS/hold required |

`VerificationRequest` also accepts `sync_observation,post_effect_sli,min_intervals,min_hold_seconds,min_coverage,require_sync`; the normal UI should omit these. Client-supplied rows or sync cannot authorize **live** closure. Live evidence must be server-retrieved, bound to action receipt/scope and cover three contiguous post-fix minutes. `cause_removed` and `symptom_resolved` are independent; null means UNKNOWN. Trusted controller applied-revision observation is unavailable, so live cause-removed PASS and closure remain blocked. Git merge is not deployment sync.

## Checkpoint 2 integration status for Tahmid and Navid

The approved `playground` has no commits beyond this platform branch. Its evidence and agent branches are already ancestors of `playground`; the synchronized tree has no production `attribute`, `plan_recovery`, or authenticated dynamic incident-generation implementation to bind. The next integration needs those approved implementations and Navid's agreed authenticated generation route/body/response; **do not call a guessed endpoint**. Until then, `POST /api/v1/runs` is corrected fixture replay only.

A fresh API Scenario A run persisted six history events, including two `EVIDENCE_LINKED` events with 26 references, and projected SEV-1 measured impact. `GET /api/v1/runs/{run_id}` returned all eight stages: collect/observe/correlate complete, attribute stopped with `ATTRIBUTOR_UNAVAILABLE`, and decide/remediate/verify/learn blocked. The incident view had no plan or allowed action. Render these persisted stages and the incident view together; neither the plan nor recovery is successful.

After that replay, `GET /api/v1/platform` reported `status:"degraded"` with active `INDICATOR_PAGE_BURN` (SEV-1); worker was healthy, one active, outbox pending zero, telemetry disabled, deadman unmonitored. The earlier JSON example is explicitly a previous snapshot. Read the live endpoint for the current display rather than freezing either snapshot into the UI.

Frontend-owned changes still required: `frontend/src/api/client.ts` marks the implemented session and correction routes `pending_backend`, has no bearer forwarding in its HTTP request builder, and has no generation route. Add a trusted credential/session flow and forward `Authorization: Bearer` for protected reads and commands. Keep the correction/history role and scope restrictions, version/idempotency headers, and separate cause/symptom verdicts. The backend does not provide credentials or a fallback actor header.
