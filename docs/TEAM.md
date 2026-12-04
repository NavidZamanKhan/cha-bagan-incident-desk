# Team Ownership & Workflow

**Team:** Insomniacs

| Member | Responsibility | Branch | Owned Scope |
|---|---|---|---|
| Tahmid | Domain & Safety Engine | `feat/signals-domain` | `backend/domain/` (`signals/`, `safety/`), `backend/adapters/telemetry/`, corresponding tests & ADRs |
| Akib | Evidence & Causal Intelligence | `feat/evidence-engine` | `backend/intelligence/evidence/`, `backend/adapters/changes/`, corresponding tests & ADRs |
| Sakib | Backend & Infrastructure | `feat/platform-recovery` | `backend/application/`, `backend/api/`, `backend/adapters/persistence/`, `backend/adapters/remediation/`, `infrastructure/`, architecture tests & ADRs |
| Navid | Agentic AI & Frontend | `feat/agent-frontend` | `backend/intelligence/agent/`, `backend/adapters/reasoning/`, `frontend/`, agent/UI tests & ADRs |

## Branching Workflow

1. All feature branches originate from `playground`.
2. Pull/merge updates from `playground` regularly once `backend/contracts/` is approved and committed there.
3. Merge tested feature work into `playground`.
4. Lead promotes verified green checkpoints from `playground` to `main`.
