# Final platform handoff (2026-12-05)

This handoff describes the tested feature branch. It does not claim a completed generated recovery or a live Render/Vercel deployment. Real remediation remains disabled.

## Demonstrated lifecycle

| Stage | Evidence and result |
| --- | --- |
| Authenticate and generate | A seeded bearer principal creates a dynamic G1 incident in PostgreSQL. |
| Detect, correlate, attribute, measure | Persisted measured SLI, correlation, dependency graph, run-scoped changes, PROPOSED causal attribution, and SEV-1 impact. PROPOSED is not confirmed. |
| Plan and approve | Tahmid's canonical planner persists an action; an SRE lead approves its exact digest, target, revision, and version. |
| Safety admission | `SAFETY_HOLD / CONTROLLER_STATE_UNKNOWN`; the generated source has no authoritative `context.controllers`. Same-key retry creates no outbox effect. |
| Execute and receipt | Not reached by the generated run. The tested simulated worker persists the provider-returned `EffectReceipt` for an admitted action, together with the **requested** revision. This is no claim of applied revision or controller sync. |
| Verify, close, PIR | Generated verification remains `unknown`, with separate null `cause_removed` and `symptom_resolved` verdicts. Closure and PIR success are not reached. |

The exact controller inventory and independent post-fix telemetry/sync source contracts are in [SYNTHETIC_CONTROLLER_INVENTORY_HANDOFF.md](SYNTHETIC_CONTROLLER_INVENTORY_HANDOFF.md). Navid's source answer is pending on issue #14. Never fill this gap with `controllers: []` unless the generator positively attests no controller. The post-fix source must bind its observations to the incident, run, `ACTION_EXECUTED` event, effect key, provider receipt, target, requested revision, and post-effect observation window.

## Frontend API

Use a trusted bearer identity or the isolated same-origin demo session where configured. `POST /api/v1/session` validates an existing bearer; it does not issue one. For generated intake, `POST /api/v1/synthetic/incidents` returns `id` (run ID), `incident_id`, `pipeline`, `impact_summary`, and `sli_summary`. `GET /api/v1/runs/{run_id}` reads the persisted stage progress.

| Need | Route | Key response fields |
| --- | --- | --- |
| Incident and graph | `GET /api/v1/incidents/{incident_id}` | `attribution`, `dependency_graph`, `plans`, `impact`, `verification` |
| Ordered audit | `GET /api/v1/history/{incident_id}` | `items[]` with event type, payload, stream version; scoped authorization required |
| Measured R8 aggregate | `GET /api/v1/incidents/{incident_id}/slo` | `status`, `sli`, `gaps`; scoped authorization required |
| Advisory actions | `GET /api/v1/incidents/{incident_id}/recommendations` | `recommendations[].advisory_status`, `execution_authorized: false`, guard trace; scoped authorization required |
| Measured analytics | `GET /api/v1/incidents/{incident_id}/analytics` | `time_series`, `topology`, `provenance`; scoped authorization required |
| Learning and PIR | `GET /api/v1/incidents/{incident_id}/learning`, `GET /api/v1/incidents/{incident_id}/review` | persisted review and correction state |
| Operations | `GET /api/v1/platform`, `GET /readyz` | worker/outbox/kill-switch state; database readiness |

Example redacted held result from a generated incident:

```json
{
  "incident_id": "[REDACTED]",
  "attribution": {"decision": "proposed"},
  "plans": [{"approval_state": "approved", "actions": [{"target": "[REDACTED]"}]}],
  "verification": {"cause_removed": null, "symptom_resolved": null, "disposition": "unknown"}
}
```

This is a shape excerpt, not a captured full HTTP body. The exact response and current version must be read from the API before rendering a control. Display `CONTROLLER_STATE_UNKNOWN` and separate unknown verdicts; a persisted approval never implies execution. Earlier attribution and R8 handoffs show tested field examples. The merged R8 minute modules require `counters[].values` arrays, while generated G1 emits scalar `metric_series[].value`; per-merchant minute SLI, latency tiers, minute Timeslices, and recording-rule exports have no truthful generated-run API result. Mark them unavailable rather than deriving curves from aggregate values.

## Judge demo and deployment

1. Check `GET /readyz` and `GET /api/v1/platform` for PostgreSQL, both API replicas through HAProxy, healthy worker, and outbox counts. Confirm the running image revision label against the feature commit.
2. Authenticate with a preconfigured demo role or bearer principal. Generate a dynamic incident with `POST /api/v1/synthetic/incidents` and preserve returned IDs.
3. Read run progress, scoped incident, SLO, recommendations, analytics, and audit history. Show measured attribution and canonical plan. Submit the exact human approval through `POST /api/v1/incidents/{incident_id}/approvals`.
4. Show `POST /api/v1/incidents/{incident_id}/actions` returning the authoritative safety hold. Read history and platform outbox to demonstrate no effect was dispatched. Show verification's two unknown verdicts. Do not present closure or PIR as completed.

The local two-replica PostgreSQL/HAProxy stack is the demonstration fallback. Cloud deployment remains unverified: no exact Render/Vercel URLs, isolated cloud database, production same-origin proxy, or service credentials are available in this checkout. [platform-render-demo.md](../platform-render-demo.md) lists the required Render TLS PostgreSQL, startup/migration, worker, exact-origin CORS, isolated demo auth, and Vercel server-only proxy configuration. Keep `VITE_API_BASE_URL` unset for proxy deployment and never place secrets in `VITE_` variables.
