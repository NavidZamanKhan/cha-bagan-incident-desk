"""Database-backed checks for private Step 3 persistence primitives."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from backend.adapters.persistence._postgres import (
    _commit,
    _connect,
    _IdempotencyConflict,
    _install_schema,
    _StaleVersion,
)

SCHEMA = "platform_step3_probe"


@pytest.fixture(scope="session", autouse=True)
def schema() -> None:
    _install_schema()


@pytest.fixture
def incident():
    stream_id = f"incident/{uuid4()}"
    try:
        yield stream_id
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(f"DELETE FROM {SCHEMA}.command_attempts WHERE scope = %s", (stream_id,))
            cur.execute(f"DELETE FROM {SCHEMA}.command_keys WHERE scope = %s", (stream_id,))
            cur.execute(
                f"DELETE FROM {SCHEMA}.outbox WHERE event_id IN "
                f"(SELECT event_id FROM {SCHEMA}.events WHERE stream_id = %s)",
                (stream_id,),
            )
            cur.execute(f"DELETE FROM {SCHEMA}.events WHERE stream_id = %s", (stream_id,))
            cur.execute(f"DELETE FROM {SCHEMA}.streams WHERE stream_id = %s", (stream_id,))


def submit(stream_id: str, key: str, version: int, **changes):
    values = {
        "stream_id": stream_id,
        "expected_version": version,
        "scope": stream_id,
        "idempotency_key": key,
        "event_type": "incident_observed",
        "event_payload": {"source": "step3-probe"},
        "snapshot": {"processing": "queued"},
        "destination": "worker-probe",
        "delivery_key": f"{stream_id}:{key}",
        "delivery_payload": {"stream_id": stream_id},
    }
    values.update(changes)
    return _commit(**values)


def state(stream_id: str):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT version, snapshot FROM {SCHEMA}.streams WHERE stream_id = %s", (stream_id,))
        head = cur.fetchone()
        cur.execute(f"SELECT count(*) FROM {SCHEMA}.events WHERE stream_id = %s", (stream_id,))
        events = cur.fetchone()[0]
        cur.execute(
            f"SELECT count(*) FROM {SCHEMA}.outbox WHERE event_id IN "
            f"(SELECT event_id FROM {SCHEMA}.events WHERE stream_id = %s)",
            (stream_id,),
        )
        outbox = cur.fetchone()[0]
        cur.execute(f"SELECT count(*) FROM {SCHEMA}.command_keys WHERE scope = %s", (stream_id,))
        keys = cur.fetchone()[0]
        cur.execute(
            f"SELECT disposition FROM {SCHEMA}.command_attempts WHERE scope = %s "
            "ORDER BY attempt_id",
            (stream_id,),
        )
        attempts = [row[0] for row in cur.fetchall()]
        return head, events, outbox, keys, attempts


def test_atomic_commit_replay_and_rollback(incident: str) -> None:
    first = submit(incident, "first", 0)
    assert first["version"] == 1
    assert state(incident) == ((1, {"processing": "queued"}), 1, 1, 1, [])

    # The stream is now at version 1. The original key must win before a stale-version check.
    assert submit(incident, "first", 0) == first
    assert state(incident) == ((1, {"processing": "queued"}), 1, 1, 1, ["replayed"])

    with pytest.raises(_IdempotencyConflict):
        submit(incident, "first", 0, event_payload={"source": "different"})
    assert state(incident) == (
        (1, {"processing": "queued"}), 1, 1, 1, ["replayed", "conflict"]
    )

    # A duplicate delivery key fails after event/projection writes, then rolls all back.
    with pytest.raises(psycopg.errors.UniqueViolation):
        submit(incident, "second", 1, delivery_key=f"{incident}:first")
    assert state(incident) == (
        (1, {"processing": "queued"}), 1, 1, 1, ["replayed", "conflict"]
    )
    second = submit(incident, "second", 1)
    assert second["version"] == 2
    assert state(incident)[:4] == ((2, {"processing": "queued"}), 2, 2, 2)


def test_concurrent_version_conflict(incident: str) -> None:
    gate = Barrier(2)

    def attempt(key: str):
        gate.wait(timeout=5)
        try:
            return submit(incident, key, 0)
        except _StaleVersion:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ("a", "b")))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert results.count("stale") == 1
    assert state(incident)[:4] == ((1, {"processing": "queued"}), 1, 1, 1)


def test_concurrent_same_key_returns_one_outcome(incident: str) -> None:
    gate = Barrier(2)

    def attempt():
        gate.wait(timeout=5)
        return submit(incident, "same", 0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert results[0] == results[1]
    assert state(incident) == ((1, {"processing": "queued"}), 1, 1, 1, ["replayed"])
