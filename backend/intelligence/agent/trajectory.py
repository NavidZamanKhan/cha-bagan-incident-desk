"""Trajectory step builder and secret redaction (pure stdlib + backend.contracts)."""

from collections.abc import Mapping
import re
from typing import Any

from backend.contracts import GuardTrace, TrajectoryStep

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "bearer",
)

_SECRET_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\b(?:gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9\-_]{10,}\b"),
    re.compile(
        r"(?i)\b(password|passwd|secret|token|api_key|apikey|authorization|credential)\s*([:=])\s*([^\s,;\"']+)"
    ),
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def redact_text(text: str | None) -> str | None:
    """Scrub credential/token patterns from freeform summaries and error strings."""
    if text is None:
        return None
    cleaned = text
    for pattern in _SECRET_TEXT_PATTERNS:
        if pattern.groups == 3:
            cleaned = pattern.sub(rf"\1\2{REDACTED}", cleaned)
        else:
            cleaned = pattern.sub(REDACTED, cleaned)
    return cleaned


def redact_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    """Recursively redact sensitive keys and secret-like string values."""
    if not arguments:
        return {}

    def _clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                if _is_sensitive_key(key_str):
                    out[key_str] = REDACTED
                else:
                    out[key_str] = _clean(v)
            return out
        if isinstance(value, (list, tuple)):
            return [_clean(item) for item in value]
        if isinstance(value, str):
            return redact_text(value)
        return value

    result = _clean(arguments)
    return result if isinstance(result, dict) else {}


def summarize_reasoning(raw_summary: str | None, max_len: int = 240) -> str:
    """Produce a concise, single-line, redacted operator summary (never raw CoT)."""
    if not raw_summary:
        return ""
    single_line = " ".join(raw_summary.split())
    redacted = redact_text(single_line) or ""
    if len(redacted) <= max_len:
        return redacted
    return redacted[: max_len - 3].rstrip() + "..."


def build_trajectory_step(
    *,
    run_id: str,
    incident_id: str,
    step_index: int,
    input_digest: str,
    reasoning_summary: str | None,
    tool_name: str | None,
    arguments: Mapping[str, Any] | None,
    result_ref: str | None,
    error: str | None,
    guard_trace: GuardTrace | None,
    duration_ms: float,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    stop_reason: str | None = None,
) -> TrajectoryStep:
    """Build an immutable TrajectoryStep with redacted arguments, summary, and error."""
    return TrajectoryStep(
        step_id=f"{incident_id}:step-{step_index}",
        run_id=run_id,
        incident_id=incident_id,
        step_index=step_index,
        input_digest=input_digest,
        reasoning_summary=summarize_reasoning(reasoning_summary),
        tool_name=tool_name,
        arguments=redact_arguments(arguments),
        result_ref=result_ref,
        error=redact_text(error),
        guard_trace=guard_trace,
        duration_ms=max(0.0, float(duration_ms)),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        stop_reason=stop_reason,
    )
