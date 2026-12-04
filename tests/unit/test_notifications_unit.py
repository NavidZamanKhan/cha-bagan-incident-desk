"""Step 14 unit tests: Notification port, 3 R13/14B alerts, dedupe, bounded retries, metrics."""

from __future__ import annotations

import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from threading import Thread
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from backend.adapters.notification import LocalSinkNotification
from backend.adapters.persistence.memory import MemoryAuditStore
from backend.adapters.persistence.notifications import (
    SYSTEM_ALERT_STREAM,
    MemoryAlertNotificationStore,
)
from backend.adapters.telemetry.runtime import configure_telemetry
from backend.api.app import create_app
from backend.application.alerts import (
    ALERT_INDICATOR_PAGE_BURN,
    ALERT_WORKER_STALLED,
    AlertPolicy,
    PlatformAlertService,
)
from backend.application.intake import project_incident
from backend.contracts import (
    DataQuality,
    DeliveryReceipt,
    DomainNotice,
    EventType,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    Notification,
    ReceiptStatus,
    Scope,
    Severity,
    SliEvaluation,
    SliMethod,
    SyncObservation,
    TimeWindow,
    Verification,
    VerificationDisposition,
)


def test_local_sink_notification_conforms_deduplicates_and_survives_restart(tmp_path: Path):
    sink_file = tmp_path / "notices.jsonl"
    adapter = LocalSinkNotification(sink_path=sink_file)
    assert isinstance(adapter, Notification)
    assert adapter.lookup("key-1") is None

    notice = DomainNotice(
        notice_id="ntc-1",
        incident_id="inc-1",
        run_id="run-1",
        severity=Severity.SEV_1,
        title="Page burn",
        body="Burn crossed 14.4x",
        evidence_refs=("ev-1",),
    )
    r1 = adapter.deliver(notice, "key-1")
    assert r1.status is ReceiptStatus.APPLIED
    assert r1.delivered_at is not None

    # Duplicate call does not append a second line to the JSONL ledger.
    r2 = adapter.deliver(notice, "key-1")
    assert r2 == r1
    assert len(sink_file.read_text(encoding="utf-8").splitlines()) == 1

    # Fresh adapter instance reloads receipts from disk and suppresses duplicate delivery.
    restarted = LocalSinkNotification(sink_path=sink_file)
    looked_up = restarted.lookup("key-1")
    assert looked_up is not None and looked_up.status is ReceiptStatus.APPLIED
    r3 = restarted.deliver(notice, "key-1")
    assert r3 == looked_up
    assert len(sink_file.read_text(encoding="utf-8").splitlines()) == 1

    # Non-loopback webhook URLs are rejected strictly.
    with pytest.raises(ValueError, match="loopback"):
        LocalSinkNotification(webhook_url="https://example.com/webhook")


def test_local_sink_loopback_webhook_delivery():
    class WebhookHandler(BaseHTTPRequestHandler):
        keys: ClassVar[list[str]] = []

        def do_POST(self):
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.keys.append(self.headers.get("X-Delivery-Key", ""))
            self.send_response(202)
            self.end_headers()

        def log_message(self, _fmt, *_args):
            pass

    with socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    server = ThreadingHTTPServer(("127.0.0.1", port), WebhookHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        adapter = LocalSinkNotification(webhook_url=f"http://127.0.0.1:{port}/hook")
        notice = DomainNotice("ntc-w", "inc-w", "run-w", Severity.SEV_2, "Worker", "Stalled")
        r1 = adapter.deliver(notice, "wh-key-1")
        r2 = adapter.deliver(notice, "wh-key-1")
        assert r1.status is ReceiptStatus.APPLIED
        assert r2 == r1
        assert WebhookHandler.keys == ["wh-key-1"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bounded_retries_and_lookup_duplicate_prevention():
    class FlakyNotification:
        def __init__(self, fail_times: int) -> None:
            self.fail_times = fail_times
            self.calls: list[str] = []
            self.applied: dict[str, DeliveryReceipt] = {}

        def lookup(self, delivery_key: str) -> DeliveryReceipt | None:
            return self.applied.get(delivery_key)

        def deliver(self, notice: DomainNotice, delivery_key: str) -> DeliveryReceipt:
            self.calls.append(delivery_key)
            if len(self.calls) <= self.fail_times:
                return DeliveryReceipt(
                    delivery_key=delivery_key,
                    status=ReceiptStatus.FAILED,
                    detail="TRANSIENT_DOWNSTREAM_503",
                )
            rec = DeliveryReceipt(
                delivery_key=delivery_key,
                status=ReceiptStatus.APPLIED,
                delivered_at="2026-12-04T17:00:00+00:00",
                detail="ok",
            )
            self.applied[delivery_key] = rec
            return rec

    audit = MemoryAuditStore(project_incident)
    store = MemoryAlertNotificationStore(audit)
    policy = AlertPolicy(max_delivery_attempts=3, base_backoff_seconds=0.0, max_backoff_seconds=0.0)

    # Case A: Fails once, succeeds on attempt 2, never called again.
    flaky_ok = FlakyNotification(fail_times=1)
    svc_ok = PlatformAlertService(store, flaky_ok, policy=policy)
    svc_ok.evaluate_worker_and_queue_alert(
        {
            "worker_status": "stale",
            "workers_active": 0,
            "workers_stale": 1,
            "stale_worker_ids": ["w-1"],
            "outbox_pending": 2,
            "oldest_outbox_id": "out-1",
            "oldest_outbox_age_seconds": 95.0,
        }
    )
    d1 = store.list_deliveries()[0]
    assert d1["status"] == "retry_scheduled" and d1["attempts"] == 1
    svc_ok.dispatch_pending_notifications()
    d2 = store.list_deliveries()[0]
    assert d2["status"] == "applied" and d2["attempts"] == 2
    svc_ok.dispatch_pending_notifications()
    assert len(flaky_ok.calls) == 2

    # Case B: Fails permanently -> stops strictly at max_attempts=3 (status='failed').
    store_fail = MemoryAlertNotificationStore(audit)
    always_fail = FlakyNotification(fail_times=99)
    svc_fail = PlatformAlertService(store_fail, always_fail, policy=policy)
    svc_fail.evaluate_worker_and_queue_alert(
        {
            "worker_status": "stale",
            "workers_active": 0,
            "workers_stale": 1,
            "stale_worker_ids": ["w-dead"],
            "outbox_pending": 1,
            "oldest_outbox_id": "out-2",
            "oldest_outbox_age_seconds": 120.0,
        }
    )
    for _ in range(5):
        svc_fail.dispatch_pending_notifications()
    df = store_fail.list_deliveries()[0]
    assert df["status"] == "failed"
    assert df["attempts"] == 3
    assert len(always_fail.calls) == 3

    # Case C: Prior receipt already present via `lookup()` -> marks applied without calling `deliver()`.
    store_dedup = MemoryAlertNotificationStore(audit)
    res = store_dedup.fire_or_touch_alert(
        rule_code=ALERT_WORKER_STALLED,
        entity_key="platform:outbox-worker",
        severity=Severity.SEV_2,
        title="Worker stalled",
        condition_summary="stale",
        window_seconds=30,
        recovery_condition="fresh",
        body="stalled",
    )
    pre_applied = FlakyNotification(fail_times=0)
    assert res.delivery_key is not None
    pre_applied.applied[res.delivery_key] = DeliveryReceipt(
        delivery_key=res.delivery_key,
        status=ReceiptStatus.APPLIED,
        delivered_at="2026-12-04T17:00:00+00:00",
        detail="already-sent",
    )
    svc_dedup = PlatformAlertService(store_dedup, pre_applied, policy=policy)
    svc_dedup.dispatch_pending_notifications()
    assert pre_applied.calls == []
    assert store_dedup.list_deliveries()[0]["status"] == "applied"


def test_three_r13_alerts_fire_dedupe_clear_and_export_metrics(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    monkeypatch.delenv("CHA_BAGAN_OTLP_ENDPOINT", raising=False)
    configure_telemetry()

    client = TestClient(create_app())

    # Alert 1: Scenario A replay fires INDICATOR_PAGE_BURN via Tahmid's merged `evaluate_sli` (142x >= 14.4x).
    r_a = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"})
    assert r_a.status_code == 202
    inc_a = r_a.json()["incident_id"]

    alerts_active = client.get("/api/v1/alerts", params={"status": "active"}).json()
    assert len(alerts_active["items"]) == 1
    burn_alert = alerts_active["items"][0]
    assert burn_alert["code"] == ALERT_INDICATOR_PAGE_BURN
    assert burn_alert["incident_id"] == inc_a
    assert burn_alert["details"]["burn_rate"] == pytest.approx(142.0)

    # Duplicate evaluation on same incident does not emit a second firing alert or delivery.
    svc: PlatformAlertService = client.app.state.alert_service
    healthy_window = TimeWindow("2026-12-03T02:00:00+06:00", "2026-12-03T02:05:00+06:00")
    dup_sli = SliEvaluation(
        id="sli-dup",
        scope=Scope(environment="replay", service="payments-api"),
        objective=0.999,
        method=SliMethod.OCCURRENCES,
        window=healthy_window,
        good=25740,
        bad=4260,
        total=30000,
        unit="requests",
        coverage=1.0,
        quality=DataQuality.MEASURED,
        config_version="contract-v0.1",
    )
    svc.evaluate_sli_alert(dup_sli, incident_id=inc_a, run_id=r_a.json()["id"])
    assert client.get("/api/v1/alerts").json()["summary"]["active_count"] == 1
    assert len(client.get("/api/v1/alerts").json()["deliveries"]) == 1

    # Alert 3: Self-heal guard conflict fires SELF_HEAL_REVERT_CONFLICT, then clears on verified sync recovery.
    guard_trace = GuardTrace(
        guards=(
            GuardEntry(
                guard_id="self_heal",
                outcome=GuardOutcome.REFUSE,
                reason_code="CONTROLLER_CONFLICT",
                message="Controller 'argocd' has self-heal on ledger-service",
                evidence_refs=("fixture:corrected/scenario-G.compact.json#context/controllers",),
                required_role="mesh_owner",
            ),
        ),
        effective_decision=GuardOutcome.REFUSE,
    )
    svc.evaluate_self_heal_guard(inc_a, r_a.json()["id"], "ledger-service", guard_trace)
    assert client.get("/api/v1/alerts").json()["summary"]["active_count"] == 2

    # Passing synced verification clears both INDICATOR_PAGE_BURN and SELF_HEAL_REVERT_CONFLICT.
    ver = Verification(
        id="ver-unit-1",
        action_ref="eff-1",
        sync_ref="sync-1",
        cause_removed=True,
        symptom_resolved=True,
        hold_start="2026-12-03T02:06:00+06:00",
        hold_end="2026-12-03T02:11:00+06:00",
        coverage=1.0,
        sli_refs=("sli-rec-1",),
        disposition=VerificationDisposition.PASS,
    )
    sync_ok = SyncObservation(
        target="ledger-service",
        desired_sha="rev-good",
        applied_sha="rev-good",
        synced=True,
        observed_at="2026-12-03T02:06:30+06:00",
    )
    svc.evaluate_verification_alerts(inc_a, r_a.json()["id"], ver, sync_ok)

    all_alerts = client.get("/api/v1/alerts").json()
    assert all_alerts["summary"]["active_count"] == 0
    assert all_alerts["summary"]["cleared_count"] == 2
    assert all_alerts["summary"]["notifications_applied"] == 4  # 2 fired + 2 cleared

    # Audit events ALERT_FIRED and ALERT_CLEARED recorded in sys:platform-alerts.
    sys_events = client.app.state.audit_store.read(SYSTEM_ALERT_STREAM)
    assert [e.event_type for e in sys_events] == [
        EventType.ALERT_FIRED,
        EventType.ALERT_FIRED,
        EventType.ALERT_CLEARED,
        EventType.ALERT_CLEARED,
    ]

    # Platform health & Prometheus `/metrics` expose platform_slo and Step 14 alert/notification series.
    platform = client.get("/api/v1/platform").json()
    assert platform["platform_slo"]["service"] == "cha-bagan-platform"
    assert platform["platform_slo"]["total_requests"] >= 1
    assert platform["alert_summary"]["cleared_count"] == 2

    metrics_body = client.get("/metrics").text
    assert 'cha_bagan_alert_transitions_total{code="INDICATOR_PAGE_BURN",transition="firing"}' in metrics_body
    assert 'cha_bagan_alert_transitions_total{code="SELF_HEAL_REVERT_CONFLICT",transition="cleared"}' in metrics_body
    assert 'cha_bagan_notifications_total{outcome="applied"}' in metrics_body
    assert "cha_bagan_platform_slo_burn_rate" in metrics_body


def test_adapter_packages_have_zero_sibling_adapter_imports():
    repo_root = Path(__file__).resolve().parents[2]
    for pkg in ("notification", "persistence", "remediation"):
        pkg_dir = repo_root / "backend" / "adapters" / pkg
        for py_file in pkg_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods.extend(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods.append(node.module)
                for mod in mods:
                    if mod.startswith("backend.adapters."):
                        parts = mod.split(".")
                        assert parts[2] == pkg, f"{py_file} imports sibling adapter {mod}"
