# Final integrated lifecycle acceptance readiness

Run from the repository root with the dedicated PostgreSQL password-file
environment already configured. The suite does not enable real remediation.

```powershell
.venv\Scripts\python.exe -m pytest -q -rs `
  tests/integration/platform/test_final_lifecycle_acceptance.py `
  tests/integration/platform/test_pipeline.py `
  tests/integration/platform/test_authorization.py `
  tests/integration/platform/test_safety_wiring.py `
  tests/integration/platform/test_worker.py `
  tests/integration/platform/test_verification_closure.py `
  tests/unit/agent/test_learning_pir.py
```

The first module is the **final acceptance gate**. It generates an authenticated
G1 incident in PostgreSQL, checks persisted SLI/correlation/impact history,
then reports `BLOCKED` as a pytest skip at the missing real attributor. It
deliberately cannot turn corrected fixture replay or injected stage results
into a generated-run acceptance pass. Its second test establishes the fixture
baseline: explicit attribution/plan blockers, kill-switch refusal and duplicate
retry, missing post-fix evidence, and rejected closure. The worker and verification modules cover
simulated receipt durability, duplicate execution, Scenario M's persistent
symptoms, authoritative verification and human closure as **separate component
tests**. Their green results never count as an integrated lifecycle pass.

| Acceptance stage | Existing probe | Current integrated status |
|---|---|---|
| G1 dynamic incident | Final gate uses authenticated G1 route and PostgreSQL | Generated intake persists |
| SLI, correlation, attribution, measured impact | Final G1 gate; `test_pipeline.py` | SLI/correlation/impact persist; **BLOCKED** at real attributor |
| Canonical plan | `test_plan_recovery.py`; `test_pipeline.py` injected planner | Tahmid's planner bound and safety snapshot verified; **BLOCKED** by real attributor |
| Human approval and safety | `test_authorization.py`, `test_safety_wiring.py` | Component-only |
| Simulated worker and durable receipt | `test_worker.py` | Component-only; real effects disabled |
| Duplicate submission | Final baseline; `test_worker.py` | Component-only |
| Authoritative simulated verification | `test_verification_closure.py` | Component-only with explicit fixture post-fix source |
| Human closure, audit history, PIR | `test_verification_closure.py`; `test_learning_pir.py` | Component-only; no integrated PIR API |
| Kill switch, missing evidence, failed recovery | Final baseline; Scenario M in `test_verification_closure.py` | Negative probes prepared |

After the real attributor is merged, continue the **same generated incident**
through canonical plan approval, simulated outbox receipt, server-owned post-fix
verification, closure and grounded PIR. The platform now maps a plan approval
to exact ActionRequest digests for actions with the snapshot's verified target
and revision; other actions remain unadmitted. Kill switch, approval and worker
revalidation remain mandatory. Preserve unique test keys, authorized actor identity, PostgreSQL
cleanup and a disabled real remediation destination. Do not convert this gate
to a pass until every stage is observed on that one incident, including the
three negative generated incidents.
