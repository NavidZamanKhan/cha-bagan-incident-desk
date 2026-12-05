"""Server-owned bearer identities for all API replicas."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from backend.contracts import Actor, ActorRole, Scope

_SESSION_ROLES = frozenset({ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD,
                            ActorRole.MESH_OWNER, ActorRole.SERVICE_OWNER,
                            ActorRole.MANAGER})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class BearerIdentities:
    """Immutable mapping of high-entropy token digests to human identities."""

    def __init__(self, path: str):
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != {"principals"} or not isinstance(raw["principals"], list):
            raise ValueError("Invalid authentication principals file")
        identities: dict[str, Actor] = {}
        subjects: set[str] = set()
        grants: dict[str, frozenset[str]] = {}
        for row in raw["principals"]:
            if not isinstance(row, dict) or not {"subject", "role", "token_sha256"} <= set(row) \
                    or set(row) - {"subject", "role", "token_sha256", "owned_services", "owned_clusters"}:
                raise ValueError("Invalid authentication principal")
            subject, digest = row["subject"], row["token_sha256"]
            try:
                role = ActorRole(row["role"])
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid authentication role") from exc
            if (not isinstance(subject, str) or not subject.strip() or subject != subject.strip()
                    or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                    or role not in _SESSION_ROLES or digest in identities or subject in subjects):
                raise ValueError("Invalid or duplicate authentication principal")
            grant_key = ("owned_services" if role is ActorRole.SERVICE_OWNER else
                         "owned_clusters" if role is ActorRole.MESH_OWNER else None)
            if (grant_key is None and ("owned_services" in row or "owned_clusters" in row)) or \
                    (grant_key is not None and any(k in row for k in
                     ({"owned_services", "owned_clusters"} - {grant_key}))):
                raise ValueError("Ownership grants do not match role")
            values = row.get(grant_key, []) if grant_key else []
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip()
                                                   or v != v.strip() for v in values) or \
                    len(values) != len(set(values)):
                raise ValueError("Invalid ownership grants")
            identities[digest] = Actor(subject, role)
            subjects.add(subject)
            grants[subject] = frozenset(values)
        self._identities = identities
        self._subjects = {actor.subject: actor for actor in identities.values()}
        self.subjects = frozenset(subjects)
        self._grants = grants

    def may_access(self, actor: Actor, scope: Scope) -> bool:
        if actor.role in (ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD):
            return True
        if actor.role is ActorRole.SERVICE_OWNER:
            return bool(scope.service and scope.service in self._grants.get(actor.subject, ()))
        if actor.role is ActorRole.MESH_OWNER:
            return bool(scope.cluster and scope.cluster in self._grants.get(actor.subject, ()))
        return False

    def seeded_actor(self, subject: str) -> Actor | None:
        return self._subjects.get(subject)

    def authenticate(self, authorization: str | None) -> Actor | None:
        if not authorization or not authorization.startswith("Bearer "):
            return None
        token = authorization[7:]
        if not 32 <= len(token) <= 512 or token.strip() != token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for expected, actor in self._identities.items():
            if hmac.compare_digest(digest, expected):
                return actor
        return None
