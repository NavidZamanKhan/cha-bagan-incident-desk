# Repository Status

- **Stage:** Step 0.1 — Team assignments redistributed and `backend/intelligence/` split into `evidence/` (Akib) and `agent/` (Navid).
- **Target Python Runtime:** Python 3.12+ (verified locally on Python 3.13.5).
- **Contract Status:** `docs/contracts/CHA-BAGAN_Contract_v0.1.md` updated for revised ownership and module boundaries; still a review draft awaiting sign-off by all four AI managers.
- **Implemented:**
  - Agreed directory skeleton and importable `backend.*` packages (including `backend.intelligence.evidence` and `backend.intelligence.agent`).
  - Minimal FastAPI app (`backend/api/app.py`) with temporary `/livez` and `/readyz` health endpoints.
  - Minimal React + TypeScript + Vite scaffold (`frontend/`).
  - Organizer fixtures, acceptance cases, API examples, generators/tools, starter configs, and `infrastructure/stack/` preserved.
- **Not Yet Implemented (Frozen until contract sign-off):**
  - Domain & safety engine (`backend/domain/`), evidence & causal intelligence (`backend/intelligence/evidence/`), bounded agent loop (`backend/intelligence/agent/`), persistence/application (`backend/application/`, `backend/adapters/`), remediation, and operator UI features.
