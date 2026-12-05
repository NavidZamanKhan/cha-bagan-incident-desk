# Render and Vercel platform handoff

## Deployment status

No Render service, PostgreSQL instance, Vercel origin, or live proxy URL has been verified for this branch. These instructions describe deployment readiness, not a completed deployment.

As checked on 2026-12-05, the repository has no Render blueprint, Vercel project link, Vercel routing config, or production server-side proxy implementation. `frontend/vite.config.ts` only proxies local development requests. Before enabling the isolated demo, provision the separate services and database, verify their exact URLs and TLS connection, and implement the same-origin production proxy contract below with the frontend owner. GitHub deployment and environment records did not identify a deployed target at that check.

## Render configuration checklist

- Set `CHA_BAGAN_DEPLOYMENT_MODE=render` for a normal Render API, or `isolated-demo` for a separate demo API and database. Render's own `RENDER=true` also forces PostgreSQL mode. Do not set `CHA_BAGAN_STORE_BACKEND=memory`.
- Set `CHA_BAGAN_STORE_BACKEND=postgres` and `CHA_BAGAN_PG_DSN` as a secret. Use a PostgreSQL URI with `sslmode=require`, `verify-ca`, or `verify-full`. Do not set `CHA_BAGAN_PG_PASSWORD_FILE` at the same time. Local development retains the password-file configuration.
- Set `CHA_BAGAN_CORS_ORIGINS` to the **exact confirmed** Vercel HTTPS origin, without a path or wildcard. Localhost ports 5173 remain allowed. Cross-origin requests can use bearer authorization; credentialed CORS is disabled because demo cookies use the same-origin proxy.
- Set `CHA_BAGAN_AUTH_PRINCIPALS_FILE` to a private mounted file containing the existing seeded principals. Never place token values, password files, or DSNs in the repository or browser environment.
- Run `python -m backend.adapters.persistence.install` as Render's pre-deploy command where supported, or as a separately gated migration job before starting the API and worker. Start the API with the existing Dockerfile command and configure a `/readyz` health check. Start the outbox worker separately with `python -m backend.application.worker --provider-db <persistent-simulated-provider-path>`; keep its provider database on a durable disk or another persistent path. The worker only accepts simulated providers.
- Verify `/readyz` reports PostgreSQL ready, restart the API and confirm persisted incident/history data, then verify outbox delivery and worker heartbeat on the same database. A missing or unreachable PostgreSQL prevents API startup. A failed migration prevents readiness.

Render's `RENDER` variable is [provided automatically](https://render.com/docs/environment-variables). External PostgreSQL connections require [TLS](https://render.com/docs/postgresql-creating-connecting). Render [pre-deploy commands](https://render.com/docs/deploys) are available only on supported service plans.

## Isolated demo configuration

Demo role switching is disabled unless **all** of these are configured in a separate demo service and database:

| Variable | Value |
| --- | --- |
| `CHA_BAGAN_DEMO_ROLES` | `1` |
| `CHA_BAGAN_DEPLOYMENT_MODE` | `isolated-demo` |
| `CHA_BAGAN_DEMO_ORIGIN` | Exact confirmed Vercel HTTPS origin |
| `CHA_BAGAN_DEMO_PROXY_SECRET` | Server-only random secret of at least 32 characters |
| `CHA_BAGAN_DEMO_ISOLATION_ID` | Unique random identifier of at least 16 characters |
| `CHA_BAGAN_DEMO_PRINCIPALS_FILE` | Private JSON file containing `{"roles":{"sre_on_call":"<seeded-subject>","sre_lead":"<seeded-subject>","mesh_owner":"<seeded-subject>","manager":"<seeded-subject>"}}` |

The allowlist subjects must already exist with exactly matching roles in `CHA_BAGAN_AUTH_PRINCIPALS_FILE`. After migration, explicitly mark **only the isolated demo database**:

```sql
INSERT INTO platform_audit.demo_environment (isolation_id, database_name)
VALUES ('<CHA_BAGAN_DEMO_ISOLATION_ID>', current_database());
```

API startup rejects demo mode without this marker. Do not connect the demo API to a production database. Real remediation is disabled in the worker and API regardless of demo role.

## Exact demo API contract for Tahmid

The Vercel **server-side** proxy must use a private `CHA_BAGAN_RENDER_BACKEND_URL` pointing to the confirmed Render API. The browser calls the same-origin proxy, not Render directly. The proxy verifies the browser's same-origin request, forwards cookies and `Set-Cookie`, injects `Origin: <CHA_BAGAN_DEMO_ORIGIN>` and `X-Cha-Bagan-Demo-Proxy: <server-only-secret>` on demo calls and subsequent cookie-authenticated API calls, and never exposes the secret or backend URL to browser JavaScript. The proxy must reject untrusted cross-site state-changing requests.

`POST /api/v1/session/demo` accepts JSON `{"role":"sre_lead"}`. The other allowed role identifiers are `sre_on_call`, `mesh_owner`, and `manager`. Success returns `200` with `{"subject":"<seeded-subject>","role":"sre_lead"}` and an opaque `cha_bagan_demo_session` cookie (`HttpOnly; Secure; SameSite=Lax; Path=/api/v1; Max-Age=900`). No bearer token appears in the body. Disabled mode, missing proxy authorization, wrong origin, and unseeded roles return `403`; more than ten attempts per proxy requester in ten minutes returns `429`. Attempts and revocations are stored in PostgreSQL audit tables. `POST /api/v1/session` returns the current actor while the cookie is valid. `DELETE /api/v1/session/demo` revokes the session and clears the cookie with `204`.

The cookie is accepted only with the server-side proxy header and exact Origin. It expires after 15 minutes and revocation is durable across replicas. Existing kill switch, approval, safety, scope, and idempotency checks remain on protected commands. The browser must never receive a seeded password, provider credential, permanent API token, proxy secret, or bearer token.
