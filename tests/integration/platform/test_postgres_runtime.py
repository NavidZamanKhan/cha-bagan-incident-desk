"""Repeatable, isolated PostgreSQL runtime probe for Step 2.

This uses a dedicated validation database and creates no application schema.
Pass --phase before, restart PostgreSQL, then pass --phase after.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import psycopg
from psycopg.errors import UniqueViolation


def connect() -> psycopg.Connection:
    secret_path = Path(os.environ["CHA_BAGAN_PG_PASSWORD_FILE"])
    return psycopg.connect(
        host="127.0.0.1",
        port=15432,
        dbname="cha_bagan_validation",
        user="cha_bagan_platform",
        password=secret_path.read_text(encoding="utf-8").strip(),
        connect_timeout=5,
    )


def before_restart() -> None:
    try:
        with psycopg.connect(
            host="127.0.0.1",
            port=15432,
            dbname="cha_bagan_validation",
            user="cha_bagan_platform",
            password="deliberately-invalid-step2-probe",
            connect_timeout=5,
        ):
            pass
    except psycopg.OperationalError as exc:
        assert "password authentication failed" in str(exc), (
            "connection failed for a reason other than bad password"
        )
    else:
        raise AssertionError("PostgreSQL accepted an invalid password")

    with connect() as conn, conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE transaction_probe (id integer PRIMARY KEY, value text NOT NULL)")
        conn.commit()

        cur.execute("INSERT INTO transaction_probe VALUES (1, 'committed')")
        conn.commit()
        cur.execute("SELECT value FROM transaction_probe WHERE id = 1")
        assert cur.fetchone() == ("committed",), "committed row was not visible"

        cur.execute("INSERT INTO transaction_probe VALUES (2, 'rolled back')")
        conn.rollback()
        cur.execute("SELECT count(*) FROM transaction_probe WHERE id = 2")
        assert cur.fetchone() == (0,), "rolled-back row was visible"

        try:
            cur.execute("INSERT INTO transaction_probe VALUES (1, 'duplicate')")
        except UniqueViolation:
            conn.rollback()
        else:
            raise AssertionError("duplicate primary key did not raise UniqueViolation")
        cur.execute("SELECT value FROM transaction_probe WHERE id = 1")
        assert cur.fetchone() == ("committed",), "duplicate changed the original row"

        cur.execute(
            "CREATE TABLE IF NOT EXISTS platform_runtime_probe "
            "(marker text PRIMARY KEY, value text NOT NULL)"
        )
        cur.execute(
            "INSERT INTO platform_runtime_probe (marker, value) VALUES (%s, %s) "
            "ON CONFLICT (marker) DO UPDATE SET value = EXCLUDED.value",
            ("step2-restart", "committed-before-restart"),
        )
        conn.commit()
    print("PASS password enforcement, Python connection, commit, rollback, uniqueness and durable marker")


def after_restart() -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT value FROM platform_runtime_probe WHERE marker = %s",
            ("step2-restart",),
        )
        assert cur.fetchone() == ("committed-before-restart",), "durable marker missing"
    print("PASS committed marker survived PostgreSQL restart")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("before", "after"), required=True)
    args = parser.parse_args()
    if args.phase == "before":
        before_restart()
    else:
        after_restart()
