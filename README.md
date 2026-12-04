# Cha-Bagan Incident Desk

Bounded Agentic AI Incident Commander for a Service Mesh (AI Builders Hackathon 2026 — Team Insomniacs).

> **Current Phase:** Step 0 — Starter skeleton initialized. Shared contract (`docs/contracts/CHA-BAGAN_Contract_v0.1.md`) is a draft awaiting sign-off by all four owners. No domain, AI, persistence, remediation, or dashboard logic is implemented yet.

## Repository Structure

```text
backend/
  contracts/              # Shared DTOs and port protocols (contract-editor owned)
  domain/
    signals/              # Signal normalization, SLI/burn/budget, impact & severity
    safety/               # Safety guard trace, recovery ladder, verification
  intelligence/           # Evidence correlation, attribution, bounded reasoning
  application/            # Runtime composition, IncidentCommand, lifecycle, worker
  adapters/
    telemetry/            # Telemetry query/replay adapters
    reasoning/            # LLM/reasoning adapters
    changes/              # Change-stream adapters (git, gitops, k8s_audit, feature_flag)
    persistence/          # Event store, projections, outbox, idempotency
    remediation/          # Remediation executors
  api/                    # FastAPI HTTP surface
frontend/                 # React + TypeScript + Vite operator UI
infrastructure/stack/     # Local OTel Collector, Prometheus, Loki, Tempo, Grafana, nginx LB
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

- `main`: Stable promoted checkpoints only.
- `playground`: Integration branch where tested feature work is merged.
- `feat/signals-domain` (Navid)
- `feat/evidence-agent` (Akib)
- `feat/platform-recovery` (Sakib)
- `feat/operator-ui` (Tahmid)

## Quick Verification (Skeleton)

- Organizer fixture & case checks:
  - `python tools/check_fixtures.py`
  - `python tests/check_cases.py`
- Backend smoke tests:
  - `python -m pytest tests/unit/test_smoke.py`
- Frontend build:
  - `cd frontend && npm.cmd run build` (or `npm run build` outside PowerShell)
