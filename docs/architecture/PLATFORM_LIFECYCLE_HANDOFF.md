# Platform lifecycle handoff for Tahmid and Navid

Checked against the approved `5145e6e` playground checkpoint merged into `feat/platform-recovery`. This is a contract correction for `FRONTEND_GENERATIVE_HANDOFF.md`, not a claim that recovery completed.

| UI need | Current API and state |
| --- | --- |
| Generated incident and progress | `POST /api/v1/synthetic/incidents` requires an existing trusted session or bearer identity; response includes `run_id` as `id`, `incident_id`, and `pipeline`. `GET /api/v1/runs/{run_id}` returns the persisted eight-stage `pipeline`, including `status`, `reason`, `gaps`, and `termination_reason`. |
| Incident and audit history | `GET /api/v1/incidents/{incident_id}` returns projection including plan and verification when present. `GET /api/v1/history/{incident_id}` requires a trusted, scoped actor and returns ordered events. |
| Advisory actions | `GET /api/v1/incidents/{incident_id}/recommendations` is read-only advice. Do not display it as an executable or approved plan. Canonical plans come from `backend/domain/safety/plan.py` and appear only after `PLAN_PROPOSED`. |
| Human approval | `POST /api/v1/incidents/{incident_id}/approvals` requires trusted role, exact persisted plan action digest and version, `If-Match`, and `Idempotency-Key`. Rejection invalidates the action approval. |
| Recovery verdicts | `POST /api/v1/incidents/{incident_id}/verification` returns `cause_removed`, `symptom_resolved`, `disposition`, and `remaining_gap` separately. The same verification appears in the incident projection and `GET /api/v1/incidents/{incident_id}/review`; a missing verdict stays `null`. |

Current mismatches in `FRONTEND_GENERATIVE_HANDOFF.md`:

1. `POST /api/v1/session` validates an existing bearer identity and returns the actor; it does **not** issue bearer tokens. The optional isolated demo flow is a same-origin server proxy with an HttpOnly cookie, as documented in `docs/platform-render-demo.md`.
2. The canonical planner is `backend/domain/safety/plan.py`. The handoff's `planner.py` path has been removed by the approved merge.
3. The platform accepts `CHA_BAGAN_PG_DSN` for external PostgreSQL, not `DATABASE_URL` by itself.
4. The handoff's `240e11a` integration status and “G1 contract published immediately” status are historical. The approved checkpoint has G1-G9 routes, while the production `signals_real` profile still stops at `ATTRIBUTOR_UNAVAILABLE`.

The browser should display `ATTRIBUTOR_UNAVAILABLE` and downstream blocked stages from the persisted pipeline. No positive recovery or controller sync has been observed for a generated incident. The current worker is simulated-only and its receipt does not supply independent post-fix telemetry. The frontend must preserve this distinction and never convert a simulated receipt into a verification PASS.
