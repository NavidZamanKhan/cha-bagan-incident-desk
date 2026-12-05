# Final integrated lifecycle acceptance readiness

Run the focused acceptance module with the existing private PostgreSQL password-file configuration. Real remediation remains disabled.

```powershell
.venv\Scripts\python.exe -m pytest -q tests/integration/platform/test_final_lifecycle_acceptance.py
```

The authenticated generated G1 run now persists measured SLI, evidence correlation, run-scoped ChangeRecords, a DependencyGraph, PROPOSED attribution, impact, and Tahmid's pending canonical plan. A fresh app instance reads the same attribution from PostgreSQL. The incident API hides attribution, graph, and plan from unauthenticated reads. Human approval binds the exact plan action digest.

The same generated run does **not** reach an executed action. Its synthetic source has no controller inventory; the authoritative safety snapshot therefore reports unknown controller state and the action is refused with `SAFETY_HOLD` / `CONTROLLER_STATE_UNKNOWN`. A same-key retry stays refused and the outbox remains empty. Verification with no effect returns `unknown` with separate null cause and symptom verdicts. No closure or PIR is claimed.

| Stage | Current evidence |
|---|---|
| G1 intake through canonical plan | Authenticated PostgreSQL acceptance passes |
| Exact human approval | Acceptance passes; no effect implied |
| Safety admission | Held on missing run-scoped controller inventory |
| Simulated worker and receipt | Blocked by safety hold; separate worker tests exercise the mechanism |
| Independent post-fix verification | No server-owned generated post-fix source; remains `unknown` |
| Closure and PIR | Not reached; separate component tests do not establish an integrated pass |

An eventual generated-run continuation needs explicitly labelled, run-scoped simulated controller inventory and independent post-fix observations tied to the executed simulated effect and observation window. Neither may be represented as actual controller synchronization. The guard and verification gates remain in force.
