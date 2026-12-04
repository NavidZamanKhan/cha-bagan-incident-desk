# ADR-005: Atomic Event Store, Idempotent Command Admission, and Fenced Transactional Outbox

- **Status:** Proposed — Drafted during pre-deadline architecture sprint for Sakib sign-off
- **Primary Owner:** Sakib (`feat/platform-recovery`)
- **Date:** 2026-12-04
- **Related Artifacts:** `backend/adapters/persistence/schema.sql`, `backend/adapters/persistence/authorization.py`, `backend/adapters/persistence/_postgres.py`, `backend/application/commands.py`, `backend/application/worker.py`, `docs/contracts/CHA-BAGAN_Contract_v0.1.md` (§2, §5, §9)

## Context

Cha-Bagan Incident Desk runs behind two stateless FastAPI instances behind an HAProxy load balancer plus an asynchronous remediation worker (R17). Concurrent operators, retried HTTP requests, mid-flight kill-switch activations, and sudden worker crashes create classic distributed consistency hazards:

- Duplicate HTTP retries or concurrent operator clicks must never execute a remediation twice.
- Reusing an `Idempotency-Key` with altered arguments must fail visibly (`409 IDEMPOTENCY_CONFLICT`) rather than silently applying stale or mutated parameters.
- A kill switch toggled on API instance A must serialize cleanly against an action admission on API instance B so no new effect is admitted after kill commits.
- Holding a PostgreSQL transaction open across an outbound Gitea or LLM HTTP call exhausts DB connection pools and risks split-brain state if the worker crashes after the remote call succeeds.

## Decision

1. **Append-Only Event Store (`platform_audit.streams`, `platform_audit.events`):**
   - All incident mutations, proposals, guard refusals, trajectories, approvals, and global control changes are persisted as immutable `EventEnvelope` v1 records (`event_id`, `stream_id`, `stream_version`, `event_type`, `schema_version`, `occurred_at`, `recorded_at`, `actor`, `correlation_id`, `causation_id`, `run_id`, `payload`, `evidence_refs`).
   - Database uniqueness constraints enforce `PRIMARY KEY (event_id)` and `UNIQUE (stream_id, stream_version)`. Projections (`IncidentView`) replay strictly by `stream_version` order (never wall-clock timestamps) with side effects disabled; older schema versions are upcast on read without mutating stored bytes.

2. **Optimistic Concurrency (`If-Match`) and Deterministic Lock Ordering:**
   - Every human mutation requires an explicit `expected_version` (HTTP `If-Match`) checked against `platform_audit.streams.version` locked via `SELECT ... FOR UPDATE`; mismatches audit the refusal (`platform_audit.refusal_audit`) and return `409 STALE_VERSION`.
   - Safety-critical mutations acquire the singleton global control row (`platform_audit.safety_control WHERE id = true FOR UPDATE`) **before** locking incident stream rows, guaranteeing consistent lock order (deadlock-free) and strict serialization between kill-switch toggles and action admissions.

3. **Scoped `Idempotency-Key` + Canonical Payload Digest (`platform_audit.reservations`):**
   - Command keys are scoped by `(scope_key, idempotency_key)` (incorporating incident + operation/target identity) and paired with `canonical_payload_digest` (sorted-key canonical JSON excluding transport-only fields).
   - After transport authentication and role authorization, idempotency lookup runs **before** stale-version checks:
     - Same `(scope_key, idempotency_key)` + same `payload_digest` returns the original persisted outcome (`replayed=True`), even if the incident has since advanced to `RESOLVED`.
     - Same `(scope_key, idempotency_key)` + different `payload_digest` records a conflict attempt in `platform_audit.command_attempts` and returns `409 IDEMPOTENCY_CONFLICT`.

4. **Single-Transaction Atomic Commit + Transactional Outbox (`platform_audit.outbox`):**
   - Within one short PostgreSQL transaction (containing **zero** network, LLM, or external provider calls), the store atomically performs:
     1. Idempotency reservation check/insert (`platform_audit.reservations`)
     2. Compare-and-swap stream version check and event append (`platform_audit.streams`, `platform_audit.events`)
     3. Outbox row enqueue (`platform_audit.outbox` with `UNIQUE (destination, delivery_key)`)
   - Any CAS or uniqueness failure rolls back the entire transaction cleanly.

5. **Fenced Worker Leases and Downstream Effect-Key Reconciliation (`platform_audit.outbox_executions`):**
   - Workers claim pending or expired outbox rows atomically using `FOR UPDATE SKIP LOCKED`, increment a monotonic `fence` token, set `lease_until` using PostgreSQL database time (`now()`), and commit the lease before executing external work.
   - `ack_outbox(outbox_id, fence)` and `release_outbox(outbox_id, fence)` verify exact `fence` equality so a stalled or zombie worker cannot overwrite a newer worker's state.
   - Because local fencing alone cannot guarantee remote exactly-once execution, every external step uses a collision-resistant, retry-independent `effect_key` (`make_effect_key(incident_id, action_digest, idempotency_key)`). On lease takeover or restart, the worker calls `Remediation.lookup(effect_key)` to reconcile provider state before retrying; ambiguous `ReceiptStatus.UNKNOWN` outcomes transition to `ambiguous` / human review rather than blind retry.

6. **Explicit Durability Labeling:**
   - PostgreSQL 16 (`PostgresAuditStore`, `PostgresAuthorization`) is the authoritative store for dual-instance durability and failover (R17).
   - `MemoryAuditStore` / `InMemoryAuditStore` (`NON_DURABLE = True`) exist strictly for Docker-free local development and unit testing and never claim distributed durability.

## Consequences

- **Positive:** Prevents duplicate remediation effects across retries and dual API instances; guarantees kill-switch serialization without long-lived DB locks; enables crash-safe worker recovery and auditable refusal history.
- **Trade-offs:** Adds schema and reconciliation complexity (`reservations`, `outbox`, `outbox_executions`, `sagas`, `saga_steps`) and requires external remediation providers to support deterministic effect keys or lookup markers (`Effect-Key` in GitOps PRs).
