"""Process-durable simulated reversible remediation adapter for Step 9 testing.

Real Git/Gitea and production remediation remain disabled. This adapter persists
simulated effects in a local SQLite file so provider state survives worker crash
and OS process termination during crash-recovery verification.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.contracts import (
    CommandRequest,
    DiffAndGuards,
    EffectReceipt,
    EffectState,
    GuardOutcome,
    GuardTrace,
    ReceiptOrReview,
    ReceiptStatus,
    RunContext,
    SyncObservation,
)

AUTHORITATIVE_NOT_FOUND = "authoritative:not_found"


class PreEffectTransientError(RuntimeError):
    """Transient provider error occurring strictly before any external mutation."""


class AmbiguousEffectError(RuntimeError):
    """Uncertain external outcome where mutation state cannot be established."""


class PersistentSimulatedRemediation:
    """SQLite-backed simulated Remediation adapter; never executes real Git/prod effects."""

    simulated = True

    def __init__(
        self,
        db_path: str | Path,
        *,
        provider_idempotent: bool = True,
        supports_authoritative_not_found: bool = True,
        default_fault_mode: str = "normal",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.provider_idempotent = provider_idempotent
        self.supports_authoritative_not_found = supports_authoritative_not_found
        self.default_fault_mode = default_fault_mode
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS effects ("
                "effect_key TEXT PRIMARY KEY, "
                "target TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "provider_ref TEXT, "
                "fence INTEGER NOT NULL, "
                "command_json TEXT NOT NULL, "
                "execution_count INTEGER NOT NULL DEFAULT 1, "
                "applied_at TEXT, "
                "undone_at TEXT, "
                "detail TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fault_rules ("
                "effect_key TEXT PRIMARY KEY, "
                "mode TEXT NOT NULL, "
                "remaining INTEGER NOT NULL DEFAULT 1)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attempts_log ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "effect_key TEXT NOT NULL, "
                "fence INTEGER NOT NULL, "
                "outcome TEXT NOT NULL, "
                "recorded_at TEXT NOT NULL)"
            )
            conn.execute("COMMIT")

    def set_fault(self, effect_key: str, mode: str, remaining: int = 1) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO fault_rules (effect_key, mode, remaining) VALUES (?, ?, ?) "
                "ON CONFLICT(effect_key) DO UPDATE SET mode = excluded.mode, remaining = excluded.remaining",
                (effect_key, mode, remaining),
            )
            conn.execute("COMMIT")

    def _consume_fault(self, conn: sqlite3.Connection, effect_key: str) -> str:
        for key in (effect_key, "*"):
            row = conn.execute(
                "SELECT mode, remaining FROM fault_rules WHERE effect_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                mode, remaining = str(row[0]), int(row[1])
                if remaining > 1:
                    conn.execute(
                        "UPDATE fault_rules SET remaining = remaining - 1 WHERE effect_key = ?",
                        (key,),
                    )
                elif remaining == 1:
                    conn.execute("DELETE FROM fault_rules WHERE effect_key = ?", (key,))
                return mode
        return self.default_fault_mode

    def execution_count(self, effect_key: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT execution_count FROM effects WHERE effect_key = ?",
                (effect_key,),
            ).fetchone()
            return int(row[0]) if row else 0

    def preview(self, command: CommandRequest, context: RunContext) -> DiffAndGuards:
        target = str(command.target or command.payload.get("target") or "simulated-target")
        return DiffAndGuards(
            target=target,
            diff={"simulated": True, "operation": command.payload.get("operation"),
                  "target_revision": command.payload.get("target_revision")},
            guards=GuardTrace((), GuardOutcome.HOLD),
        )

    def execute(
        self,
        command: CommandRequest,
        effect_key: str,
        fence: int,
        context: RunContext,
    ) -> EffectReceipt:
        now = datetime.now(UTC).isoformat()
        target = str(command.target or command.payload.get("target") or "simulated-target")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            mode = self._consume_fault(conn, effect_key)
            if mode == "crash_before_apply":
                conn.execute(
                    "INSERT INTO attempts_log (effect_key, fence, outcome, recorded_at) "
                    "VALUES (?, ?, ?, ?)",
                    (effect_key, fence, "crash_before_apply", now),
                )
                conn.execute("COMMIT")
                os._exit(137)
            if mode == "transient_pre_effect":
                conn.execute(
                    "INSERT INTO attempts_log (effect_key, fence, outcome, recorded_at) "
                    "VALUES (?, ?, ?, ?)",
                    (effect_key, fence, "transient_pre_effect", now),
                )
                conn.execute("COMMIT")
                raise PreEffectTransientError("Simulated transient failure before provider mutation")
            if mode == "ambiguous_outcome":
                conn.execute(
                    "INSERT OR REPLACE INTO effects "
                    "(effect_key, target, status, provider_ref, fence, command_json, "
                    "execution_count, applied_at, detail) "
                    "VALUES (?, ?, 'unknown', NULL, ?, ?, 1, ?, 'non_authoritative:timeout')",
                    (effect_key, target, fence, json.dumps(command.payload, sort_keys=True), now),
                )
                conn.execute(
                    "INSERT INTO attempts_log (effect_key, fence, outcome, recorded_at) "
                    "VALUES (?, ?, ?, ?)",
                    (effect_key, fence, "ambiguous_outcome", now),
                )
                conn.execute("COMMIT")
                raise AmbiguousEffectError("Simulated ambiguous timeout after dispatch")

            existing = conn.execute(
                "SELECT status, provider_ref, applied_at, execution_count "
                "FROM effects WHERE effect_key = ?",
                (effect_key,),
            ).fetchone()
            if existing is not None and self.provider_idempotent:
                status_val, provider_ref, applied_at, _count = existing
                conn.execute(
                    "INSERT INTO attempts_log (effect_key, fence, outcome, recorded_at) "
                    "VALUES (?, ?, ?, ?)",
                    (effect_key, fence, "idempotent_replay", now),
                )
                conn.execute("COMMIT")
                return EffectReceipt(
                    command_id=f"sim-{uuid4()}",
                    status=ReceiptStatus(status_val),
                    effect_key=effect_key,
                    target=target,
                    provider_ref=provider_ref,
                    applied_at=applied_at,
                )

            provider_ref = f"sim-ref-{uuid4()}"
            if existing is None:
                conn.execute(
                    "INSERT INTO effects "
                    "(effect_key, target, status, provider_ref, fence, command_json, "
                    "execution_count, applied_at, detail) "
                    "VALUES (?, ?, 'applied', ?, ?, ?, 1, ?, 'authoritative:applied')",
                    (effect_key, target, provider_ref, fence,
                     json.dumps(command.payload, sort_keys=True), now),
                )
            else:
                conn.execute(
                    "UPDATE effects SET execution_count = execution_count + 1, fence = ?, "
                    "provider_ref = ?, applied_at = ?, status = 'applied' WHERE effect_key = ?",
                    (fence, provider_ref, now, effect_key),
                )
            conn.execute(
                "INSERT INTO attempts_log (effect_key, fence, outcome, recorded_at) "
                "VALUES (?, ?, ?, ?)",
                (effect_key, fence, mode, now),
            )
            conn.execute("COMMIT")

            if mode == "crash_after_apply":
                os._exit(137)

            return EffectReceipt(
                command_id=f"sim-{uuid4()}",
                status=ReceiptStatus.APPLIED,
                effect_key=effect_key,
                target=target,
                before={"simulated_state": "before"},
                after={"simulated_state": "applied"},
                provider_ref=provider_ref,
                applied_at=now,
            )

    def lookup(self, effect_key: str, context: RunContext) -> EffectState:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status, provider_ref, detail FROM effects WHERE effect_key = ?",
                (effect_key,),
            ).fetchone()
        if row is None:
            detail = (AUTHORITATIVE_NOT_FOUND if self.supports_authoritative_not_found
                      else "non_authoritative:unknown")
            return EffectState(effect_key=effect_key, status=ReceiptStatus.UNKNOWN,
                               provider_ref=None, detail=detail)
        return EffectState(
            effect_key=effect_key,
            status=ReceiptStatus(row[0]),
            provider_ref=row[1],
            detail=row[2],
        )

    def undo(
        self,
        completed_step: EffectReceipt,
        effect_key: str,
        context: RunContext,
    ) -> ReceiptOrReview:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT target, provider_ref FROM effects WHERE effect_key = ?",
                (completed_step.effect_key,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return ReceiptOrReview(receipt=None, review_required=True,
                                       reason="Effect not found in simulated store")
            conn.execute(
                "UPDATE effects SET status = 'compensated', undone_at = ?, "
                "detail = 'authoritative:compensated' WHERE effect_key = ?",
                (now, completed_step.effect_key),
            )
            conn.execute("COMMIT")
        return ReceiptOrReview(
            receipt=EffectReceipt(
                command_id=f"undo-{uuid4()}",
                status=ReceiptStatus.COMPENSATED,
                effect_key=effect_key,
                target=row[0],
                provider_ref=row[1],
                applied_at=now,
            ),
            review_required=False,
            reason="Simulated reversible undo applied",
        )

    def sync_status(self, target: str, sha: str, context: RunContext) -> SyncObservation:
        return SyncObservation(
            target=target,
            desired_sha=sha,
            applied_sha=None,
            synced=None,
            observed_at=datetime.now(UTC).isoformat(),
            detail="Simulated adapter does not observe live GitOps sync",
        )

    def snapshot_all(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT effect_key, target, status, provider_ref, fence, execution_count, detail "
                "FROM effects ORDER BY effect_key"
            ).fetchall()
        return [
            {"effect_key": r[0], "target": r[1], "status": r[2], "provider_ref": r[3],
             "fence": int(r[4]), "execution_count": int(r[5]), "detail": r[6]}
            for r in rows
        ]
