# Navid API handoff — Step 5 provisional wire shape

Base URL: `http://127.0.0.1:8000` (Vite proxy at `http://localhost:5173` already targets port 8000). CORS allows only `http://localhost:5173` and `http://127.0.0.1:5173`. These local examples describe the working slice; the shared contract was not changed.

Local setup after the dedicated PostgreSQL container is running: install `pip install -e '.[dev]'` in `.venv` (the approved shared dependency now includes psycopg 3.3.9), set `CHA_BAGAN_PG_PASSWORD_FILE` to a private password file outside Git, run `python -m backend.adapters.persistence.install`, then `python -m uvicorn backend.api.app:app --host 127.0.0.1 --port 8000`. Never commit or send the password file.

Docker-free development: leave `CHA_BAGAN_PG_PASSWORD_FILE` unset, or explicitly set `CHA_BAGAN_STORE_BACKEND=memory`, then start the same API command. `/readyz` reports `mode:"non-durable-memory"`; state disappears on process exit. When PostgreSQL is configured, failures return `503 STORE_UNAVAILABLE` and never switch to memory. All HTTP errors use `{ "error", "message", "detail" }`.

## Start corrected Scenario A

`POST /api/v1/runs`, `Content-Type: application/json`, optional `Idempotency-Key: demo-A-1`:

```json
{"dataset_ref":"corrected/scenario-A.compact.json","reading":"corrected"}
```

`202` response (sample identifiers; source hash is the fixture's real SHA-256):

```json
{"id":"run-<uuid>","dataset_ref":"corrected/scenario-A.compact.json","reading":"corrected","source_hash":"<sha256>","clock_mode":"replay","original_window":{"start":"2026-12-03T02:00:00+06:00","end":"2026-12-03T02:05:00+06:00","step_s":null},"mapped_window":{"start":"2026-12-03T02:00:00+06:00","end":"2026-12-03T02:05:00+06:00","step_s":null},"adapter_profile":"fixture-corrected","config_version":"contract-v0.1","status":"degraded","seed":20261203,"incident_id":"inc-run-<uuid>","provisional":true,"replayed":false,"detail":"Intake persisted; signal and investigation engines pending"}
```

Retry with the same key and request returns the same `id` and `incident_id`, with `replayed:true`; a changed request under the same key returns `409`. Without a key, intake uses a deterministic request/source digest, so repeated identical requests reuse the incident.

`GET /api/v1/incidents/inc-run-<uuid>` returns this current provisional shape (the `as_of` timestamp is generated at intake):

```json
{"incident_id":"inc-run-<uuid>","run_id":"run-<uuid>","as_of":"2026-12-04T10:42:00+00:00","version":1,"lifecycle":"DETECTED","processing":"degraded","decision":"pending","severity":"UNATTRIBUTED","severity_reason":"Provisional intake; signal evaluation has not run","scope":{"environment":"fixture-replay","service":null,"route":null,"merchant":null,"pod":null,"reporter":null,"cluster":null,"subset":null},"impact":null,"sli_refs":[],"attribution":null,"plans":[],"verification":null,"budget":null,"gaps":["SIGNAL_ENGINE_PENDING","INVESTIGATION_ENGINE_PENDING"],"degraded_sources":["contract-doubles"],"allowed_actions":[]}
```

## Reads

| URL | Current response |
|---|---|
| `GET /api/v1/scenarios` | `{ "reading":"corrected", "scenarios":[{"id":"A","title":"Connection pool collapsed","dataset_ref":"corrected/scenario-A.compact.json"}, ...] }` |
| `GET /api/v1/runs/{run_id}` | Canonical `Run` fields plus `incident_id` and `provisional:true`. |
| `GET /api/v1/incidents` | `{ "items":[IncidentView], "next_cursor":null }`. |
| `GET /api/v1/incidents/{incident_id}` | Canonical `IncidentView`; currently `lifecycle:"DETECTED"`, `processing:"degraded"`, `severity:"UNATTRIBUTED"`, `impact:null`, `attribution:null`, `allowed_actions:[]`, with `SIGNAL_ENGINE_PENDING` and `INVESTIGATION_ENGINE_PENDING` gaps. |
| `GET /api/v1/history/{incident_id}` | `{ "items":[EventEnvelope], "next_cursor":null }`; `evidence_refs` holds metric IDs. |
| `GET /api/v1/evidence/{ref}` | Canonical `EvidenceRef` fields plus actual fixture `raw` metric and `provenance:"fixture"`. Example ref from history: `ev-run-<uuid>-metric-MET-A1`. |
| `GET /livez`, `/readyz` | `200` liveness; DB-backed readiness returns `200` or `503`. |

**For Navid's approval:** OpenAPI does not specify `POST /runs` request body or the history page schema. Please confirm `dataset_ref`/`reading`, optional `Idempotency-Key`, `incident_id`/`provisional`/`replayed` response extensions, and `{items,next_cursor}` for history. Do not portray this intake as detected impact or completed investigation. Remediation is unavailable; no action should be enabled in the UI.
