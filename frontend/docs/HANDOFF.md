# Frontend handoff for Tahmid

Tahmid owns `frontend/` on `feat/frontend`. This branch contains the full repository and starts from verified `playground` checkpoint `efcd15e22c082c026ab212deceed00dde9d14498`. Use `playground` for reviewed integration and coordinate API contract changes with their backend owners.

## Start and verify

Use Node 26 and Python 3.12 or newer. In PowerShell from the repository root, start the frontend with these commands.

```powershell
Set-Location frontend
npm.cmd ci
npm.cmd run dev
```

Open `http://localhost:5173` and select **Mock Fixtures** for frontend development with no backend. Run `npm.cmd test` and `npm.cmd run build` from `frontend/` before handing off changes.

For **Live API**, start a local backend in a second PowerShell window from the repository root. Create and install the virtual environment once.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
$env:CHA_BAGAN_STORE_BACKEND = 'memory'
$env:CHA_BAGAN_PIPELINE_PROFILE = 'signals_real'
Remove-Item Env:CHA_BAGAN_OTLP_ENDPOINT,Env:CHA_BAGAN_NOTIFICATION_WEBHOOK_URL -ErrorAction SilentlyContinue
.\.venv\Scripts\python.exe -m uvicorn backend.api.app:app --host 127.0.0.1 --port 8000
```

Select **Live API** in the UI. Vite proxies `/api`, `/livez`, and `/readyz` to port 8000. This backend uses corrected replay fixtures and an in-memory store. It has SLI evaluation, and the merged correlator can be injected, but the default profile does not wire it or attribution yet.

## Contracts and completed functionality

The [OpenAPI document](../../docs/contracts/openapi.yaml) and [shared contract](../../docs/contracts/CHA-BAGAN_Contract_v0.1.md) describe the API surface. The [typed client and endpoint capability notes](../src/api/client.ts), [response validators](../src/api/validators.ts), and [recovery contracts](../src/state/f78Contracts.ts) show what the UI consumes. Use the capability notes when a documented endpoint is unavailable on the selected backend.

F1–F9 cover the operator shell, explicit live and mock modes, incident queue and scenario launch, SLO and impact, evidence and attribution, agent trajectory and controls, recovery and approval, split verification and closure, review, audit and platform health, and the at-a-glance brief and lifecycle. Live errors and unsupported capabilities have explicit states.

## U1–U5 redesign

| Stage | Scope |
| --- | --- |
| U1 | Included. Theme tokens, Lucide icons, scoped Tailwind utilities without Preflight, shared controls, and a triage styling pilot. |
| U2 | Refine the shell and navigation. Establish the desktop incident hierarchy with one Scenario A screen at 1366×768 before extending it. |
| U3 | Make the incident briefing, safe next action, evidence, and agent trajectory easy to scan. Fix the existing Evidence Explorer overflow at 1024 px. |
| U4 | Apply the design to recovery, scenarios, review and reporting, and platform health while preserving existing workflows. |
| U5 | Verify keyboard access, reduced motion, responsive layouts, and production behavior in both data modes. |

## Safety restrictions

- Keep real remediation disabled and the live kill switch active for demos. Never use the live action endpoint to preview an action because the endpoint reserves effects.
- Keep approvals bound to the exact plan version and action digest. Preserve required `If-Match` and `Idempotency-Key` handling, trusted actor authorization, and backend-authoritative state. Wait for the backend response before updating safety-critical UI state.
- Keep cause removal and symptom resolution separate. Enable closure only when allowed by authoritative verification.
- Label fixture data and unavailable capabilities explicitly. Never fall back from live to mock or present inferred attribution, missing evidence, or remediation as a confirmed result.
