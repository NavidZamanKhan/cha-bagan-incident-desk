# Team Ownership & Workflow

**Team:** Insomniacs

| Member | Branch | Owned Scope |
|---|---|---|
| Navid | `feat/signals-domain` | `backend/domain/signals/`, `backend/domain/safety/`, `backend/adapters/telemetry/`, corresponding tests & ADRs |
| Akib | `feat/evidence-agent` | `backend/intelligence/`, `backend/adapters/reasoning/`, `backend/adapters/changes/`, corresponding tests & ADRs |
| Sakib | `feat/platform-recovery` | `backend/application/`, `backend/api/`, `backend/adapters/persistence/`, `backend/adapters/remediation/`, `infrastructure/`, architecture tests & ADRs |
| Tahmid | `feat/operator-ui` | `frontend/`, UI tests, demo & acceptance coordination |

## Branching Workflow

1. All feature branches originate from `playground`.
2. Pull/merge updates from `playground` regularly once `backend/contracts/` is approved and committed there.
3. Merge tested feature work into `playground`.
4. Lead promotes verified green checkpoints from `playground` to `main`.
