"""Durable local JSONL and optional loopback webhook Notification adapter.

Implements `backend.contracts.ports.Notification` with strict adapter isolation:
imports only Python stdlib and `backend.contracts`. Persists `DeliveryReceipt`
records keyed by `delivery_key` so duplicate calls or process restarts never
emit duplicate side effects.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from backend.contracts import DeliveryReceipt, DomainNotice, ReceiptStatus

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_webhook_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        raise ValueError("Webhook URL must be HTTP(S) without embedded credentials")
    if parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("Only loopback webhook endpoints are allowed in local mode")
    return url


class LocalSinkNotification:
    """Idempotent `Notification` adapter backed by an append-only JSONL ledger."""

    def __init__(
        self,
        sink_path: Path | str | None = None,
        *,
        webhook_url: str | None = None,
        timeout_seconds: float = 2.0,
    ) -> None:
        env_sink = os.getenv("CHA_BAGAN_NOTIFICATION_SINK_PATH")
        resolved_sink = Path(sink_path or env_sink) if (sink_path or env_sink) else None
        env_webhook = webhook_url if webhook_url is not None else os.getenv("CHA_BAGAN_NOTIFICATION_WEBHOOK_URL")
        self.sink_path = resolved_sink
        self.webhook_url = _validate_webhook_url(env_webhook) if env_webhook else None
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self._lock = RLock()
        self._receipts: dict[str, DeliveryReceipt] = {}
        if self.sink_path is not None:
            self._load_existing(self.sink_path)

    def _load_existing(self, path: Path) -> None:
        if not path.exists():
            return
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                key = str(record["delivery_key"])
                status = ReceiptStatus(record["status"])
                if status is ReceiptStatus.APPLIED:
                    self._receipts[key] = DeliveryReceipt(
                        delivery_key=key,
                        status=ReceiptStatus.APPLIED,
                        delivered_at=record.get("delivered_at"),
                        detail=record.get("detail"),
                    )
            except (KeyError, ValueError, json.JSONDecodeError):
                continue

    def lookup(self, delivery_key: str) -> DeliveryReceipt | None:
        with self._lock:
            return self._receipts.get(delivery_key)

    def deliver(self, notice: DomainNotice, delivery_key: str) -> DeliveryReceipt:
        if not delivery_key or not delivery_key.strip():
            return DeliveryReceipt(
                delivery_key=delivery_key,
                status=ReceiptStatus.FAILED,
                detail="EMPTY_DELIVERY_KEY",
            )
        with self._lock:
            prior = self._receipts.get(delivery_key)
            if prior is not None and prior.status is ReceiptStatus.APPLIED:
                return prior

            now = datetime.now(UTC).isoformat()
            envelope = {
                "delivery_key": delivery_key,
                "status": ReceiptStatus.APPLIED.value,
                "delivered_at": now,
                "notice": {
                    "notice_id": notice.notice_id,
                    "incident_id": notice.incident_id,
                    "run_id": notice.run_id,
                    "severity": notice.severity.value,
                    "title": notice.title,
                    "body": notice.body,
                    "evidence_refs": list(notice.evidence_refs),
                },
            }

            if self.webhook_url is not None:
                req = Request(
                    self.webhook_url,
                    data=json.dumps(envelope, sort_keys=True).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Delivery-Key": delivery_key,
                    },
                    method="POST",
                )
                try:
                    with urlopen(req, timeout=self.timeout_seconds) as resp:
                        if resp.status >= 400:
                            return DeliveryReceipt(
                                delivery_key=delivery_key,
                                status=ReceiptStatus.FAILED,
                                detail=f"WEBHOOK_HTTP_{resp.status}",
                            )
                except (HTTPError, URLError, OSError, TimeoutError) as exc:
                    return DeliveryReceipt(
                        delivery_key=delivery_key,
                        status=ReceiptStatus.FAILED,
                        detail=f"WEBHOOK_ERROR:{type(exc).__name__}",
                    )

            detail = "local-memory-sink"
            if self.sink_path is not None:
                try:
                    self.sink_path.parent.mkdir(parents=True, exist_ok=True)
                    detail = f"jsonl:{self.sink_path.name}"
                    line = json.dumps({**envelope, "detail": detail}, sort_keys=True) + "\n"
                    with self.sink_path.open("a", encoding="utf-8") as handle:
                        handle.write(line)
                except OSError as exc:
                    return DeliveryReceipt(
                        delivery_key=delivery_key,
                        status=ReceiptStatus.FAILED,
                        detail=f"SINK_IO_ERROR:{type(exc).__name__}",
                    )

            receipt = DeliveryReceipt(
                delivery_key=delivery_key,
                status=ReceiptStatus.APPLIED,
                delivered_at=now,
                detail=detail,
            )
            self._receipts[delivery_key] = receipt
            return receipt
