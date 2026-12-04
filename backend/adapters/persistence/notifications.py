"""Durable PostgreSQL and in-memory alert, notification delivery, and dead-man stores.

Maintains strict adapter isolation: imports only Python stdlib, psycopg,
`backend.adapters.persistence`, and `backend.contracts`. Never holds open
transactions across external `Notification.deliver()` calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import _event
from backend.contracts import Actor, ActorRole, AuditStore, EventType, Severity

SYSTEM_ALERT_STREAM = "sys:platform-alerts"
SYSTEM_ACTOR = Actor(subject="platform-monitor", role=ActorRole.SYSTEM)


@dataclass(frozen=True)
class AlertTransitionResult:
    """Result of evaluating an alert fire or clear transition."""

    alert: dict[str, Any]
    newly_changed: bool
    delivery_key: str | None = None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def _merge_refs(existing: list[str] | tuple[str, ...], extra: tuple[str, ...]) -> list[str]:
    return list(dict.fromkeys([*(str(x) for x in existing), *(str(x) for x in extra)]))


def _row_to_alert(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "alert_id": str(row[0]),
        "code": str(row[1]),
        "entity_key": str(row[2]),
        "incident_id": row[3],
        "run_id": row[4],
        "severity": str(row[5]),
        "status": str(row[6]),
        "title": str(row[7]),
        "condition": str(row[8]),
        "window_seconds": int(row[9]),
        "recovery_condition": str(row[10]),
        "fired_at": _iso(row[11]),
        "last_observed_at": _iso(row[12]),
        "cleared_at": _iso(row[13]),
        "clear_reason": row[14],
        "evidence_refs": list(row[15] or []),
        "details": dict(row[16] or {}),
    }


def _row_to_delivery(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "delivery_key": str(row[0]),
        "notice_id": str(row[1]),
        "alert_id": row[2],
        "transition": str(row[3]),
        "incident_id": row[4],
        "run_id": row[5],
        "severity": str(row[6]),
        "title": str(row[7]),
        "body": str(row[8]),
        "evidence_refs": list(row[9] or []),
        "status": str(row[10]),
        "attempts": int(row[11]),
        "max_attempts": int(row[12]),
        "next_attempt_at": _iso(row[13]),
        "delivered_at": _iso(row[14]),
        "last_error": row[15],
        "receipt_detail": row[16],
        "created_at": _iso(row[17]),
        "updated_at": _iso(row[18]),
    }


class PostgresAlertNotificationStore:
    """PostgreSQL store for R13 platform alerts, notification deliveries, and dead-man checks."""

    _ALERT_COLS = (
        "alert_id, rule_code, entity_key, incident_id, run_id, severity, status, title, "
        "condition_summary, window_seconds, recovery_condition, fired_at, last_observed_at, "
        "cleared_at, clear_reason, evidence_refs, details"
    )
    _DELIVERY_COLS = (
        "delivery_key, notice_id, alert_id, transition, incident_id, run_id, severity, title, "
        "body, evidence_refs, status, attempts, max_attempts, next_attempt_at, delivered_at, "
        "last_error, receipt_detail, created_at, updated_at"
    )

    def ensure_schema(self) -> None:
        _install_schema()

    def _append_alert_event(
        self,
        cur: Any,
        *,
        alert_id: str,
        incident_id: str | None,
        run_id: str | None,
        event_type: EventType,
        payload: dict[str, Any],
        evidence_refs: tuple[str, ...],
    ) -> None:
        effective_run = run_id or "platform-meta"
        if incident_id and not run_id:
            cur.execute(
                "SELECT body->>'run_id' FROM platform_audit.events "
                "WHERE stream_id = %s AND stream_version = 1",
                (incident_id,),
            )
            r0 = cur.fetchone()
            if r0 and r0[0]:
                effective_run = str(r0[0])

        cur.execute(
            "INSERT INTO platform_audit.streams (stream_id, version) VALUES (%s, 0) "
            "ON CONFLICT (stream_id) DO NOTHING",
            (SYSTEM_ALERT_STREAM,),
        )
        cur.execute(
            "SELECT version FROM platform_audit.streams WHERE stream_id = %s FOR UPDATE",
            (SYSTEM_ALERT_STREAM,),
        )
        cur.execute(
            "UPDATE platform_audit.streams SET version = version + 1 "
            "WHERE stream_id = %s RETURNING version",
            (SYSTEM_ALERT_STREAM,),
        )
        version = int(cur.fetchone()[0])
        ev = _event(
            SYSTEM_ALERT_STREAM,
            version,
            effective_run,
            SYSTEM_ACTOR,
            event_type,
            payload,
        )
        ev_dict = {
            "event_id": ev.event_id,
            "stream_id": SYSTEM_ALERT_STREAM,
            "stream_version": version,
            "event_type": ev.event_type.value,
            "schema_version": ev.schema_version,
            "occurred_at": ev.occurred_at,
            "recorded_at": ev.recorded_at,
            "actor": {"subject": ev.actor.subject, "role": ev.actor.role.value},
            "entity_id": incident_id or alert_id,
            "correlation_id": ev.correlation_id,
            "causation_id": ev.causation_id,
            "run_id": ev.run_id,
            "payload": ev.payload,
            "evidence_refs": list(evidence_refs),
        }
        cur.execute(
            "INSERT INTO platform_audit.events (event_id, stream_id, stream_version, body) "
            "VALUES (%s, %s, %s, %s)",
            (ev.event_id, SYSTEM_ALERT_STREAM, version, Jsonb(ev_dict)),
        )

    def fire_or_touch_alert(
        self,
        *,
        rule_code: str,
        entity_key: str,
        severity: Severity,
        title: str,
        condition_summary: str,
        window_seconds: int,
        recovery_condition: str,
        body: str,
        incident_id: str | None = None,
        run_id: str | None = None,
        evidence_refs: tuple[str, ...] = (),
        details: dict[str, Any] | None = None,
        max_attempts: int = 3,
    ) -> AlertTransitionResult:
        with _connect() as conn, conn.cursor() as cur:
            # A missing row cannot be locked by SELECT FOR UPDATE. Serialize
            # contenders for the same active alert before the read/insert pair.
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"platform-alert:{len(rule_code)}:{rule_code}:{entity_key}",),
            )
            cur.execute(
                f"SELECT {self._ALERT_COLS} FROM platform_audit.platform_alerts "
                "WHERE rule_code = %s AND entity_key = %s AND status = 'firing' FOR UPDATE",
                (rule_code, entity_key),
            )
            existing = cur.fetchone()
            if existing is not None:
                merged_refs = _merge_refs(existing[15] or [], evidence_refs)
                merged_details = {**(existing[16] or {}), **(details or {})}
                cur.execute(
                    f"UPDATE platform_audit.platform_alerts "
                    "SET last_observed_at = now(), evidence_refs = %s, details = %s "
                    f"WHERE alert_id = %s RETURNING {self._ALERT_COLS}",
                    (Jsonb(merged_refs), Jsonb(merged_details), existing[0]),
                )
                return AlertTransitionResult(
                    alert=_row_to_alert(cur.fetchone()),
                    newly_changed=False,
                    delivery_key=None,
                )

            alert_id = f"alt-{uuid4()}"
            refs_list = list(dict.fromkeys(str(r) for r in evidence_refs))
            det = dict(details or {})
            cur.execute(
                f"INSERT INTO platform_audit.platform_alerts "
                "(alert_id, rule_code, entity_key, incident_id, run_id, severity, status, "
                "title, condition_summary, window_seconds, recovery_condition, evidence_refs, details) "
                f"VALUES (%s,%s,%s,%s,%s,%s,'firing',%s,%s,%s,%s,%s,%s) RETURNING {self._ALERT_COLS}",
                (
                    alert_id,
                    rule_code,
                    entity_key,
                    incident_id,
                    run_id,
                    severity.value,
                    title,
                    condition_summary,
                    int(window_seconds),
                    recovery_condition,
                    Jsonb(refs_list),
                    Jsonb(det),
                ),
            )
            alert_dict = _row_to_alert(cur.fetchone())
            delivery_key = f"alert:{alert_id}:firing"
            notice_id = f"ntc-{uuid4()}"
            cur.execute(
                "INSERT INTO platform_audit.notification_deliveries "
                "(delivery_key, notice_id, alert_id, transition, incident_id, run_id, severity, "
                "title, body, evidence_refs, status, attempts, max_attempts) "
                "VALUES (%s,%s,%s,'firing',%s,%s,%s,%s,%s,%s,'pending',0,%s) "
                "ON CONFLICT (delivery_key) DO NOTHING",
                (
                    delivery_key,
                    notice_id,
                    alert_id,
                    incident_id,
                    run_id,
                    severity.value,
                    title,
                    body,
                    Jsonb(refs_list),
                    int(max_attempts),
                ),
            )
            self._append_alert_event(
                cur,
                alert_id=alert_id,
                incident_id=incident_id,
                run_id=run_id,
                event_type=EventType.ALERT_FIRED,
                payload={
                    "alert_id": alert_id,
                    "code": rule_code,
                    "entity_key": entity_key,
                    "severity": severity.value,
                    "title": title,
                    "condition": condition_summary,
                    "window_seconds": int(window_seconds),
                    "recovery_condition": recovery_condition,
                    "delivery_key": delivery_key,
                    "details": det,
                },
                evidence_refs=tuple(refs_list),
            )
            return AlertTransitionResult(
                alert=alert_dict,
                newly_changed=True,
                delivery_key=delivery_key,
            )

    def clear_alert(
        self,
        rule_code: str,
        entity_key: str,
        *,
        clear_reason: str,
        evidence_refs: tuple[str, ...] = (),
        max_attempts: int = 3,
    ) -> AlertTransitionResult | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._ALERT_COLS} FROM platform_audit.platform_alerts "
                "WHERE rule_code = %s AND entity_key = %s AND status = 'firing' FOR UPDATE",
                (rule_code, entity_key),
            )
            existing = cur.fetchone()
            if existing is None:
                return None

            alert_id = str(existing[0])
            incident_id = existing[3]
            run_id = existing[4]
            severity_val = str(existing[5])
            title = f"[CLEARED] {existing[7]}"
            merged_refs = _merge_refs(existing[15] or [], evidence_refs)
            cur.execute(
                f"UPDATE platform_audit.platform_alerts "
                "SET status = 'cleared', cleared_at = now(), last_observed_at = now(), "
                "clear_reason = %s, evidence_refs = %s "
                f"WHERE alert_id = %s RETURNING {self._ALERT_COLS}",
                (clear_reason, Jsonb(merged_refs), alert_id),
            )
            alert_dict = _row_to_alert(cur.fetchone())
            delivery_key = f"alert:{alert_id}:cleared"
            notice_id = f"ntc-{uuid4()}"
            cur.execute(
                "INSERT INTO platform_audit.notification_deliveries "
                "(delivery_key, notice_id, alert_id, transition, incident_id, run_id, severity, "
                "title, body, evidence_refs, status, attempts, max_attempts) "
                "VALUES (%s,%s,%s,'cleared',%s,%s,%s,%s,%s,%s,'pending',0,%s) "
                "ON CONFLICT (delivery_key) DO NOTHING",
                (
                    delivery_key,
                    notice_id,
                    alert_id,
                    incident_id,
                    run_id,
                    severity_val,
                    title,
                    clear_reason,
                    Jsonb(merged_refs),
                    int(max_attempts),
                ),
            )
            self._append_alert_event(
                cur,
                alert_id=alert_id,
                incident_id=incident_id,
                run_id=run_id,
                event_type=EventType.ALERT_CLEARED,
                payload={
                    "alert_id": alert_id,
                    "code": rule_code,
                    "entity_key": entity_key,
                    "clear_reason": clear_reason,
                    "delivery_key": delivery_key,
                },
                evidence_refs=tuple(merged_refs),
            )
            return AlertTransitionResult(
                alert=alert_dict,
                newly_changed=True,
                delivery_key=delivery_key,
            )

    def list_due_deliveries(self, limit: int = 25) -> list[dict[str, Any]]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._DELIVERY_COLS} FROM platform_audit.notification_deliveries "
                "WHERE status IN ('pending', 'retry_scheduled') "
                "AND next_attempt_at <= now() AND attempts < max_attempts "
                "ORDER BY created_at ASC LIMIT %s",
                (int(limit),),
            )
            return [_row_to_delivery(row) for row in cur.fetchall()]

    def mark_already_delivered(
        self,
        delivery_key: str,
        *,
        delivered_at: str | None,
        detail: str | None,
    ) -> dict[str, Any] | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE platform_audit.notification_deliveries "
                "SET status = 'applied', "
                "delivered_at = COALESCE(%s::timestamptz, delivered_at, now()), "
                "receipt_detail = COALESCE(%s, receipt_detail), "
                "last_error = NULL, updated_at = now() "
                f"WHERE delivery_key = %s RETURNING {self._DELIVERY_COLS}",
                (delivered_at, detail, delivery_key),
            )
            row = cur.fetchone()
            return _row_to_delivery(row) if row else None

    def record_delivery_attempt(
        self,
        delivery_key: str,
        *,
        succeeded: bool,
        delivered_at: str | None = None,
        detail: str | None = None,
        error: str | None = None,
        backoff_seconds: float = 1.0,
    ) -> dict[str, Any] | None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._DELIVERY_COLS} FROM platform_audit.notification_deliveries "
                "WHERE delivery_key = %s FOR UPDATE",
                (delivery_key,),
            )
            existing = cur.fetchone()
            if existing is None:
                return None
            if existing[10] == "applied":
                return _row_to_delivery(existing)

            attempts = int(existing[11]) + 1
            max_attempts = int(existing[12])
            if succeeded:
                cur.execute(
                    f"UPDATE platform_audit.notification_deliveries "
                    "SET status = 'applied', attempts = %s, "
                    "delivered_at = COALESCE(%s::timestamptz, now()), "
                    "receipt_detail = %s, last_error = NULL, updated_at = now() "
                    f"WHERE delivery_key = %s RETURNING {self._DELIVERY_COLS}",
                    (attempts, delivered_at, detail, delivery_key),
                )
            elif attempts >= max_attempts:
                cur.execute(
                    f"UPDATE platform_audit.notification_deliveries "
                    "SET status = 'failed', attempts = %s, last_error = %s, updated_at = now() "
                    f"WHERE delivery_key = %s RETURNING {self._DELIVERY_COLS}",
                    (attempts, error or "MAX_ATTEMPTS_EXCEEDED", delivery_key),
                )
            else:
                next_at = (datetime.now(UTC) + timedelta(seconds=max(0.0, backoff_seconds))).isoformat()
                cur.execute(
                    f"UPDATE platform_audit.notification_deliveries "
                    "SET status = 'retry_scheduled', attempts = %s, "
                    "next_attempt_at = %s::timestamptz, last_error = %s, updated_at = now() "
                    f"WHERE delivery_key = %s RETURNING {self._DELIVERY_COLS}",
                    (attempts, next_at, error or "DELIVERY_FAILED", delivery_key),
                )
            return _row_to_delivery(cur.fetchone())

    def list_alerts(
        self,
        *,
        status: str = "all",
        incident_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status == "active":
            clauses.append("status = 'firing'")
        elif status == "cleared":
            clauses.append("status = 'cleared'")
        if incident_id is not None:
            clauses.append("incident_id = %s")
            params.append(incident_id)
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(int(limit))
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._ALERT_COLS} FROM platform_audit.platform_alerts "
                f"{where_sql}ORDER BY fired_at DESC LIMIT %s",
                tuple(params),
            )
            return [_row_to_alert(r) for r in cur.fetchall()]

    def list_deliveries(
        self,
        *,
        alert_id: str | None = None,
        incident_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if alert_id is not None:
            clauses.append("alert_id = %s")
            params.append(alert_id)
        if incident_id is not None:
            clauses.append("incident_id = %s")
            params.append(incident_id)
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(int(limit))
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {self._DELIVERY_COLS} FROM platform_audit.notification_deliveries "
                f"{where_sql}ORDER BY created_at DESC LIMIT %s",
                tuple(params),
            )
            return [_row_to_delivery(r) for r in cur.fetchall()]

    def get_alert_summary(self) -> dict[str, int]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT "
                "count(*) FILTER (WHERE status = 'firing'), "
                "count(*) FILTER (WHERE status = 'cleared') "
                "FROM platform_audit.platform_alerts",
            )
            firing, cleared = (int(v) for v in cur.fetchone())
            cur.execute(
                "SELECT "
                "count(*) FILTER (WHERE status = 'applied'), "
                "count(*) FILTER (WHERE status = 'failed'), "
                "count(*) FILTER (WHERE status IN ('pending', 'retry_scheduled')) "
                "FROM platform_audit.notification_deliveries",
            )
            applied, failed, pending = (int(v) for v in cur.fetchone())
        return {
            "active_count": firing,
            "cleared_count": cleared,
            "notifications_applied": applied,
            "notifications_failed": failed,
            "notifications_pending": pending,
        }

    def record_deadman_heartbeat(
        self,
        monitor_id: str,
        *,
        api_ok: bool,
        store_ok: bool,
        workers_ok: bool,
        collector_ok: bool | None,
        status: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO platform_audit.deadman_heartbeats "
                "(monitor_id, last_checked_at, api_ok, store_ok, workers_ok, collector_ok, status, detail) "
                "VALUES (%s, now(), %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (monitor_id) DO UPDATE SET "
                "last_checked_at = now(), api_ok = EXCLUDED.api_ok, store_ok = EXCLUDED.store_ok, "
                "workers_ok = EXCLUDED.workers_ok, collector_ok = EXCLUDED.collector_ok, "
                "status = EXCLUDED.status, detail = EXCLUDED.detail "
                "RETURNING monitor_id, last_checked_at, api_ok, store_ok, workers_ok, "
                "collector_ok, status, detail",
                (monitor_id, api_ok, store_ok, workers_ok, collector_ok, status, Jsonb(detail or {})),
            )
            row = cur.fetchone()
            return {
                "monitor_id": str(row[0]),
                "last_checked_at": _iso(row[1]),
                "api_ok": bool(row[2]),
                "store_ok": bool(row[3]),
                "workers_ok": bool(row[4]),
                "collector_ok": row[5],
                "status": str(row[6]),
                "detail": dict(row[7] or {}),
            }

    def get_deadman_status(self, stale_after_seconds: int = 45) -> dict[str, Any]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT monitor_id, last_checked_at, api_ok, store_ok, workers_ok, collector_ok, "
                "status, detail, "
                "(last_checked_at <= now() - make_interval(secs => %s)) AS is_stale, "
                "EXTRACT(EPOCH FROM (now() - last_checked_at)) AS age_s "
                "FROM platform_audit.deadman_heartbeats "
                "ORDER BY last_checked_at DESC",
                (stale_after_seconds,),
            )
            rows = cur.fetchall()
        if not rows:
            return {
                "status": "unmonitored",
                "monitors_active": 0,
                "monitors_stale": 0,
                "last_checked_at": None,
                "age_seconds": None,
                "stale": False,
            }
        latest = rows[0]
        active = sum(1 for r in rows if not bool(r[8]))
        stale = sum(1 for r in rows if bool(r[8]))
        is_stale = active == 0
        return {
            "status": "stale" if is_stale else str(latest[6]),
            "monitor_id": str(latest[0]),
            "monitors_active": active,
            "monitors_stale": stale,
            "last_checked_at": _iso(latest[1]),
            "age_seconds": max(0.0, float(latest[9])),
            "stale": is_stale,
            "api_ok": bool(latest[2]),
            "store_ok": bool(latest[3]),
            "workers_ok": bool(latest[4]),
            "collector_ok": latest[5],
            "detail": dict(latest[7] or {}),
        }


class MemoryAlertNotificationStore:
    """Docker-free non-durable alert and notification store with identical semantics."""

    def __init__(self, audit_store: AuditStore | None = None) -> None:
        self._audit_store = audit_store
        self._lock = RLock()
        self._alerts: dict[str, dict[str, Any]] = {}
        self._active_by_key: dict[tuple[str, str], str] = {}
        self._deliveries: dict[str, dict[str, Any]] = {}
        self._deadman: dict[str, dict[str, Any]] = {}

    def _append_event(
        self,
        alert_id: str,
        incident_id: str | None,
        run_id: str | None,
        event_type: EventType,
        payload: dict[str, Any],
        evidence_refs: tuple[str, ...],
    ) -> None:
        if self._audit_store is None:
            return
        events = self._audit_store.read(SYSTEM_ALERT_STREAM)
        cur_ver = events[-1].stream_version if events else 0
        effective_run = run_id or "platform-meta"
        ev = _event(SYSTEM_ALERT_STREAM, cur_ver + 1, effective_run, SYSTEM_ACTOR, event_type, payload)
        ev_with_refs = type(ev)(
            event_id=ev.event_id,
            stream_id=SYSTEM_ALERT_STREAM,
            stream_version=ev.stream_version,
            event_type=ev.event_type,
            schema_version=ev.schema_version,
            occurred_at=ev.occurred_at,
            recorded_at=ev.recorded_at,
            actor=ev.actor,
            entity_id=incident_id or alert_id,
            correlation_id=ev.correlation_id,
            causation_id=ev.causation_id,
            run_id=ev.run_id,
            payload=ev.payload,
            evidence_refs=evidence_refs,
        )
        self._audit_store.commit(SYSTEM_ALERT_STREAM, cur_ver, (ev_with_refs,))

    def fire_or_touch_alert(
        self,
        *,
        rule_code: str,
        entity_key: str,
        severity: Severity,
        title: str,
        condition_summary: str,
        window_seconds: int,
        recovery_condition: str,
        body: str,
        incident_id: str | None = None,
        run_id: str | None = None,
        evidence_refs: tuple[str, ...] = (),
        details: dict[str, Any] | None = None,
        max_attempts: int = 3,
    ) -> AlertTransitionResult:
        with self._lock:
            now = datetime.now(UTC).isoformat()
            active_id = self._active_by_key.get((rule_code, entity_key))
            if active_id is not None:
                alert = self._alerts[active_id]
                alert["last_observed_at"] = now
                alert["evidence_refs"] = _merge_refs(alert["evidence_refs"], evidence_refs)
                alert["details"] = {**alert["details"], **(details or {})}
                return AlertTransitionResult(alert=dict(alert), newly_changed=False, delivery_key=None)

            alert_id = f"alt-{uuid4()}"
            refs_list = list(dict.fromkeys(str(r) for r in evidence_refs))
            det = dict(details or {})
            alert = {
                "alert_id": alert_id,
                "code": rule_code,
                "entity_key": entity_key,
                "incident_id": incident_id,
                "run_id": run_id,
                "severity": severity.value,
                "status": "firing",
                "title": title,
                "condition": condition_summary,
                "window_seconds": int(window_seconds),
                "recovery_condition": recovery_condition,
                "fired_at": now,
                "last_observed_at": now,
                "cleared_at": None,
                "clear_reason": None,
                "evidence_refs": refs_list,
                "details": det,
            }
            self._alerts[alert_id] = alert
            self._active_by_key[(rule_code, entity_key)] = alert_id
            delivery_key = f"alert:{alert_id}:firing"
            self._deliveries[delivery_key] = {
                "delivery_key": delivery_key,
                "notice_id": f"ntc-{uuid4()}",
                "alert_id": alert_id,
                "transition": "firing",
                "incident_id": incident_id,
                "run_id": run_id,
                "severity": severity.value,
                "title": title,
                "body": body,
                "evidence_refs": list(refs_list),
                "status": "pending",
                "attempts": 0,
                "max_attempts": int(max_attempts),
                "next_attempt_at": now,
                "delivered_at": None,
                "last_error": None,
                "receipt_detail": None,
                "created_at": now,
                "updated_at": now,
            }
            self._append_event(
                alert_id,
                incident_id,
                run_id,
                EventType.ALERT_FIRED,
                {
                    "alert_id": alert_id,
                    "code": rule_code,
                    "entity_key": entity_key,
                    "severity": severity.value,
                    "title": title,
                    "condition": condition_summary,
                    "window_seconds": int(window_seconds),
                    "recovery_condition": recovery_condition,
                    "delivery_key": delivery_key,
                    "details": det,
                },
                tuple(refs_list),
            )
            return AlertTransitionResult(alert=dict(alert), newly_changed=True, delivery_key=delivery_key)

    def clear_alert(
        self,
        rule_code: str,
        entity_key: str,
        *,
        clear_reason: str,
        evidence_refs: tuple[str, ...] = (),
        max_attempts: int = 3,
    ) -> AlertTransitionResult | None:
        with self._lock:
            active_id = self._active_by_key.pop((rule_code, entity_key), None)
            if active_id is None:
                return None
            now = datetime.now(UTC).isoformat()
            alert = self._alerts[active_id]
            alert["status"] = "cleared"
            alert["cleared_at"] = now
            alert["last_observed_at"] = now
            alert["clear_reason"] = clear_reason
            alert["evidence_refs"] = _merge_refs(alert["evidence_refs"], evidence_refs)
            delivery_key = f"alert:{active_id}:cleared"
            self._deliveries[delivery_key] = {
                "delivery_key": delivery_key,
                "notice_id": f"ntc-{uuid4()}",
                "alert_id": active_id,
                "transition": "cleared",
                "incident_id": alert["incident_id"],
                "run_id": alert["run_id"],
                "severity": alert["severity"],
                "title": f"[CLEARED] {alert['title']}",
                "body": clear_reason,
                "evidence_refs": list(alert["evidence_refs"]),
                "status": "pending",
                "attempts": 0,
                "max_attempts": int(max_attempts),
                "next_attempt_at": now,
                "delivered_at": None,
                "last_error": None,
                "receipt_detail": None,
                "created_at": now,
                "updated_at": now,
            }
            self._append_event(
                active_id,
                alert["incident_id"],
                alert["run_id"],
                EventType.ALERT_CLEARED,
                {
                    "alert_id": active_id,
                    "code": rule_code,
                    "entity_key": entity_key,
                    "clear_reason": clear_reason,
                    "delivery_key": delivery_key,
                },
                tuple(alert["evidence_refs"]),
            )
            return AlertTransitionResult(alert=dict(alert), newly_changed=True, delivery_key=delivery_key)

    def list_due_deliveries(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            now = datetime.now(UTC)
            due = [
                dict(d)
                for d in self._deliveries.values()
                if d["status"] in ("pending", "retry_scheduled")
                and d["attempts"] < d["max_attempts"]
                and datetime.fromisoformat(d["next_attempt_at"]) <= now
            ]
            due.sort(key=lambda item: item["created_at"])
            return due[:limit]

    def mark_already_delivered(
        self,
        delivery_key: str,
        *,
        delivered_at: str | None,
        detail: str | None,
    ) -> dict[str, Any] | None:
        with self._lock:
            item = self._deliveries.get(delivery_key)
            if item is None:
                return None
            now = datetime.now(UTC).isoformat()
            item["status"] = "applied"
            item["delivered_at"] = delivered_at or item["delivered_at"] or now
            item["receipt_detail"] = detail or item["receipt_detail"]
            item["last_error"] = None
            item["updated_at"] = now
            return dict(item)

    def record_delivery_attempt(
        self,
        delivery_key: str,
        *,
        succeeded: bool,
        delivered_at: str | None = None,
        detail: str | None = None,
        error: str | None = None,
        backoff_seconds: float = 1.0,
    ) -> dict[str, Any] | None:
        with self._lock:
            item = self._deliveries.get(delivery_key)
            if item is None:
                return None
            if item["status"] == "applied":
                return dict(item)
            now = datetime.now(UTC)
            item["attempts"] += 1
            item["updated_at"] = now.isoformat()
            if succeeded:
                item["status"] = "applied"
                item["delivered_at"] = delivered_at or now.isoformat()
                item["receipt_detail"] = detail
                item["last_error"] = None
            elif item["attempts"] >= item["max_attempts"]:
                item["status"] = "failed"
                item["last_error"] = error or "MAX_ATTEMPTS_EXCEEDED"
            else:
                item["status"] = "retry_scheduled"
                item["next_attempt_at"] = (now + timedelta(seconds=max(0.0, backoff_seconds))).isoformat()
                item["last_error"] = error or "DELIVERY_FAILED"
            return dict(item)

    def list_alerts(
        self,
        *,
        status: str = "all",
        incident_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._alerts.values())
            if status == "active":
                items = [a for a in items if a["status"] == "firing"]
            elif status == "cleared":
                items = [a for a in items if a["status"] == "cleared"]
            if incident_id is not None:
                items = [a for a in items if a["incident_id"] == incident_id]
            items.sort(key=lambda a: a["fired_at"], reverse=True)
            return [dict(a) for a in items[:limit]]

    def list_deliveries(
        self,
        *,
        alert_id: str | None = None,
        incident_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._deliveries.values())
            if alert_id is not None:
                items = [d for d in items if d["alert_id"] == alert_id]
            if incident_id is not None:
                items = [d for d in items if d["incident_id"] == incident_id]
            if status is not None:
                items = [d for d in items if d["status"] == status]
            items.sort(key=lambda d: d["created_at"], reverse=True)
            return [dict(d) for d in items[:limit]]

    def get_alert_summary(self) -> dict[str, int]:
        with self._lock:
            firing = sum(1 for a in self._alerts.values() if a["status"] == "firing")
            cleared = sum(1 for a in self._alerts.values() if a["status"] == "cleared")
            applied = sum(1 for d in self._deliveries.values() if d["status"] == "applied")
            failed = sum(1 for d in self._deliveries.values() if d["status"] == "failed")
            pending = sum(
                1 for d in self._deliveries.values() if d["status"] in ("pending", "retry_scheduled")
            )
            return {
                "active_count": firing,
                "cleared_count": cleared,
                "notifications_applied": applied,
                "notifications_failed": failed,
                "notifications_pending": pending,
            }

    def record_deadman_heartbeat(
        self,
        monitor_id: str,
        *,
        api_ok: bool,
        store_ok: bool,
        workers_ok: bool,
        collector_ok: bool | None,
        status: str,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            now = datetime.now(UTC).isoformat()
            entry = {
                "monitor_id": monitor_id,
                "last_checked_at": now,
                "api_ok": api_ok,
                "store_ok": store_ok,
                "workers_ok": workers_ok,
                "collector_ok": collector_ok,
                "status": status,
                "detail": dict(detail or {}),
            }
            self._deadman[monitor_id] = entry
            return dict(entry)

    def get_deadman_status(self, stale_after_seconds: int = 45) -> dict[str, Any]:
        with self._lock:
            if not self._deadman:
                return {
                    "status": "disabled-in-memory",
                    "monitors_active": 0,
                    "monitors_stale": 0,
                    "last_checked_at": None,
                    "age_seconds": None,
                    "stale": False,
                }
            now = datetime.now(UTC)
            items = sorted(
                self._deadman.values(),
                key=lambda x: x["last_checked_at"],
                reverse=True,
            )
            active = 0
            stale = 0
            for item in items:
                age = (now - datetime.fromisoformat(item["last_checked_at"])).total_seconds()
                if age <= stale_after_seconds:
                    active += 1
                else:
                    stale += 1
            latest = items[0]
            age_s = max(0.0, (now - datetime.fromisoformat(latest["last_checked_at"])).total_seconds())
            is_stale = active == 0
            return {
                "status": "stale" if is_stale else latest["status"],
                "monitor_id": latest["monitor_id"],
                "monitors_active": active,
                "monitors_stale": stale,
                "last_checked_at": latest["last_checked_at"],
                "age_seconds": age_s,
                "stale": is_stale,
                "api_ok": latest["api_ok"],
                "store_ok": latest["store_ok"],
                "workers_ok": latest["workers_ok"],
                "collector_ok": latest["collector_ok"],
                "detail": dict(latest["detail"]),
            }
