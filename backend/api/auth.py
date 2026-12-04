"""Server-owned bearer identities for all API replicas."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from backend.contracts import Actor, ActorRole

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
        for row in raw["principals"]:
            if not isinstance(row, dict) or set(row) != {"subject", "role", "token_sha256"}:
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
            identities[digest] = Actor(subject, role)
            subjects.add(subject)
        self._identities = identities
        self.subjects = frozenset(subjects)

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
