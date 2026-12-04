# Cha-Bagan Incident Desk

Bounded Agentic AI Incident Commander for a Service Mesh (AI Builders Hackathon 2026 — Team Insomniacs).

> **Current Phase:** Step 0.1 — Team ownership updated and `backend/intelligence/` split into `evidence/` and `agent/`. Shared contract (`docs/contracts/CHA-BAGAN_Contract_v0.1.md`) is a draft awaiting sign-off by all four owners. No domain, AI, persistence, remediation, or dashboard logic is implemented yet.

## Repository Structure

```text
backend/
  contracts/              # Shared DTOs and port protocols (contract-editor owned)
  domain/                 # Tahmid — Domain & Safety Engine
    signals/              # Signal normalization, SLI/burn/budget, impact & severity
    safety/               # Safety guard trace, recovery ladder, verification
  intelligence/
    evidence/             # Akib — Evidence correlation, dependency graph, causal attribution
    agent/                # Navid — Bounded agent loop, tool registry, guardrails, PIR
  application/            # Sakib — Runtime composition, IncidentCommand, lifecycle, worker
  adapters/
    telemetry/            # Tahmid — Fixture and live telemetry query adapters
    changes/              # Akib — Git, GitOps, k8s audit, feature-flag change adapters
    reasoning/            # Navid — LLM, deterministic rules, and faulty-model adapters
    persistence/          # Sakib — Event store, projections, outbox, idempotency
    remediation/          # Sakib — Git remediation and Saga executors
  api/                    # Sakib — FastAPI HTTP surface
frontend/                 # Navid — React + TypeScript + Vite operator UI
infrastructure/stack/     # Sakib — OTel Collector, Prometheus, Loki, Tempo, Grafana, HAProxy/nginx
fixtures/                 # Organizer-provided scenarios (A-H, corrected, advanced I-Q, variants, agentic R)
examples/api/             # Organizer-provided API examples
starter/                  # Organizer-provided fixture loader and config templates
tools/                    # Organizer-provided fixture generator, checker, and replay tools
tests/
  unit/                   # Unit and smoke tests
  integration/            # Integration tests
  acceptance/             # Organizer-provided acceptance cases (Part I & Part II)
  contracts/              # Contract conformance tests
  architecture/           # Boundary/import architecture tests
docs/
  contracts/              # Shared contract drafts (CHA-BAGAN_Contract_v0.1.md)
  architecture/           # Architecture diagrams and notes
  adr/                    # Architecture Decision Records
  TEAM.md                 # Team ownership and branch workflow
  STATUS.md               # Current repository status
```

## Branching Model

- `main`: Stable, demonstrable checkpoints only.
- `playground`: Shared integration branch where tested feature work is merged.
- `feat/signals-domain` — Tahmid (Domain & Safety Engine)
- `feat/evidence-engine` — Akib (Evidence & Causal Intelligence)
- `feat/platform-recovery` — Sakib (Backend & Infrastructure)
- `feat/agent-frontend` — Navid (Agentic AI & Frontend)

## Quick Verification (Skeleton)

- Organizer fixture & case checks:
  - `python tools/check_fixtures.py`
  - `python tests/check_cases.py`
- Backend smoke tests:
  - `python -m pytest tests/unit/test_smoke.py`
- Frontend build:
  - `cd frontend && npm.cmd run build` (or `npm run build` outside PowerShell)
