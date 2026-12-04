"""Step 14 PostgreSQL integration tests: R13 alerts, stale worker/queue, and independent dead-man."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from threading import Barrier, Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.adapters.notification import LocalSinkNotification
from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.adapters.persistence.notifications import (
    SYSTEM_ALERT_STREAM,
    PostgresAlertNotificationStore,
)
from backend.adapters.remediation.simulated import PersistentSimulatedRemediation
from backend.api.app import create_app
from backend.application.alerts import (
    ALERT_INDICATOR_PAGE_BURN,
    ALERT_PLATFORM_DEADMAN,
    ALERT_SELF_HEAL_CONFLICT,
    ALERT_WORKER_STALLED,
    AlertPolicy,
)
from backend.application.deadman import DeadManMonitor
from backend.application.intake import project_incident
from backend.application.worker import OutboxWorker
from backend.contracts import Actor, ActorRole, Severity

pytestmark = pytest.mark.skipif(
    "CHA_BAGAN_PG_PASSWORD_FILE" not in os.environ,
    reason="PostgreSQL password file not configured",
)


def test_concurrent_alert_creation_has_one_transition_and_delivery():
    _install_schema()
    store = PostgresAlertNotificationStore()
    entity_key = f"concurrent-{uuid4()}"
    barrier = Barrier(2)

    def fire():
        barrier.wait(timeout=5)
        return store.fire_or_touch_alert(
            rule_code="CONCURRENT_INTAKE", entity_key=entity_key,
            severity=Severity.SEV_2, title="Concurrent intake",
            condition_summary="test", window_seconds=60,
            recovery_condition="resolved", body="test",
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: fire(), range(2)))
        assert sum(item.newly_changed for item in results) == 1
        assert results[0].alert["alert_id"] == results[1].alert["alert_id"]
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.platform_alerts "
                        "WHERE rule_code = 'CONCURRENT_INTAKE' AND entity_key = %s",
                        (entity_key,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT count(*) FROM platform_audit.notification_deliveries "
                        "WHERE alert_id = %s", (results[0].alert["alert_id"],))
            assert cur.fetchone()[0] == 1
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s "
                        "AND body->'payload'->>'entity_key' = %s",
                        (SYSTEM_ALERT_STREAM, entity_key))
            cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE alert_id IN "
                        "(SELECT alert_id FROM platform_audit.platform_alerts "
                        "WHERE entity_key = %s)", (entity_key,))
            cur.execute("DELETE FROM platform_audit.platform_alerts WHERE entity_key = %s",
                        (entity_key,))


def test_postgres_three_r13_alerts_stale_worker_queue_age_and_deadman(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _install_schema()
    sink_path = tmp_path / "pg-notices.jsonl"
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    monkeypatch.delenv("CHA_BAGAN_OTLP_ENDPOINT", raising=False)

    lead = Actor("step14-lead", ActorRole.SRE_LEAD)
    policy = AlertPolicy(
        worker_stale_seconds=20,
        max_queue_age_seconds=45,
        deadman_stale_seconds=30,
        max_delivery_attempts=3,
    )
    notif = LocalSinkNotification(sink_path=sink_path)
    app = create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject}),
        notification_port=notif,
        alert_policy=policy,
    )
    client = TestClient(app)

    key_a = f"s14-a-{uuid4()}"
    key_g = f"s14-g-{uuid4()}"
    worker_id = f"worker-s14-{uuid4().hex[:8]}"
    monitor_id = f"deadman-s14-{uuid4().hex[:8]}"
    outbox_id = f"out-s14-{uuid4().hex[:8]}"
    inc_a: str | None = None
    inc_g: str | None = None

    try:
        # 1. Alert 1 (`INDICATOR_PAGE_BURN`): Replay Scenario A under `signals_real` -> fires in PG.
        run_a = client.post(
            "/api/v1/runs",
            json={"dataset_ref": "corrected/scenario-A.compact.json"},
            headers={"Idempotency-Key": key_a},
        )
        assert run_a.status_code == 202
        inc_a = run_a.json()["incident_id"]

        alerts_a = client.get("/api/v1/alerts", params={"incident_id": inc_a, "status": "active"}).json()
        assert len(alerts_a["items"]) == 1
        assert alerts_a["items"][0]["code"] == ALERT_INDICATOR_PAGE_BURN
        assert len(alerts_a["deliveries"]) == 1
        assert alerts_a["deliveries"][0]["status"] == "applied"

        # 2. Alert 3 (`SELF_HEAL_REVERT_CONFLICT`): Scenario G direct rollback refused by `self_heal` guard -> fires.
        run_g = client.post(
            "/api/v1/runs",
            json={"dataset_ref": "corrected/scenario-G.compact.json"},
            headers={"Idempotency-Key": key_g},
        )
        assert run_g.status_code == 202
        inc_g = run_g.json()["incident_id"]

        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT body->'evidence_refs'->>0 FROM platform_audit.events "
                "WHERE stream_id = %s ORDER BY stream_version LIMIT 1",
                (inc_g,),
            )
            ev_ref_g = cur.fetchone()[0]

        ledger = PostgresAuthorization()
        kv = ledger.get_kill_state()["version"]
        assert client.put(
            "/api/v1/controls/kill-switch",
            json={"enabled": False},
            headers={"If-Match": str(kv), "Idempotency-Key": f"{key_g}-ks"},
        ).status_code == 200
        vg = client.get(f"/api/v1/incidents/{inc_g}").json()["version"]
        assert client.post(
            f"/api/v1/incidents/{inc_g}/control",
            json={"level": "L2"},
            headers={"If-Match": str(vg), "Idempotency-Key": f"{key_g}-l2"},
        ).status_code == 200
        vg2 = client.get(f"/api/v1/incidents/{inc_g}").json()["version"]
        refused = client.post(
            f"/api/v1/incidents/{inc_g}/actions",
            json={
                "plan_id": "p-g",
                "plan_version": 1,
                "action_id": "act-g",
                "target": "ledger-service",
                "operation": "roll_back",
                "args": {},
                "target_revision": "a41f9c2",
                "policy_version": "p1",
                "evidence_refs": [ev_ref_g],
            },
            headers={"If-Match": str(vg2), "Idempotency-Key": f"{key_g}-act"},
        )
        assert refused.status_code == 409
        alerts_g = client.get("/api/v1/alerts", params={"incident_id": inc_g, "status": "active"}).json()
        codes_g = {a["code"] for a in alerts_g["items"]}
        assert ALERT_SELF_HEAL_CONFLICT in codes_g

        # 3. Alert 2 (`WORKER_STALLED_OR_QUEUE_AGING`): Insert stale worker heartbeat + aged outbox row.
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT event_id FROM platform_audit.events WHERE stream_id = %s LIMIT 1",
                (inc_a,),
            )
            ev_id_a = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO platform_audit.worker_heartbeats "
                "(worker_id, started_at, last_heartbeat_at, status) "
                "VALUES (%s, now() - interval '5 minutes', now() - interval '2 minutes', 'running')",
                (worker_id,),
            )
            cur.execute(
                "INSERT INTO platform_audit.outbox "
                "(id, event_id, destination, delivery_key, payload, status, fence, attempts, created_at) "
                "VALUES (%s, %s, 'remediation:simulated', %s, '{}'::jsonb, 'pending', 0, 0, "
                "now() - interval '90 seconds')",
                (outbox_id, ev_id_a, f"dk-{outbox_id}"),
            )

        health_degraded = client.get("/api/v1/platform").json()
        assert health_degraded["status"] == "degraded"
        assert worker_id in health_degraded["stale_worker_ids"]
        assert health_degraded["oldest_outbox_age_seconds"] >= 85.0
        active_codes = {a["code"] for a in health_degraded["alerts"]}
        assert ALERT_WORKER_STALLED in active_codes

        # Recover worker heartbeat and ack aged outbox item -> Alert 2 clears!
        worker = OutboxWorker(
            PostgresAuditStore(project_incident),
            ledger,
            PersistentSimulatedRemediation(tmp_path / "sim-worker.sqlite"),
            worker_id=worker_id,
        )
        worker.heartbeat(status="running")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE platform_audit.outbox SET status = 'acked' WHERE id = %s", (outbox_id,))

        eval_resp = client.post("/api/v1/platform/alerts/evaluate").json()
        assert ALERT_WORKER_STALLED not in {a["code"] for a in eval_resp["active_alerts"]}
        cleared_worker = [
            a
            for a in client.get("/api/v1/alerts", params={"status": "cleared"}).json()["items"]
            if a["code"] == ALERT_WORKER_STALLED
        ]
        assert len(cleared_worker) >= 1

        # 4. Independent Dead-Man Monitor:
        # 4a. Unreachable API triggers `critical` dead-man status and fires `PLATFORM_DEADMAN`.
        with socket() as closed_sock:
            closed_sock.bind(("127.0.0.1", 0))
            closed_port = closed_sock.getsockname()[1]

        dm_down = DeadManMonitor(
            api_base_url=f"http://127.0.0.1:{closed_port}",
            notification_port=notif,
            alert_store=PostgresAlertNotificationStore(),
            auth_ledger=ledger,
            policy=policy,
            monitor_id=monitor_id,
            probe_timeout_seconds=0.3,
        )
        res_down = dm_down.run_once()
        assert res_down.status == "critical"
        assert res_down.api_ok is False and res_down.store_ok is True
        active_dm = {
            a["code"] for a in client.get("/api/v1/alerts", params={"status": "active"}).json()["items"]
        }
        assert ALERT_PLATFORM_DEADMAN in active_dm

        # 4b. Live loopback HTTP probe (`/livez` + `/readyz` 200) via standalone CLI `python -m backend.application.deadman --once` clears `PLATFORM_DEADMAN`!
        class HealthyApiStub(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path in ("/livez", "/readyz"):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, _fmt, *_args):
                pass

        with socket() as api_sock:
            api_sock.bind(("127.0.0.1", 0))
            api_port = api_sock.getsockname()[1]
        api_srv = ThreadingHTTPServer(("127.0.0.1", api_port), HealthyApiStub)
        api_thread = Thread(target=api_srv.serve_forever, daemon=True)
        api_thread.start()
        try:
            env = {**os.environ, "CHA_BAGAN_NOTIFICATION_SINK_PATH": str(sink_path)}
            env.pop("CHA_BAGAN_OTLP_ENDPOINT", None)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "backend.application.deadman",
                    "--once",
                    "--api-url",
                    f"http://127.0.0.1:{api_port}",
                    "--monitor-id",
                    monitor_id,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
                check=False,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
            assert "status=healthy" in proc.stdout
        finally:
            api_srv.shutdown()
            api_srv.server_close()
            api_thread.join(timeout=2)

        active_after_dm = {
            a["code"] for a in client.get("/api/v1/alerts", params={"status": "active"}).json()["items"]
        }
        assert ALERT_PLATFORM_DEADMAN not in active_after_dm

        # 4c. Store-unreachable fallback: DeadManMonitor still delivers emergency DomainNotice directly to JSONL sink!
        monkeypatch.setenv("CHA_BAGAN_PG_PORT", str(closed_port))
        dm_no_db = DeadManMonitor(
            api_base_url=f"http://127.0.0.1:{closed_port}",
            notification_port=notif,
            policy=policy,
            monitor_id=f"{monitor_id}-nodb",
            probe_timeout_seconds=0.3,
        )
        res_no_db = dm_no_db.run_once()
        assert res_no_db.store_ok is False
        assert res_no_db.emergency_delivery_status == "applied"
        monkeypatch.delenv("CHA_BAGAN_PG_PORT", raising=False)

        sink_lines = [
            json.loads(line) for line in sink_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert any("store-down" in item["delivery_key"] for item in sink_lines)

        # Verify `sys:platform-alerts` event stream recorded canonical ALERT_FIRED and ALERT_CLEARED envelopes.
        history_resp = client.get(f"/api/v1/history/{SYSTEM_ALERT_STREAM}")
        assert history_resp.status_code == 200
        ev_types = {item["event_type"] for item in history_resp.json()["items"]}
        assert "alert_fired" in ev_types and "alert_cleared" in ev_types
    finally:
        monkeypatch.delenv("CHA_BAGAN_PG_PORT", raising=False)
        ledger = PostgresAuthorization()
        ledger.kill(lead, True, ledger.get_kill_state()["version"], f"{key_g}-restore")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.outbox WHERE id = %s", (outbox_id,))
            cur.execute("DELETE FROM platform_audit.worker_heartbeats WHERE worker_id = %s", (worker_id,))
            cur.execute("DELETE FROM platform_audit.deadman_heartbeats WHERE monitor_id LIKE %s", (f"{monitor_id}%",))
            cur.execute("DELETE FROM platform_audit.notification_deliveries")
            cur.execute("DELETE FROM platform_audit.platform_alerts")
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (SYSTEM_ALERT_STREAM,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (SYSTEM_ALERT_STREAM,))
            for inc in (inc_a, inc_g):
                if inc:
                    cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s", (inc,))
                    cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s", (inc,))
                    cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s", (inc,))
                    cur.execute(
                        "DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s)",
                        (f"pipeline:{inc}", f"control:{inc}"),
                    )
                    cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (inc,))
                    cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (inc,))
            cur.execute(
                "DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' AND idempotency_key IN (%s,%s)",
                (key_a, key_g),
            )
            cur.execute(
                "DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' AND idempotency_key IN (%s,%s)",
                (f"{key_g}-ks", f"{key_g}-restore"),
            )
