# AGENTS.md — Cha-Bagan Incident Desk

This file defines repository rules for AI agents and human contributors.

## 1. Branch & Integration Policy

- `main` holds stable, demonstrable promoted checkpoints.
- `playground` is the shared integration branch (do not use a `dev` branch).
- Feature work happens only on the assigned feature branches:
  - `feat/signals-domain` — Tahmid (Domain & Safety Engine)
  - `feat/evidence-engine` — Akib (Evidence & Causal Intelligence)
  - `feat/platform-recovery` — Sakib (Backend & Infrastructure)
  - `feat/agent-frontend` — Navid (Agentic AI & Frontend)
  - `feat/frontend` — Tahmid is the sole owner of `frontend/` on this branch. See [Frontend handoff](frontend/docs/HANDOFF.md).
- Merge tested slices into `playground` via reviewed PRs/merges; only green checkpoints are promoted to `main`.

## 2. Shared Contract Governance

- `docs/contracts/CHA-BAGAN_Contract_v0.1.md` is currently a **review draft**.
- Do not modify `docs/contracts/CHA-BAGAN_Contract_v0.1.md` or invent competing schemas/interfaces without joint sign-off from all four owners.
- Shared `backend/contracts/` definitions are edited only through the coordinated contract workflow after contract approval.

## 3. Architectural Boundaries

- `backend/domain/` and `backend/intelligence/` (`evidence/` and `agent/`) must remain pure core modules (importing only Python stdlib and `backend/contracts/`).
- No cross-owner adapter imports; adapters live under `backend/adapters/*` and implement core-owned protocols.
- No branch calls another branch over HTTP; only `frontend/` communicates with `backend/api/` over HTTP.
- All state mutations flow through `backend/application/` (`IncidentCommand`); `backend/intelligence/agent/` never bypasses authorization or directly mutates incident state.

## 4. Organizer Assets

- Preserve `fixtures/`, `tests/acceptance/`, `tests/check_cases.py`, `examples/api/`, `tools/`, `starter/`, and `infrastructure/stack/` semantics and paths.
- Never hard-code outcomes for fixture record IDs; judges may regenerate fixtures with a different `--seed`.

## 5. Hygiene & Security

- Never commit `.env`, API keys, credentials, `node_modules/`, `.venv/`, or large temporary artifacts.
- Verify `git status` and staged files before every commit.
