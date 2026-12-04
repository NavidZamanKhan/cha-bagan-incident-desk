from typing import Any

DEFAULT_EXCLUSIONS = [
    {"id": "canary-route", "enabled": True, "match": {"is_canary": True}},
    {"id": "mesh-local-rate-limit", "enabled": True, "match": {"mesh_rejected": True}},
    {"id": "retried-attempt", "enabled": True, "match": {"attempt_gt": 1}},
]

DEFAULT_LADDER = [
    {"tier": 1, "long": "1h", "short": "5m", "factor": 14.4, "action": "page"},
    {"tier": 2, "long": "6h", "short": "30m", "factor": 6, "action": "page"},
    {"tier": 3, "long": "1d", "short": "2h", "factor": 3, "action": "page"},
    {"tier": 4, "long": "3d", "short": "6h", "factor": 1, "action": "page"},
]

FIELD_ALIASES = {"attempt_number": "attempt"}

def to_seconds(text: str | int) -> int:
    if isinstance(text, int):
        return text
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return int(float(text[:-1]) * units[text[-1]])

def load_slo_policy(policy: dict[str, Any] | None, service: str | None) -> dict[str, Any]:
    policy = policy or {}
    svc = (policy.get("services") or {}).get(service or "", {})
    return {
        "objective": float(policy.get("objective", svc.get("objective", 0.999))),
        "window_days": int(policy.get("window_days", svc.get("window_days", 30))),
        "method": policy.get("budgeting_method", svc.get("budgeting_method", "occurrences")),
        "exclusions": policy.get("exclusions", DEFAULT_EXCLUSIONS),
        "ladder": policy.get("burn_rate_ladder", DEFAULT_LADDER),
        "config_version": policy.get("config_version"),
    }