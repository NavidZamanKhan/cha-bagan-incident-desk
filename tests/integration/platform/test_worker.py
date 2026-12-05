"""PostgreSQL integration tests for Step 9 worker, fencing, retries, and crash recovery."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization, make_effect_key
from backend.adapters.remediation.simulated import PersistentSimulatedRemediation
from backend.api.app import create_app
from backend.application.commands import PlatformIncidentCommand
from backend.application.intake import ReplayIntake, project_incident
from backend.application.worker import DELIVERY_SEMANTICS, OutboxWorker
from backend.contracts import (
    Actor,
    ActorRole,
    AutonomyLevel,
    ClockMode,
    CommandRequest,
    EventType,
    GuardOutcome,
    GuardTrace,
    ReceiptStatus,
    Run,
    RunReading,
    RunStatus,
    SafetySnapshot,
    TimeWindow,
    canonical_payload_digest,
)


def _setup_approved_incident(
    store: PostgresAuditStore,
    ledger: PostgresAuthorization,
    lead: Actor,
    action_payload: dict,
    *,
    plan_version: int = 1,
) -> tuple[str, str, str, int]:
    """Create incident, set L2, propose plan, approve action, clear kill switch."""
    window = TimeWindow("2026-12-03T00:00:00Z", "2026-12-03T00:05:00Z")
    run = Run(f"run-{uuid4()}", "corrected/scenario-A.compact.json", RunReading.CORRECTED,
              "test-hash", ClockMode.REPLAY, window, window, "fixture", "test-v1",
              RunStatus.DEGRADED)
    intake_key = f"worker-intake-{uuid4()}"
    _, incident_id, _ = ReplayIntake(store).start(run, key=intake_key, metric_ids=("MET-A1",))
    service = PlatformIncidentCommand(store, ledger, frozenset({lead.subject}))
    ctrl = service.handle(CommandRequest("control", incident_id, run.id, payload={"level": "L2"}),
                          lead, 1, f"{intake_key}-ctrl")
    assert ctrl.status is ReceiptStatus.APPLIED
    action_digest = canonical_payload_digest(action_payload)
    with _connect() as conn, conn.cursor() as cur:
        ledger._append(cur, incident_id, run.id, lead, EventType.PLAN_PROPOSED,
                       {"action_digest": action_digest, "plan_version": plan_version})
    ver = store.load_projection(incident_id).version
    approved = service.handle(
        CommandRequest("decision", incident_id, run.id,
                       payload={"decision": "approve", "action_digest": action_digest,
                                "plan_version": plan_version}),
        lead, ver, f"{intake_key}-approve",
    )
    assert approved.status is ReceiptStatus.APPLIED
    kill_state = ledger.get_kill_state()
    if kill_state["kill_enabled"]:
        cleared = ledger.kill(lead, False, kill_state["version"], f"{intake_key}-kill-clear")
        assert cleared.status is ReceiptStatus.APPLIED
    return incident_id, run.id, intake_key, approved.version or ver


def _reserve_action(
    ledger: PostgresAuthorization,
    incident_id: str,
    run_id: str,
    lead: Actor,
    action_payload: dict,
    expected_version: int,
    idem_key: str,
    *,
    max_actions_per_hour: int = 10,
) -> tuple[int, str]:
    kv = ledger.get_kill_state()["version"]
    snap = SafetySnapshot(
        incident_id, expected_version, str(action_payload["target"]),
        action_payload.get("target_revision"), None, lead, AutonomyLevel.L2,
        False, kv, "test-policy", "2026-12-04T00:00:00Z",
    )
    outcome = ledger.reserve(
        CommandRequest("reserve_action", incident_id, run_id, payload=action_payload),
        lead, expected_version, idem_key, GuardTrace((), GuardOutcome.PASS), True,
        max_actions_per_hour, snap,
    )
    assert outcome.status is ReceiptStatus.PENDING and outcome.version is not None
    effect_key = make_effect_key(incident_id, canonical_payload_digest(action_payload), idem_key)
    return outcome.version, effect_key


def _cleanup(incident_ids: list[str], intake_keys: list[str], worker_ids: list[str], lead: Actor) -> None:
    ledger = PostgresAuthorization()
    ks = ledger.get_kill_state()
    if not ks["kill_enabled"]:
        ledger.kill(lead, True, ks["version"], f"cleanup-kill-{uuid4()}")
    with _connect() as conn, conn.cursor() as cur:
        for wid in worker_ids:
            cur.execute("DELETE FROM platform_audit.worker_heartbeats WHERE worker_id = %s", (wid,))
        for iid in incident_ids:
            cur.execute("DELETE FROM platform_audit.outbox_executions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)", (iid,))
            cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s)",
                        (f"transition:{iid}", f"control:{iid}", f"decision:{iid}"))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (iid,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (iid,))
        for key in intake_keys:
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' "
                        "AND idempotency_key = %s", (key,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key LIKE %s", (f"{key}%",))


def test_concurrent_workers_idempotency_and_non_invalidating_progress(tmp_path: Path):
    _install_schema()
    lead = Actor("worker-lead", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider = PersistentSimulatedRemediation(tmp_path / "concurrent.db")
    payload = {"target": "ledger", "target_revision": "sim-rev-1", "plan_version": 1,
               "evidence_refs": ["MET-A1"]}
    incidents, keys, workers = [], [], [f"cw-{i}-{uuid4().hex[:6]}" for i in range(4)]
    try:
        inc_id, run_id, intake_key, ver = _setup_approved_incident(store, ledger, lead, payload)
        incidents.append(inc_id)
        keys.append(intake_key)
        v1, eff1 = _reserve_action(ledger, inc_id, run_id, lead, payload, ver, "cmd-1")
        # Duplicate command key replays without adding a second outbox row.
        kv = ledger.get_kill_state()["version"]
        dup = ledger.reserve(
            CommandRequest("reserve_action", inc_id, run_id, payload=payload),
            lead, ver, "cmd-1", GuardTrace((), GuardOutcome.PASS), True, 10,
            SafetySnapshot(inc_id, ver, "ledger", None, None, lead, AutonomyLevel.L2,
                           False, kv, "test-policy", "2026-12-04T00:00:00Z"),
        )
        assert dup.replayed is True and dup.status is ReceiptStatus.PENDING
        v2, eff2 = _reserve_action(ledger, inc_id, run_id, lead, payload, v1, "cmd-2")

        # Run 4 concurrent workers; each effect must execute once.
        def run_worker(wid: str) -> str:
            w = OutboxWorker(store, ledger, provider, worker_id=wid, lease_seconds=15)
            return w.run_once().outcome

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(run_worker, workers))
        assert results.count("applied") == 2
        assert provider.execution_count(eff1) == 1
        assert provider.execution_count(eff2) == 1
        executed = [event for event in store.read(inc_id)
                    if event.event_type is EventType.ACTION_EXECUTED]
        assert len(executed) == 2
        for event in executed:
            receipt = event.payload["receipt"]
            assert receipt["effect_key"] == event.payload["effect_key"]
            assert receipt["target"] == event.payload["target"] == "ledger"
            assert receipt["provider_ref"] == event.payload["provider_ref"]
            assert receipt["applied_at"] == event.payload["applied_at"]
            assert event.payload["requested_target_revision"] == "sim-rev-1"
            assert event.payload["simulated"] is True
            assert event.payload["external_execution"] is False

        # Internal worker action_executed events must NOT invalidate the still-valid approval!
        latest_ver = store.load_projection(inc_id).version
        _v3, eff3 = _reserve_action(ledger, inc_id, run_id, lead, payload, latest_ver, "cmd-3")
        w_extra = OutboxWorker(store, ledger, provider, worker_id=workers[0], lease_seconds=15)
        res3 = w_extra.run_once()
        assert res3.outcome == "applied"
        assert provider.execution_count(eff3) == 1
        assert v2 < latest_ver
    finally:
        _cleanup(incidents, keys, workers, lead)


def test_expired_lease_and_stale_worker_fencing_rejection(tmp_path: Path):
    _install_schema()
    lead = Actor("fence-lead", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider = PersistentSimulatedRemediation(tmp_path / "fencing.db")
    payload = {"target": "ledger", "plan_version": 1, "evidence_refs": ["MET-A1"]}
    incidents, keys, workers = [], [], [f"stale-a-{uuid4().hex[:6]}", f"fresh-b-{uuid4().hex[:6]}"]
    try:
        inc_id, run_id, intake_key, ver = _setup_approved_incident(store, ledger, lead, payload)
        incidents.append(inc_id)
        keys.append(intake_key)
        _, eff_key = _reserve_action(ledger, inc_id, run_id, lead, payload, ver, "fence-cmd")

        claim_a = store.claim_outbox(workers[0], lease_seconds=10)
        assert claim_a is not None and claim_a.fence == 1
        # Simulate Worker A stall until lease expires.
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE platform_audit.outbox SET lease_until = now() - interval '5 seconds' "
                        "WHERE id = %s", (claim_a.outbox_id,))

        # Worker B claims with fence=2 and completes cleanly.
        worker_b = OutboxWorker(store, ledger, provider, worker_id=workers[1], lease_seconds=15)
        res_b = worker_b.run_once()
        assert res_b.outcome == "applied" and res_b.fence == 2

        events_before = len(store.read(inc_id))
        # Stale Worker A (fence=1) cannot admit OR commit completion records.
        stale_admit = ledger.admit_outbox_execution(claim_a.outbox_id, claim_a.fence, workers[0])
        assert stale_admit.outcome == "stale_lease"
        stale_complete = ledger.complete_outbox_execution(
            claim_a.outbox_id, claim_a.fence, workers[0],
            incident_id=inc_id, run_id=run_id, actor=lead,
            final_status="applied", event_type=EventType.ACTION_EXECUTED,
            event_payload={"stale": True},
        )
        assert stale_complete is False
        assert len(store.read(inc_id)) == events_before
        assert provider.execution_count(eff_key) == 1
    finally:
        _cleanup(incidents, keys, workers, lead)


def test_real_worker_process_crash_and_restart_reconciliation_under_kill_switch(tmp_path: Path):
    _install_schema()
    lead = Actor("crash-lead", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider_db = tmp_path / "crash-provider.db"
    provider = PersistentSimulatedRemediation(provider_db)
    payload = {"target": "ledger", "plan_version": 1, "evidence_refs": ["MET-A1"]}
    w_crash = f"proc-crash-{uuid4().hex[:6]}"
    w_recover = f"proc-recover-{uuid4().hex[:6]}"
    incidents, keys, workers = [], [], [w_crash, w_recover]
    try:
        inc_id, run_id, intake_key, ver = _setup_approved_incident(store, ledger, lead, payload)
        incidents.append(inc_id)
        keys.append(intake_key)
        _, eff_key = _reserve_action(ledger, inc_id, run_id, lead, payload, ver, "crash-cmd")
        provider.set_fault(eff_key, "crash_after_apply", remaining=1)

        env = os.environ.copy()
        env["CHA_BAGAN_SIM_PROVIDER_DB"] = str(provider_db)
        # Process 1 applies effect to SQLite then terminates via os._exit(137) before PG ack!
        crashed = subprocess.run(
            [sys.executable, "-m", "backend.application.worker",
             "--once", "--lease-seconds", "1", "--worker-id", w_crash,
             "--provider-db", str(provider_db)],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        assert crashed.returncode == 137
        assert provider.execution_count(eff_key) == 1

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status, admitted_at FROM platform_audit.outbox_executions "
                        "WHERE effect_key = %s", (eff_key,))
            row = cur.fetchone()
            assert row is not None and row[0] == "admitted" and row[1] is not None

        # Enable kill switch BEFORE restart: previously admitted effect MUST still reconcile!
        ks = ledger.get_kill_state()
        killed = ledger.kill(lead, True, ks["version"], f"{intake_key}-kill-on")
        assert killed.status is ReceiptStatus.APPLIED

        # Wait for the 1-second lease from crashed worker to expire.
        time.sleep(1.3)

        # Process 2 starts fresh, re-claims expired lease, reconciles via SQLite lookup.
        recovered = subprocess.run(
            [sys.executable, "-m", "backend.application.worker",
             "--once", "--lease-seconds", "15", "--worker-id", w_recover,
             "--provider-db", str(provider_db)],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        assert recovered.returncode == 0, recovered.stderr
        assert provider.execution_count(eff_key) == 1  # No duplicate external execution!

        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT o.status, e.status, e.reconciled_at, e.last_fence "
                        "FROM platform_audit.outbox o "
                        "JOIN platform_audit.outbox_executions e ON e.outbox_id = o.id "
                        "WHERE e.effect_key = %s", (eff_key,))
            ob_status, ex_status, rec_at, fence = cur.fetchone()
            assert ob_status == "acked"
            assert ex_status == "reconciled"
            assert rec_at is not None
            assert fence >= 2

        events = store.read(inc_id)
        replayed = [e for e in events if e.event_type is EventType.ACTION_REPLAYED]
        assert len(replayed) == 1
        assert replayed[0].payload["reconciled"] is True
        assert replayed[0].payload["delivery_semantics"] == DELIVERY_SEMANTICS
    finally:
        _cleanup(incidents, keys, workers, lead)


def test_kill_switch_blocks_new_effect_and_non_simulated_destination_refused(tmp_path: Path):
    _install_schema()
    lead = Actor("kill-lead", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider = PersistentSimulatedRemediation(tmp_path / "kill-gate.db")
    payload = {"target": "ledger", "plan_version": 1, "evidence_refs": ["MET-A1"]}
    wid = f"kill-w-{uuid4().hex[:6]}"
    incidents, keys, workers = [], [], [wid]
    try:
        inc_id, run_id, intake_key, ver = _setup_approved_incident(store, ledger, lead, payload)
        incidents.append(inc_id)
        keys.append(intake_key)
        _, eff_key = _reserve_action(ledger, inc_id, run_id, lead, payload, ver, "kill-cmd")

        # Enable kill switch AFTER enqueue, BEFORE worker claims.
        ks = ledger.get_kill_state()
        assert ledger.kill(lead, True, ks["version"], f"{intake_key}-kill-now").status is ReceiptStatus.APPLIED

        worker = OutboxWorker(store, ledger, provider, worker_id=wid, lease_seconds=15)
        res = worker.run_once()
        assert res.outcome == "refused" and res.detail == "KILL_SWITCH_ENABLED"
        assert provider.execution_count(eff_key) == 0

        # Also verify non-simulated destination is refused fail-closed.
        with _connect() as conn, conn.cursor() as cur:
            ev_id = store.read(inc_id)[-1].event_id
            bad_outbox = f"out-bad-{uuid4()}"
            cur.execute(
                "INSERT INTO platform_audit.outbox "
                "(id, event_id, destination, delivery_key, payload, status, fence, attempts) "
                "VALUES (%s, %s, 'remediation:git', %s, %s, 'pending', 0, 0)",
                (bad_outbox, ev_id, f"git-{uuid4()}",
                 Jsonb({"incident_id": inc_id, "run_id": run_id, "execution_mode": "real"})),
            )
        bad_res = worker.run_once()
        assert bad_res.outcome == "refused" and bad_res.detail == "REAL_REMEDIATION_DISABLED"
    finally:
        _cleanup(incidents, keys, workers, lead)


def test_retries_backoff_ambiguous_halt_and_platform_health(tmp_path: Path):
    _install_schema()
    lead = Actor("retry-lead", ActorRole.SRE_LEAD)
    store = PostgresAuditStore(project_incident)
    ledger = PostgresAuthorization()
    provider = PersistentSimulatedRemediation(tmp_path / "retry.db")
    payload = {"target": "ledger", "plan_version": 1, "evidence_refs": ["MET-A1"]}
    wid = f"retry-w-{uuid4().hex[:6]}"
    incidents, keys, workers = [], [], [wid]
    try:
        inc_id, run_id, intake_key, ver = _setup_approved_incident(store, ledger, lead, payload)
        incidents.append(inc_id)
        keys.append(intake_key)

        # Case A: Transient pre-effect failure retries with backoff then succeeds.
        v1, eff_retry = _reserve_action(ledger, inc_id, run_id, lead, payload, ver, "retry-cmd")
        provider.set_fault(eff_retry, "transient_pre_effect", remaining=2)
        worker = OutboxWorker(store, ledger, provider, worker_id=wid, lease_seconds=15,
                              max_attempts=3, base_backoff_seconds=0.1)
        r1 = worker.run_once()
        assert r1.outcome == "retry_scheduled"
        time.sleep(0.15)
        r2 = worker.run_once()
        assert r2.outcome == "retry_scheduled"
        time.sleep(0.25)
        r3 = worker.run_once()
        assert r3.outcome == "applied"
        assert provider.execution_count(eff_retry) == 1

        # Case B: Ambiguous outcome halts immediately without blind retry.
        cur_ver = store.load_projection(inc_id).version
        _v2, eff_amb = _reserve_action(ledger, inc_id, run_id, lead, payload, cur_ver, "amb-cmd")
        provider.set_fault(eff_amb, "ambiguous_outcome", remaining=1)
        r_amb = worker.run_once()
        assert r_amb.outcome == "ambiguous"
        assert worker.run_once().claimed is False  # Not re-queued for blind retry!

        # Case C: Non-authoritative NOT_FOUND on reconciliation halts as ambiguous (no blind retry).
        cur_ver2 = store.load_projection(inc_id).version
        _v3, eff_non_auth = _reserve_action(ledger, inc_id, run_id, lead, payload, cur_ver2, "nonauth-cmd")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE platform_audit.outbox_executions SET admitted_at = now(), status = 'admitted' "
                        "WHERE effect_key = %s", (eff_non_auth,))
        non_auth_provider = PersistentSimulatedRemediation(
            tmp_path / "nonauth.db", supports_authoritative_not_found=False,
        )
        non_auth_worker = OutboxWorker(store, ledger, non_auth_provider, worker_id=wid, lease_seconds=15)
        r_na = non_auth_worker.run_once()
        assert r_na.outcome == "ambiguous"

        # PlatformHealth contract verification with live worker heartbeat and ambiguous alert.
        client = TestClient(create_app())
        health = client.get("/api/v1/platform")
        assert health.status_code == 200
        body = health.json()
        for field in ("status", "durable_store", "telemetry_mode", "kill_switch_enabled", "alerts"):
            assert field in body
        assert body["durable_store"] is True
        assert body["worker_status"] == "healthy"
        assert body["workers_active"] >= 1
        assert body["outbox_ambiguous"] >= 2
        assert any(a["code"] == "AMBIGUOUS_OUTBOX_EFFECTS" for a in body["alerts"])
        assert v1 > ver
    finally:
        _cleanup(incidents, keys, workers, lead)
