"""Isolated, server-side demo sessions; no bearer token reaches browser JavaScript."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from backend.adapters.persistence._postgres import _connect
from backend.api.auth import BearerIdentities
from backend.contracts import Actor, ActorRole

DEMO_ROLES = frozenset({ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD,
                        ActorRole.MESH_OWNER, ActorRole.MANAGER})
COOKIE = "cha_bagan_demo_session"
TTL = timedelta(minutes=15)


class DemoSessions:
    def __init__(self, identities: BearerIdentities | None, backend: str):
        self.enabled = os.getenv("CHA_BAGAN_DEMO_ROLES") == "1"
        self.proxy_secret = os.getenv("CHA_BAGAN_DEMO_PROXY_SECRET", "")
        self.isolation_id = os.getenv("CHA_BAGAN_DEMO_ISOLATION_ID", "")
        self.origin = os.getenv("CHA_BAGAN_DEMO_ORIGIN", "")
        self.roles: dict[ActorRole, Actor] = {}
        if not self.enabled:
            return
        if (backend != "postgres" or os.getenv("CHA_BAGAN_DEPLOYMENT_MODE") != "isolated-demo"
                or identities is None or len(self.proxy_secret) < 32
                or len(self.isolation_id) < 16 or not self.origin.startswith("https://")):
            raise ValueError("Demo roles require isolated PostgreSQL, seeded identities, proxy secret and HTTPS origin")
        parsed_origin = urlsplit(self.origin)
        if (not parsed_origin.hostname or parsed_origin.path or parsed_origin.query or parsed_origin.fragment
                or parsed_origin.username or parsed_origin.password or "*" in self.origin):
            raise ValueError("Demo origin must be an exact HTTPS origin")
        raw = json.loads(Path(os.environ["CHA_BAGAN_DEMO_PRINCIPALS_FILE"]).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != {"roles"} or not isinstance(raw["roles"], dict):
            raise ValueError("Invalid demo principal allowlist")
        for role_name, subject in raw["roles"].items():
            role = ActorRole(role_name)
            actor = identities.seeded_actor(subject) if isinstance(subject, str) else None
            if role not in DEMO_ROLES or actor is None or actor.role != role:
                raise ValueError("Demo principal must be a seeded identity with matching role")
            self.roles[role] = actor
        if set(self.roles) != DEMO_ROLES:
            raise ValueError("All four canonical demo roles must be seeded")

    def check_ready(self) -> None:
        if not self.enabled:
            return
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM platform_audit.demo_environment WHERE isolation_id = %s AND database_name = current_database()",
                        (self.isolation_id,))
            if cur.fetchone() is None:
                raise ValueError("Demo database isolation marker is absent")

    def _require_proxy(self, request: Request) -> None:
        supplied = request.headers.get("X-Cha-Bagan-Demo-Proxy", "")
        if not self.enabled or not hmac.compare_digest(supplied, self.proxy_secret):
            raise HTTPException(403, "Demo proxy authorization required")
        if request.headers.get("Origin") != self.origin:
            raise HTTPException(403, "Demo origin mismatch")

    def create(self, request: Request, role: ActorRole) -> tuple[Actor, str]:
        self._require_proxy(request)
        requester = hashlib.sha256((self.proxy_secret + (request.client.host if request.client else "unknown")).encode()).hexdigest()
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (requester,))
            cur.execute("SELECT count(*) FROM platform_audit.demo_session_audit WHERE requester_digest = %s AND recorded_at > now() - interval '10 minutes'",
                        (requester,))
            limited = cur.fetchone()[0] >= 10
            actor = self.roles.get(role)
            outcome = "rate_limited" if limited else "created" if actor else "denied"
            cur.execute("INSERT INTO platform_audit.demo_session_audit (requester_digest, requested_role, outcome) VALUES (%s,%s,%s)",
                        (requester, role.value, outcome))
            if not limited and actor is not None:
                token = secrets.token_urlsafe(48)
                cur.execute("INSERT INTO platform_audit.demo_sessions (token_digest,subject,role,expires_at) VALUES (%s,%s,%s,%s)",
                            (hashlib.sha256(token.encode()).hexdigest(), actor.subject, actor.role.value,
                             datetime.now(UTC) + TTL))
        if limited:
            raise HTTPException(429, "Demo session rate limit exceeded")
        if actor is None:
            raise HTTPException(403, "Demo role is not allowlisted")
        return actor, token

    def authenticate(self, request: Request) -> Actor | None:
        if not self.enabled or COOKIE not in request.cookies:
            return None
        self._require_proxy(request)
        token = request.cookies[COOKIE]
        if len(token) > 256:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT subject,role FROM platform_audit.demo_sessions WHERE token_digest=%s AND expires_at>now() AND revoked_at IS NULL",
                        (digest,))
            row = cur.fetchone()
        actor = self.roles.get(ActorRole(row[1])) if row else None
        return actor if actor and actor.subject == row[0] else None

    def revoke(self, request: Request) -> None:
        self._require_proxy(request)
        token = request.cookies.get(COOKIE, "")
        digest = hashlib.sha256(token.encode()).hexdigest()
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE platform_audit.demo_sessions SET revoked_at=now() WHERE token_digest=%s AND revoked_at IS NULL",
                        (digest,))
            cur.execute("INSERT INTO platform_audit.demo_session_audit (requester_digest, outcome) VALUES (%s, 'revoked')",
                        (digest,))
