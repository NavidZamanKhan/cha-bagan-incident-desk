"""Independently runnable Step 14 dead-man monitor (`python -m backend.application.deadman`).

Runs outside the FastAPI server and outbox worker processes so API hangs/crashes,
worker stalls, PostgreSQL outages, and Collector outages are detected and notified
independently. When PostgreSQL itself is unreachable, dispatches a direct emergency
`DomainNotice` through the `Notification` port so the failure is never silent.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from socket import create_connection
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen
from uuid import uuid4

import psycopg

from backend.adapters.notification.local import LocalSinkNotification
from backend.adapters.persistence.authorization import PostgresAuthorization, configure_trace_hooks
from backend.adapters.persistence.notifications import PostgresAlertNotificationStore
from backend.adapters.telemetry.runtime import (
    configure_telemetry,
    current_correlation_id,
    current_trace_id,
    current_traceparent,
)
from backend.application.alerts import AlertPolicy, PlatformAlertService
from backend.contracts import DomainNotice, Notification, ReceiptStatus, Severity

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class DeadManCheckResult:
    """Measured outcome of one independent `DeadManMonitor.run_once()` probe cycle."""

    monitor_id: str
    status: str
    api_ok: bool
    store_ok: bool
    workers_ok: bool
    collector_ok: bool | None
    emergency_delivery_status: str | None = None
    detail: dict[str, Any] | None = None


def _probe_http_json_ok(url: str, timeout_seconds: float) -> tuple[bool, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in _LOOPBACK_HOSTS:
        return False, "INVALID_PROBE_URL"
    try:
        with urlopen(url, timeout=timeout_seconds) as resp:
            return (200 <= resp.status < 300), f"HTTP_{resp.status}"
    except HTTPError as exc:
        return False, f"HTTP_{exc.code}"
    except (URLError, OSError, TimeoutError) as exc:
        return False, f"UNREACHABLE:{type(exc).__name__}"


def _probe_collector_tcp(endpoint: str | None, timeout_seconds: float) -> bool | None:
    if not endpoint:
        return None
    parsed = urlparse(endpoint)
    if not parsed.hostname:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with create_connection((parsed.hostname, port), timeout=timeout_seconds):
            return True
    except OSError:
        return False


class DeadManMonitor:
    """Independent out-of-process liveness, worker heartbeat, store, and collector watchdog."""

    def __init__(
        self,
        *,
        api_base_url: str | None = None,
        otlp_endpoint: str | None = None,
        notification_port: Notification | None = None,
        alert_store: PostgresAlertNotificationStore | None = None,
        auth_ledger: PostgresAuthorization | None = None,
        policy: AlertPolicy | None = None,
        monitor_id: str | None = None,
        probe_timeout_seconds: float = 1.5,
        require_active_worker: bool = False,
    ) -> None:
        configure_telemetry(otlp_endpoint)
        configure_trace_hooks(current_correlation_id, current_trace_id, current_traceparent)
        self.api_base_url = (
            api_base_url or os.getenv("CHA_BAGAN_DEADMAN_API_URL") or "http://127.0.0.1:8000"
        ).rstrip("/")
        self.otlp_endpoint = (
            otlp_endpoint if otlp_endpoint is not None else os.getenv("CHA_BAGAN_OTLP_ENDPOINT")
        )
        self.notification_port = notification_port or LocalSinkNotification()
        self.alert_store = alert_store or PostgresAlertNotificationStore()
        self.auth_ledger = auth_ledger or PostgresAuthorization()
        self.policy = policy or AlertPolicy()
        self.monitor_id = monitor_id or f"deadman-{os.getpid()}-{uuid4().hex[:8]}"
        self.probe_timeout_seconds = max(0.1, float(probe_timeout_seconds))
        self.require_active_worker = require_active_worker

    def run_once(self) -> DeadManCheckResult:
        live_ok, live_detail = _probe_http_json_ok(
            f"{self.api_base_url}/livez", self.probe_timeout_seconds
        )
        ready_ok, ready_detail = _probe_http_json_ok(
            f"{self.api_base_url}/readyz", self.probe_timeout_seconds
        )
        api_ok = live_ok and ready_ok
        collector_ok = _probe_collector_tcp(self.otlp_endpoint, self.probe_timeout_seconds)

        store_ok = False
        workers_ok = False
        worker_health: dict[str, Any] = {}
        store_error: str | None = None

        try:
            self.alert_store.ensure_schema()
            worker_health = self.auth_ledger.get_worker_health(self.policy.worker_stale_seconds)
            store_ok = True
            stale = int(worker_health.get("workers_stale") or 0)
            active = int(worker_health.get("workers_active") or 0)
            pending = int(worker_health.get("outbox_pending") or 0)
            oldest_age = worker_health.get("oldest_outbox_age_seconds")
            queue_aged = (
                oldest_age is not None
                and float(oldest_age) > float(self.policy.max_queue_age_seconds)
            )
            workers_ok = (
                stale == 0
                and not queue_aged
                and (active > 0 or (pending == 0 and not self.require_active_worker))
            )
        except (psycopg.Error, OSError, KeyError, ValueError) as exc:
            store_error = f"{type(exc).__name__}:{exc}"

        if not store_ok or not api_ok:
            status = "critical"
        elif not workers_ok or collector_ok is False:
            status = "degraded"
        else:
            status = "healthy"

        detail = {
            "api_live": live_detail,
            "api_ready": ready_detail,
            "collector_ok": collector_ok,
            "worker_health": worker_health,
            "store_error": store_error,
            "checked_at": datetime.now(UTC).isoformat(),
        }

        if not store_ok:
            # Store is down: emit direct idempotent emergency notification via Port 7.
            minute_bucket = datetime.now(UTC).strftime("%Y%m%d%H%M")
            d_key = f"deadman:{self.monitor_id}:store-down:{minute_bucket}"
            notice = DomainNotice(
                notice_id=f"ntc-dm-{uuid4()}",
                incident_id=None,
                run_id=None,
                severity=Severity.SEV_1,
                title="CRITICAL: Platform PostgreSQL store unreachable (dead-man switch)",
                body=(
                    f"Independent dead-man monitor {self.monitor_id} could not reach "
                    f"PostgreSQL ({store_error}); api_ok={api_ok}."
                ),
                evidence_refs=(f"deadman:{self.monitor_id}",),
            )
            prior = self.notification_port.lookup(d_key)
            receipt = (
                prior
                if (prior is not None and prior.status is ReceiptStatus.APPLIED)
                else self.notification_port.deliver(notice, d_key)
            )
            return DeadManCheckResult(
                monitor_id=self.monitor_id,
                status=status,
                api_ok=api_ok,
                store_ok=False,
                workers_ok=False,
                collector_ok=collector_ok,
                emergency_delivery_status=receipt.status.value,
                detail=detail,
            )

        alert_svc = PlatformAlertService(
            self.alert_store,
            self.notification_port,
            policy=self.policy,
        )
        hb = self.alert_store.record_deadman_heartbeat(
            self.monitor_id,
            api_ok=api_ok,
            store_ok=store_ok,
            workers_ok=workers_ok,
            collector_ok=collector_ok,
            status=status,
            detail=detail,
        )
        alert_svc.evaluate_worker_and_queue_alert(worker_health)
        alert_svc.evaluate_deadman_alert({**hb, "stale": False, "age_seconds": 0.0})
        alert_svc.dispatch_pending_notifications()

        return DeadManCheckResult(
            monitor_id=self.monitor_id,
            status=status,
            api_ok=api_ok,
            store_ok=True,
            workers_ok=workers_ok,
            collector_ok=collector_ok,
            detail=detail,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cha-Bagan independent R13 dead-man monitor")
    parser.add_argument("--once", action="store_true", help="Run one check cycle and exit")
    parser.add_argument("--interval", type=float, default=10.0, help="Seconds between checks")
    parser.add_argument("--api-url", type=str, default=None, help="Loopback API base URL")
    parser.add_argument("--monitor-id", type=str, default=None, help="Explicit monitor ID")
    args = parser.parse_args(argv)

    monitor = DeadManMonitor(api_base_url=args.api_url, monitor_id=args.monitor_id)
    running = True

    def _stop(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    if args.once:
        res = monitor.run_once()
        sys.stdout.write(
            f"DEADMAN monitor_id={res.monitor_id} status={res.status} "
            f"api_ok={res.api_ok} store_ok={res.store_ok} workers_ok={res.workers_ok}\n"
        )
        return 0 if res.status == "healthy" else 2

    while running:
        monitor.run_once()
        time.sleep(max(0.5, args.interval))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
