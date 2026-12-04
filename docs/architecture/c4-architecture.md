# Cha-Bagan Incident Desk — C4 Architecture

- **Status:** Proposed — Drafted during pre-deadline architecture sprint for Sakib sign-off
- **Primary Owner:** Sakib (`feat/platform-recovery`)
- **Date:** 2026-12-04
- **Related Artifacts:** `AGENTS.md` (§3), `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§1, §2, §5, §9), `tests/architecture/test_boundaries.py`, `docs/adr/ADR-001` through `ADR-005`

This document describes Cha-Bagan Incident Desk at C4 Levels 1, 2, and 3, grounded in the repository's strict hexagonal boundaries (`backend/contracts/`, `backend/domain/`, `backend/intelligence/`, `backend/application/`, `backend/adapters/`, `backend/api/`, `frontend/`).

---

## Level 1 — System Context

Shows human operators, the Kolapata Pay service mesh & GitOps systems, Cha-Bagan Incident Desk, and optional external/local LLM providers.

```mermaid
flowchart LR
    ops["Operators\n(SRE On-Call, SRE Lead,\nMesh/Service Owner, Manager)"]
    desk["Cha-Bagan Incident Desk\n(Incident Triage, Attribution,\nGuarded Remediation & PIR)"]
    mesh["Kolapata Pay Telemetry Stack\n(OTel Collector, Prometheus,\nLoki, Tempo, Replay Fixtures)"]
    gitops["Kolapata Pay GitOps & Mesh\n(Gitea Config Repos,\nArgo CD / Controller Status)"]
    llm["External or Local LLM Provider\n(Ollama / OpenAI-Compatible API;\nOptional — Rules Fallback Available)"]

    ops -->|"HTTPS / REST Polling\n(/api/v1, Approvals, Kill Switch, PIR)"| desk
    desk -->|"Read-Only Signal & Change Queries\n(Metrics, Logs, Traces, Revisions)"| mesh
    desk -->|"Fenced GitOps Preview, PR,\nSync Observation & Lookup\n(Real Remediation Locked Off by Default)"| gitops
    desk -->|"Sanitized ObservationDigest +\nAllowlisted Tools (Untrusted Reply)"| llm
```

---

## Level 2 — Container Diagram

Shows the deployable runtime containers, dual-instance API + HAProxy topology, pure domain/intelligence core boundary, authoritative PostgreSQL event/outbox store, and external/fixture infrastructure.

```mermaid
flowchart TD
    ui["React + Vite Operator UI\n(frontend/ — Polling /api/v1,\nTrajectory, Approvals, Kill Switch)"]
    lb["HAProxy Load Balancer\n(haproxy:3.0-alpine —\nHealth-Checked API Routing)"]

    subgraph appTier["Stateless Application & Worker Tier"]
        api1["FastAPI Instance 1\n(backend/api/app.py,\n/api/v1, /livez, /readyz, /metrics)"]
        api2["FastAPI Instance 2\n(backend/api/app.py,\nShared-Nothing Horizontal Read/Write)"]
        app["Application & Worker Layer\n(backend/application/:\nPlatformIncidentCommand, Saga,\nOutbox Worker, Agent Bridge)"]
        core["Pure Domain & Intelligence Core\n(Stdlib + backend/contracts/ ONLY:\nbackend/domain/signals & safety,\nbackend/intelligence/evidence & agent)"]
    end

    subgraph adapters["Isolated Infrastructure Adapters (backend/adapters/*)"]
        adpPers["Persistence Adapter\n(persistence/: PostgresAuditStore,\nPostgresAuthorization, Memory Double)"]
        adpRem["Remediation Adapter\n(remediation/: Gitea GitOps,\nSimulated Cluster)"]
        adpTel["Telemetry & Change Adapters\n(telemetry/, changes/:\nFixtures & OTel Backends)"]
        adpReason["Reasoning Adapters\n(reasoning/: RulesReasoningAdapter,\nLlmReasoningAdapter, Fault)"]
    end

    pg[("PostgreSQL 16 Store\n(platform_audit.*:\nEvents, Reservations, Outbox,\nSafety Control, Sagas)")]
    gitea["Gitea & Observability Stack\n(gitea:1.23.8, Prometheus,\nLoki, Tempo, Fixtures)"]
    llm["LLM Endpoint\n(Ollama / External API)"]

    ui -->|"HTTP JSON (/api/v1)"| lb
    lb --> api1
    lb --> api2
    api1 --> app
    api2 --> app
    app --> core
    app --> adpPers
    app --> adpRem
    app --> adpTel
    app --> adpReason

    adpPers -->|"SQL (CAS, FOR UPDATE SKIP LOCKED)"| pg
    adpRem -->|"Loopback HTTP (Allowlisted Repos)"| gitea
    adpTel -->|"Read Queries / Fixture Files"| gitea
    adpReason -->|"Bounded HTTP Timeout (Optional)"| llm
```

---

## Level 3 — Component Diagram (Agent Core & Guardrail Pipeline)

Shows the pure-core bounded agent pipeline (`backend/intelligence/agent/`), its reasoning adapters (`backend/adapters/reasoning/`), read-only query ports, and the strict `IncidentCommand.handle` mutation gate.

```mermaid
flowchart TD
    ctx["Trusted Runtime Input\n(ObservationDigest, EvidenceBundle,\nToolRuntimeContext, SafetySnapshot,\nApprovalCheckpoint, Clock)"]

    subgraph agentCore["Pure Agent Core (backend/intelligence/agent/ — Stdlib + backend.contracts ONLY)"]
        loop["AgentLoop\n(loop.py — Bounded Observe-Plan-Act-Reflect,\nMid-Run runtime_refresher)"]
        guard["AgentGuardrails\n(guardrails.py — Input Sanitization,\nInjection Detector, Strict JSON Parser,\nSchema/Allowlist & Evidence Grounding)"]
        budget["BudgetTracker\n(budgets.py — 6 Physical-Clock Limits,\nConservative Token Bounds,\nRepeated-Plan & Ambiguous-Effect Breaker)"]
        auton["AutonomyController\n(autonomy.py — L0-L3 Gating,\nFresh Snapshot Check, L2 Digest Binding,\nKill-Switch & Takeover Fencing)"]
        reg["ToolRegistry\n(tools.py — Disjoint Read/Propose/Write\nToolSpec Validation & WriteExecutionPolicy Lock)"]
        traj["Trajectory & Learning/PIR\n(trajectory.py Redaction + Step Builder;\nLearning Precedents & PIR Synthesis)"]
    end

    subgraph reasonAdapters["Reasoning Port Adapters (backend/adapters/reasoning/)"]
        rules["RulesReasoningAdapter\n(Deterministic Offline Fallback)"]
        llmAdp["LlmReasoningAdapter\n(External/Local LLM Client)"]
        faultAdp["Fault Reasoning Double\n(Scenario R Adversarial Replay)"]
    end

    queries["Read-Only Queries Port\n(MetricsQuery, LogQuery,\nTraceQuery, ChangeEvent)"]
    domainGuards["Authoritative Domain Guards\n(evaluate_guards Protocol —\nTahmid Safety Chain)"]
    cmdGate["Sole Mutation Gate\n(IncidentCommand.handle ->\nPlatformIncidentCommand -> AuditStore)"]

    ctx --> loop
    loop -->|"1. Pre/Post/Dispatch Budget Checks"| budget
    loop -->|"2. Sanitize Inputs & Validate RawModelReply"| guard
    loop -->|"3. Reasoning.next_step (Sanitized)"| rules
    loop -.->|"Config-Selected Provider"| llmAdp
    loop -.->|"Fault Test Profile"| faultAdp
    loop -->|"4. Record Redacted TrajectoryStep"| traj
    loop -->|"5. Dispatch Validated ToolProposal"| reg

    reg -->|"Pre-Dispatch Autonomy, Kill & Approval Gate"| auton
    auton -->|"Mandatory Non-Simulated Guard Check"| domainGuards
    reg -->|"READ Tools Only"| queries
    reg -->|"PROPOSE & Fenced WRITE Tools Only\n(ActorRole.AGENT; Real Remediation Disabled)"| cmdGate
```

---

## Enforced Architectural Boundaries

All boundaries shown above are mechanically enforced by AST import analysis and runtime policy checks in [`tests/architecture/test_boundaries.py`](../../tests/architecture/test_boundaries.py):

| Layer / Package | Allowed Imports | Forbidden Imports / Invariants |
|---|---|---|
| `backend/contracts/` | Python stdlib, `backend.contracts.*` | No frameworks, no HTTP clients, no domain/adapter/app modules |
| `backend/domain/` | Python stdlib, `backend.contracts.*`, `backend.domain.*` | No frameworks, no HTTP clients, no adapters/application/intelligence |
| `backend/intelligence/evidence/` | Python stdlib, `backend.contracts.*`, `backend.intelligence.evidence.*` | No frameworks, no HTTP clients, no direct adapter or domain imports |
| `backend/intelligence/agent/` | Python stdlib, `backend.contracts.*`, `backend.intelligence.agent.*` | Strict hexagonal core: no `backend.adapters`, `backend.application`, `backend.api`, `backend.domain`, `backend.intelligence.evidence`, or HTTP clients; `WriteExecutionPolicy()` defaults `allow_write_dispatch=False`, `allow_real_remediation=False` |
| `backend/adapters/<owner>/` | Stdlib, `backend.contracts.*`, own adapter subpackage, external SDKs | Zero cross-owner imports across sibling `backend.adapters.<other>` packages |
| `backend/application/` & `backend/api/` | Composition root wiring ports and adapters | Sole mutation entry via `PlatformIncidentCommand`; no internal HTTP between branches |
