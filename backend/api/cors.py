"""Exact browser origins for local development and configured deployments."""

from __future__ import annotations

from urllib.parse import urlsplit

LOCAL_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


def allowed_origins(raw: str | None) -> tuple[str, ...]:
    origins = list(LOCAL_ORIGINS)
    for value in (raw or "").split(","):
        origin = value.strip()
        if not origin:
            continue
        parsed = urlsplit(origin)
        host = parsed.hostname
        local = host in ("localhost", "127.0.0.1")
        if ("*" in origin or parsed.scheme not in ("http", "https")
                or not host or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment
                or parsed.netloc != parsed.netloc.lower()
                or (parsed.scheme != "https" and not local)):
            raise ValueError("CHA_BAGAN_CORS_ORIGINS requires exact HTTPS origins or localhost")
        if origin not in origins:
            origins.append(origin)
    return tuple(origins)
