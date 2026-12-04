"""Deterministic, conservative target and timestamp normalization for evidence correlation.

Applies only fixture-verified target canonicalizations and strict RFC 3339
timezone-aware UTC normalization without mutating inputs, fabricating values,
or performing I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from backend.contracts.common import TimeWindow

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"

_DESTINATIONRULE_PATH_RE = re.compile(rf"^destinationrules/(?P<name>{_DNS_LABEL})\.yaml$")
_DESTINATIONRULE_LOWER_RE = re.compile(rf"^destinationrule/(?P<name>{_DNS_LABEL})$")
_VIRTUALSERVICE_PATH_RE = re.compile(rf"^virtualservices/(?P<name>{_DNS_LABEL})\.yaml$")
_ENVOYFILTER_PATH_RE = re.compile(rf"^envoyfilters/(?P<name>{_DNS_LABEL})\.yaml$")

_NAIVE_RFC3339_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$")
_AWARE_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)


class TargetNormalizationRule(str, Enum):
    """Fixture-verified target normalization rules."""

    DESTINATIONRULE_PATH_TO_RESOURCE = "destinationrule_path_to_resource"
    DESTINATIONRULE_LOWERCASE_KIND_TO_RESOURCE = "destinationrule_lowercase_kind_to_resource"
    VIRTUALSERVICE_PATH_TO_RESOURCE = "virtualservice_path_to_resource"
    ENVOYFILTER_PATH_TO_RESOURCE = "envoyfilter_path_to_resource"


@dataclass(frozen=True, slots=True)
class NormalizedTarget:
    """Result of conservative target normalization preserving original input."""

    original: str | None
    normalized: str | None
    rule: TargetNormalizationRule | None = None
    is_missing: bool = False

    @property
    def was_transformed(self) -> bool:
        """Return True when a fixture-verified normalization rule was applied."""
        return self.rule is not None


class TimestampStatus(str, Enum):
    """Explicit classification of timestamp parsing and timezone validity."""

    VALID = "valid"
    MISSING = "missing"
    NAIVE = "naive"
    UNKNOWN_OFFSET = "unknown_offset"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class NormalizedTimestamp:
    """Result of strict RFC 3339 UTC normalization preserving original input."""

    original: str | None
    normalized_utc: str | None
    utc_datetime: datetime | None
    status: TimestampStatus
    reason: str | None = None

    @property
    def is_valid(self) -> bool:
        """Return True only when the timestamp parsed with an explicit timezone."""
        return self.status is TimestampStatus.VALID


def normalize_target(raw: str | None) -> NormalizedTarget:
    """Normalize a raw target string using only fixture-verified rules.

    Unknown non-empty targets are preserved verbatim without guessing aliases,
    lowercasing, or stripping arbitrary suffixes.
    """
    if raw is None:
        return NormalizedTarget(original=None, normalized=None, rule=None, is_missing=True)
    if not isinstance(raw, str):
        raise TypeError(f"raw target must be str or None, got {type(raw).__name__}")
    if not raw.strip():
        return NormalizedTarget(original=raw, normalized=None, rule=None, is_missing=True)

    match = _DESTINATIONRULE_PATH_RE.match(raw)
    if match is not None:
        return NormalizedTarget(
            original=raw,
            normalized=f"DestinationRule/{match.group('name')}",
            rule=TargetNormalizationRule.DESTINATIONRULE_PATH_TO_RESOURCE,
        )

    match = _DESTINATIONRULE_LOWER_RE.match(raw)
    if match is not None:
        return NormalizedTarget(
            original=raw,
            normalized=f"DestinationRule/{match.group('name')}",
            rule=TargetNormalizationRule.DESTINATIONRULE_LOWERCASE_KIND_TO_RESOURCE,
        )

    match = _VIRTUALSERVICE_PATH_RE.match(raw)
    if match is not None:
        return NormalizedTarget(
            original=raw,
            normalized=f"VirtualService/{match.group('name')}",
            rule=TargetNormalizationRule.VIRTUALSERVICE_PATH_TO_RESOURCE,
        )

    match = _ENVOYFILTER_PATH_RE.match(raw)
    if match is not None:
        return NormalizedTarget(
            original=raw,
            normalized=f"EnvoyFilter/{match.group('name')}",
            rule=TargetNormalizationRule.ENVOYFILTER_PATH_TO_RESOURCE,
        )

    return NormalizedTarget(original=raw, normalized=raw, rule=None, is_missing=False)


def _format_utc_rfc3339(dt: datetime) -> str:
    """Format a UTC-aware datetime deterministically in RFC 3339 UTC ('Z')."""
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc_dt.isoformat().replace("+00:00", "Z")


def normalize_timestamp(raw: str | None) -> NormalizedTimestamp:
    """Normalize a timezone-aware RFC 3339 timestamp to UTC without inventing timezones."""
    if raw is None:
        return NormalizedTimestamp(
            original=None,
            normalized_utc=None,
            utc_datetime=None,
            status=TimestampStatus.MISSING,
            reason="Timestamp is None.",
        )
    if not isinstance(raw, str):
        raise TypeError(f"raw timestamp must be str or None, got {type(raw).__name__}")
    if not raw.strip():
        return NormalizedTimestamp(
            original=raw,
            normalized_utc=None,
            utc_datetime=None,
            status=TimestampStatus.MISSING,
            reason="Timestamp is empty.",
        )

    if _NAIVE_RFC3339_RE.match(raw) is not None:
        try:
            datetime.fromisoformat(raw)
        except ValueError as exc:
            return NormalizedTimestamp(
                original=raw,
                normalized_utc=None,
                utc_datetime=None,
                status=TimestampStatus.INVALID,
                reason=f"Invalid calendar date/time: {exc}",
            )
        return NormalizedTimestamp(
            original=raw,
            normalized_utc=None,
            utc_datetime=None,
            status=TimestampStatus.NAIVE,
            reason="Timestamp lacks timezone offset; refusing to invent a timezone.",
        )

    if _AWARE_RFC3339_RE.match(raw) is not None:
        iso_input = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
        try:
            parsed = datetime.fromisoformat(iso_input)
        except ValueError as exc:
            return NormalizedTimestamp(
                original=raw,
                normalized_utc=None,
                utc_datetime=None,
                status=TimestampStatus.INVALID,
                reason=f"Invalid RFC 3339 timestamp: {exc}",
            )
        if parsed.tzinfo is None:
            return NormalizedTimestamp(
                original=raw,
                normalized_utc=None,
                utc_datetime=None,
                status=TimestampStatus.NAIVE,
                reason="Timestamp lacks timezone offset; refusing to invent a timezone.",
            )
        if raw.endswith("-00:00"):
            return NormalizedTimestamp(
                original=raw,
                normalized_utc=None,
                utc_datetime=None,
                status=TimestampStatus.UNKNOWN_OFFSET,
                reason=(
                    "RFC 3339 '-00:00' denotes an unknown local offset and is not "
                    "treated as confirmed UTC."
                ),
            )
        utc_dt = parsed.astimezone(timezone.utc)
        return NormalizedTimestamp(
            original=raw,
            normalized_utc=_format_utc_rfc3339(utc_dt),
            utc_datetime=utc_dt,
            status=TimestampStatus.VALID,
            reason=None,
        )

    return NormalizedTimestamp(
        original=raw,
        normalized_utc=None,
        utc_datetime=None,
        status=TimestampStatus.INVALID,
        reason=(
            "Unsupported timestamp format; expected timezone-aware RFC 3339 with "
            "up to microsecond (6-digit) precision."
        ),
    )


def build_change_window(anomaly_window: TimeWindow, lookback_s: int) -> TimeWindow:
    """Build a half-open UTC [start, end) change-query window from anomaly_window.end."""
    if not isinstance(anomaly_window, TimeWindow):
        raise TypeError(
            f"anomaly_window must be a TimeWindow, got {type(anomaly_window).__name__}"
        )
    if isinstance(lookback_s, bool) or not isinstance(lookback_s, int):
        raise TypeError(
            f"lookback_s must be a non-negative int, got {type(lookback_s).__name__}"
        )
    if lookback_s < 0:
        raise ValueError(f"lookback_s must be non-negative, got {lookback_s}")

    end_norm = normalize_timestamp(anomaly_window.end)
    if not end_norm.is_valid or end_norm.utc_datetime is None:
        raise ValueError(
            f"anomaly_window.end must be a valid timezone-aware RFC 3339 timestamp "
            f"(status={end_norm.status.value}: {end_norm.reason})"
        )

    end_dt = end_norm.utc_datetime
    start_dt = end_dt - timedelta(seconds=lookback_s)
    return TimeWindow(
        start=_format_utc_rfc3339(start_dt),
        end=_format_utc_rfc3339(end_dt),
        step_s=None,
    )
