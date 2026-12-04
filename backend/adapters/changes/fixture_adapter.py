"""Fixture-backed ChangeEvent adapter preserving provenance and deterministic IDs.

Implements backend.contracts.ports.ChangeEvent over Part I/corrected
config_revisions and Part II four-source change_events without modifying shared
contracts, mutating caller inputs, fabricating timestamps, or duplicating
classifier/normalizer rules.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from backend.contracts.common import Gap, Result, RunContext, Scope, TimeWindow
from backend.contracts.enums import ChangeEffectKind, ChangeSource
from backend.contracts.models import (
    ChangePageWithSourceReceipts,
    ChangeRecord,
    Revision,
    SourceReceipt,
)
from backend.contracts.validation import canonical_payload_digest
from backend.intelligence.evidence.change_classifier import (
    MutationProof,
    classify_change_event,
)
from backend.intelligence.evidence.target_normalizer import (
    normalize_target,
    normalize_timestamp,
)

_CHANGE_SOURCE_BY_VALUE: dict[str, ChangeSource] = {s.value: s for s in ChangeSource}


@dataclass(frozen=True, slots=True)
class RawChangeProvenance:
    """Immutable raw provenance retained alongside a translated ChangeRecord."""

    source_index: int
    source_ref: str
    raw_digest: str
    raw_event: Mapping[str, Any]
    mutation_proof: MutationProof
    original_timestamps: Mapping[str, Any]
    invalid_timestamps: Mapping[str, tuple[Any, str]]


@dataclass(frozen=True, slots=True)
class ExcludedChangeProvenance:
    """Immutable read-only provenance for events excluded from list() results."""

    source_index: int
    source: ChangeSource
    source_ref: str
    raw_digest: str
    raw_event: Mapping[str, Any]
    original_timestamps: Mapping[str, Any]
    invalid_timestamps: Mapping[str, tuple[Any, str]]
    exclusion_reason: str


@dataclass(frozen=True, slots=True)
class UnsupportedChangeEvent:
    """Raw change event whose source is outside the approved ChangeSource enum."""

    source_index: int
    raw_source: str
    raw_digest: str
    raw_event: Mapping[str, Any]
    reason: str


@dataclass(frozen=True, slots=True)
class TranslatedChange:
    """Pure translation result pairing a ChangeRecord with provenance and instants."""

    record: ChangeRecord
    provenance: RawChangeProvenance
    valid_window_instants: tuple[datetime, ...]


@dataclass(frozen=True, slots=True)
class _IndexedRawEntry:
    """Run-independent pre-indexed raw event stored immutably inside the adapter."""

    source_index: int
    source: ChangeSource
    effect_kind: ChangeEffectKind
    operation: str
    target: str
    source_ref: str
    raw_digest: str
    raw_event: Mapping[str, Any]
    mutation_proof: MutationProof
    asset_path: str | None
    field_path: str | None
    previous_value: str | None
    current_value: str | None
    committed_at: str | None
    merged_at: str | None
    synced_at: str | None
    observed_at: str | None
    original_timestamps: Mapping[str, Any]
    invalid_timestamps: Mapping[str, tuple[Any, str]]
    valid_window_instants: tuple[datetime, ...]
    author: str | None
    revision: str | None
    change_record_id: str | None
    signature: str | None
    is_emergency: bool
    message: str | None
    event_environment: str | None
    event_cluster: str | None

    def materialize(self, run_id: str) -> ChangeRecord:
        """Build a run-scoped ChangeRecord deterministically without mutation."""
        return ChangeRecord(
            id=_build_change_id(run_id, self.source, self.source_index, self.raw_digest),
            run_id=run_id,
            source=self.source,
            effect_kind=self.effect_kind,
            operation=self.operation,
            target=self.target,
            source_ref=self.source_ref,
            asset_path=self.asset_path,
            field_path=self.field_path,
            previous_value=self.previous_value,
            current_value=self.current_value,
            committed_at=self.committed_at,
            merged_at=self.merged_at,
            synced_at=self.synced_at,
            observed_at=self.observed_at,
            author=self.author,
            revision=self.revision,
            change_record_id=self.change_record_id,
            signature=self.signature,
            is_emergency=self.is_emergency,
        )

    def to_provenance(self) -> RawChangeProvenance:
        return RawChangeProvenance(
            source_index=self.source_index,
            source_ref=self.source_ref,
            raw_digest=self.raw_digest,
            raw_event=self.raw_event,
            mutation_proof=self.mutation_proof,
            original_timestamps=self.original_timestamps,
            invalid_timestamps=self.invalid_timestamps,
        )

    def to_excluded_provenance(self, reason: str) -> ExcludedChangeProvenance:
        return ExcludedChangeProvenance(
            source_index=self.source_index,
            source=self.source,
            source_ref=self.source_ref,
            raw_digest=self.raw_digest,
            raw_event=self.raw_event,
            original_timestamps=self.original_timestamps,
            invalid_timestamps=self.invalid_timestamps,
            exclusion_reason=reason,
        )


def _deep_freeze(value: Any) -> Any:
    """Recursively convert nested containers into immutable read-only views."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_deep_freeze(item) for item in value)
    return value


def _to_plain_json(value: Any) -> Any:
    """Convert mapping/sequence structures into plain JSON-serializable objects."""
    if isinstance(value, Mapping):
        return {str(k): _to_plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_to_plain_json(item) for item in value)
    return value


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _value_to_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _validate_source_collection(
    sources: Iterable[ChangeSource], *, name: str
) -> tuple[ChangeSource, ...]:
    if isinstance(sources, (str, bytes, Mapping)) or not isinstance(sources, Iterable):
        raise TypeError(f"{name} must be an iterable of ChangeSource")
    deduped: list[ChangeSource] = []
    seen: set[ChangeSource] = set()
    for item in sources:
        if not isinstance(item, ChangeSource):
            raise TypeError(
                f"{name} entries must be ChangeSource, got {type(item).__name__}"
            )
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return tuple(deduped)


def _build_source_ref(
    raw_event: Mapping[str, Any], source: ChangeSource, index: int, raw_digest: str
) -> str:
    raw_id = raw_event.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id
    return f"{source.value}:{index:04d}:{raw_digest[:12]}"


def _build_change_id(
    run_id: str, source: ChangeSource, index: int, raw_digest: str
) -> str:
    return f"chg-{run_id}-{source.value}-{index:04d}-{raw_digest[:8]}"


def _index_raw_event(
    raw_event: Mapping[str, Any], index: int
) -> _IndexedRawEntry | UnsupportedChangeEvent:
    if not isinstance(raw_event, Mapping):
        raise TypeError(f"raw_event must be a Mapping, got {type(raw_event).__name__}")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError(f"index must be a non-negative int, got {index!r}")

    plain_payload = _to_plain_json(raw_event)
    raw_digest = canonical_payload_digest(plain_payload)
    frozen_raw = _deep_freeze(raw_event)
    classified = classify_change_event(raw_event)

    source_enum = _CHANGE_SOURCE_BY_VALUE.get(classified.source)
    if source_enum is None:
        return UnsupportedChangeEvent(
            source_index=index,
            raw_source=classified.source,
            raw_digest=raw_digest,
            raw_event=frozen_raw,
            reason=(
                f"Unrecognized change source {classified.source!r} is not in "
                "approved ChangeSource."
            ),
        )

    effect_kind = ChangeEffectKind(classified.effect_kind.value)
    operation = _clean_str(classified.operation) or "unknown"

    norm_target = normalize_target(classified.target)
    target = (
        norm_target.normalized
        if (not norm_target.is_missing and norm_target.normalized is not None)
        else "unknown"
    )

    source_ref = _build_source_ref(raw_event, source_enum, index, raw_digest)
    asset_path = _clean_str(raw_event.get("path")) or _clean_str(raw_event.get("resource"))

    if classified.field_delta is not None and classified.field_delta.field is not None:
        field_path: str | None = classified.field_delta.field
    else:
        field_path = _clean_str(raw_event.get("field")) or _clean_str(
            raw_event.get("flag")
        )

    previous_value = (
        _value_to_optional_str(classified.field_delta.previous)
        if classified.field_delta is not None
        else None
    )
    current_value = (
        _value_to_optional_str(classified.field_delta.current)
        if classified.field_delta is not None
        else None
    )

    raw_observed = raw_event.get("observed_at")
    if raw_observed is None:
        raw_observed = raw_event.get("at")
    raw_lifecycle: dict[str, Any] = {
        "committed_at": raw_event.get("committed_at"),
        "merged_at": raw_event.get("merged_at"),
        "synced_at": raw_event.get("synced_at"),
        "observed_at": raw_observed,
    }

    original_ts_map: dict[str, Any] = {}
    normalized_ts: dict[str, str | None] = {}
    invalid_ts: dict[str, tuple[Any, str]] = {}
    valid_instants: list[datetime] = []

    for field_name, raw_ts in raw_lifecycle.items():
        if raw_ts is None:
            original_ts_map[field_name] = None
            normalized_ts[field_name] = None
            continue
        if not isinstance(raw_ts, str):
            frozen_ts = _deep_freeze(raw_ts)
            original_ts_map[field_name] = frozen_ts
            normalized_ts[field_name] = None
            invalid_ts[field_name] = (frozen_ts, "invalid_type")
            continue
        original_ts_map[field_name] = raw_ts
        stripped_ts = raw_ts.strip()
        if not stripped_ts:
            normalized_ts[field_name] = None
            invalid_ts[field_name] = (raw_ts, "missing")
            continue
        ts_norm = normalize_timestamp(stripped_ts)
        if ts_norm.is_valid and ts_norm.utc_datetime is not None:
            normalized_ts[field_name] = ts_norm.normalized_utc
            valid_instants.append(ts_norm.utc_datetime)
        else:
            normalized_ts[field_name] = None
            invalid_ts[field_name] = (raw_ts, ts_norm.status.value)

    author = (
        _clean_str(raw_event.get("author"))
        or _clean_str(raw_event.get("user"))
        or _clean_str(raw_event.get("actor"))
    )
    signature = _clean_str(raw_event.get("signature"))
    message_val = raw_event.get("message")
    message = message_val if isinstance(message_val, str) else None

    return _IndexedRawEntry(
        source_index=index,
        source=source_enum,
        effect_kind=effect_kind,
        operation=operation,
        target=target,
        source_ref=source_ref,
        raw_digest=raw_digest,
        raw_event=frozen_raw,
        mutation_proof=classified.mutation_proof,
        asset_path=asset_path,
        field_path=field_path,
        previous_value=previous_value,
        current_value=current_value,
        committed_at=normalized_ts["committed_at"],
        merged_at=normalized_ts["merged_at"],
        synced_at=normalized_ts["synced_at"],
        observed_at=normalized_ts["observed_at"],
        original_timestamps=MappingProxyType(original_ts_map),
        invalid_timestamps=MappingProxyType(invalid_ts),
        valid_window_instants=tuple(valid_instants),
        author=author,
        revision=classified.revision,
        change_record_id=_clean_str(raw_event.get("change_record")),
        signature=signature,
        is_emergency=raw_event.get("is_emergency") is True,
        message=message,
        event_environment=_clean_str(raw_event.get("environment")),
        event_cluster=_clean_str(raw_event.get("cluster")),
    )


def translate_raw_change_event(
    raw_event: Mapping[str, Any],
    *,
    run_id: str,
    index: int,
) -> TranslatedChange | UnsupportedChangeEvent:
    """Translate one raw change record into a run-scoped ChangeRecord + provenance."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")

    indexed = _index_raw_event(raw_event, index)
    if isinstance(indexed, UnsupportedChangeEvent):
        return indexed
    return TranslatedChange(
        record=indexed.materialize(run_id),
        provenance=indexed.to_provenance(),
        valid_window_instants=indexed.valid_window_instants,
    )


class FixtureChangeEventAdapter:
    """Fixture-backed adapter implementing backend.contracts.ports.ChangeEvent."""

    def __init__(
        self,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        available_sources: Iterable[ChangeSource] | None = None,
        unavailable_sources: Iterable[ChangeSource] = (),
        source_errors: Mapping[ChangeSource, Gap] | None = None,
        environment: str | None = None,
        cluster: str | None = None,
    ) -> None:
        if isinstance(raw_events, (str, bytes, Mapping)) or not isinstance(
            raw_events, Sequence
        ):
            raise TypeError("raw_events must be a sequence of mappings")

        frozen_available: frozenset[ChangeSource] | None = None
        if available_sources is not None:
            frozen_available = frozenset(
                _validate_source_collection(available_sources, name="available_sources")
            )
        frozen_unavailable = frozenset(
            _validate_source_collection(unavailable_sources, name="unavailable_sources")
        )
        if frozen_available is not None and (frozen_available & frozen_unavailable):
            overlap = sorted(s.value for s in (frozen_available & frozen_unavailable))
            raise ValueError(
                f"Sources cannot be both available and unavailable: {overlap}"
            )

        validated_errors: dict[ChangeSource, Gap] = {}
        if source_errors is not None:
            if not isinstance(source_errors, Mapping):
                raise TypeError("source_errors must be a mapping of ChangeSource to Gap")
            for src_key, gap_val in source_errors.items():
                if not isinstance(src_key, ChangeSource):
                    raise TypeError(
                        f"source_errors keys must be ChangeSource, got {type(src_key).__name__}"
                    )
                if not isinstance(gap_val, Gap):
                    raise TypeError(
                        f"source_errors values must be Gap, got {type(gap_val).__name__}"
                    )
                validated_errors[src_key] = gap_val

        entries: list[_IndexedRawEntry] = []
        unsupported: list[UnsupportedChangeEvent] = []
        for idx, raw_event in enumerate(raw_events):
            indexed = _index_raw_event(raw_event, idx)
            if isinstance(indexed, UnsupportedChangeEvent):
                unsupported.append(indexed)
            else:
                entries.append(indexed)

        self._entries: tuple[_IndexedRawEntry, ...] = tuple(entries)
        self._unsupported_events: tuple[UnsupportedChangeEvent, ...] = tuple(unsupported)
        self._observed_sources: frozenset[ChangeSource] = frozenset(
            entry.source for entry in self._entries
        )
        self._available_sources = frozen_available
        self._unavailable_sources = frozen_unavailable
        self._source_errors: Mapping[ChangeSource, Gap] = MappingProxyType(
            validated_errors
        )
        self._environment = _clean_str(environment)
        self._cluster = _clean_str(cluster)

    @classmethod
    def from_fixture_dict(
        cls,
        fixture_data: Mapping[str, Any],
        *,
        available_sources: Iterable[ChangeSource] | None = None,
        source_errors: Mapping[ChangeSource, Gap] | None = None,
        environment: str | None = None,
        cluster: str | None = None,
    ) -> FixtureChangeEventAdapter:
        """Construct an adapter from a pre-parsed Part I/corrected or Part II fixture."""
        if not isinstance(fixture_data, Mapping):
            raise TypeError(
                f"fixture_data must be a Mapping, got {type(fixture_data).__name__}"
            )

        if "change_events" in fixture_data:
            raw_events = fixture_data["change_events"]
            return cls(
                raw_events,
                available_sources=available_sources,
                source_errors=source_errors,
                environment=environment,
                cluster=cluster,
            )

        if "config_revisions" in fixture_data:
            raw_events = fixture_data["config_revisions"]
            resolved_available = (
                frozenset(
                    _validate_source_collection(available_sources, name="available_sources")
                )
                if available_sources is not None
                else frozenset({ChangeSource.GIT})
            )
            unavailable = frozenset(ChangeSource) - resolved_available
            return cls(
                raw_events,
                available_sources=resolved_available,
                unavailable_sources=unavailable,
                source_errors=source_errors,
                environment=environment,
                cluster=cluster,
            )

        return cls(
            (),
            available_sources=frozenset(),
            unavailable_sources=frozenset(ChangeSource),
            source_errors=source_errors,
            environment=environment,
            cluster=cluster,
        )

    @classmethod
    def from_fixture_path(
        cls,
        path: str | Path,
        *,
        available_sources: Iterable[ChangeSource] | None = None,
        source_errors: Mapping[ChangeSource, Gap] | None = None,
        environment: str | None = None,
        cluster: str | None = None,
    ) -> FixtureChangeEventAdapter:
        """Load a fixture JSON file from disk and return a configured adapter."""
        fixture_data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_fixture_dict(
            fixture_data,
            available_sources=available_sources,
            source_errors=source_errors,
            environment=environment,
            cluster=cluster,
        )

    @property
    def unsupported_events(self) -> tuple[UnsupportedChangeEvent, ...]:
        """Return immutable diagnostics for raw events with unsupported sources."""
        return self._unsupported_events

    @property
    def undated_events(self) -> tuple[ExcludedChangeProvenance, ...]:
        """Return immutable provenance for all events lacking valid timestamps."""
        return tuple(
            entry.to_excluded_provenance("NO_VALID_LIFECYCLE_TIMESTAMP")
            for entry in self._entries
            if not entry.valid_window_instants
        )

    def provenance_for(self, record: ChangeRecord) -> RawChangeProvenance | None:
        """Look up immutable raw provenance for a ChangeRecord emitted by this adapter."""
        if not isinstance(record, ChangeRecord):
            raise TypeError(f"record must be ChangeRecord, got {type(record).__name__}")
        for entry in self._entries:
            if (
                entry.source == record.source
                and entry.source_ref == record.source_ref
                and _build_change_id(
                    record.run_id, entry.source, entry.source_index, entry.raw_digest
                )
                == record.id
            ):
                return entry.to_provenance()
        return None

    def _source_status(self, src: ChangeSource) -> tuple[bool, Gap | None]:
        """Return (is_available, gap_if_unavailable) consistently for list/revision."""
        if src in self._source_errors:
            return False, self._source_errors[src]

        if src in self._unavailable_sources or (
            self._available_sources is not None and src not in self._available_sources
        ):
            return False, Gap(
                code="SOURCE_NOT_IN_FIXTURE",
                source=src.value,
                retryable=False,
                detail=f"Source {src.value!r} is not represented in this fixture.",
            )

        if self._available_sources is None and src not in self._observed_sources:
            unsupported_note = (
                f" ({len(self._unsupported_events)} unsupported-source event(s) retained)"
                if self._unsupported_events
                else ""
            )
            return False, Gap(
                code="SOURCE_AVAILABILITY_UNKNOWN",
                source=src.value,
                retryable=False,
                detail=(
                    f"Availability of source {src.value!r} cannot be established "
                    f"from observed fixture events{unsupported_note}."
                ),
            )

        return True, None

    def _validate_isolation(
        self, scope: Scope, context: RunContext
    ) -> Gap | None:
        scope_env = _clean_str(scope.environment)
        ctx_env = _clean_str(context.scope.environment)
        if scope_env is None or ctx_env is None or scope_env != ctx_env:
            return Gap(
                code="SCOPE_MISMATCH",
                source="changes",
                retryable=False,
                detail=(
                    f"Requested scope environment {scope.environment!r} does not match "
                    f"RunContext environment {context.scope.environment!r}."
                ),
            )
        if self._environment is not None and scope_env != self._environment:
            return Gap(
                code="SCOPE_MISMATCH",
                source="changes",
                retryable=False,
                detail=(
                    f"Adapter environment {self._environment!r} does not match "
                    f"requested environment {scope_env!r}."
                ),
            )

        scope_cluster = _clean_str(scope.cluster)
        ctx_cluster = _clean_str(context.scope.cluster)
        if (
            scope_cluster is not None
            and ctx_cluster is not None
            and scope_cluster != ctx_cluster
        ):
            return Gap(
                code="SCOPE_MISMATCH",
                source="changes",
                retryable=False,
                detail=(
                    f"Requested scope cluster {scope.cluster!r} conflicts with "
                    f"RunContext cluster {context.scope.cluster!r}."
                ),
            )

        req_cluster = scope_cluster or ctx_cluster
        if self._cluster is not None:
            if req_cluster is None or req_cluster != self._cluster:
                return Gap(
                    code="SCOPE_MISMATCH",
                    source="changes",
                    retryable=False,
                    detail=(
                        f"Adapter cluster {self._cluster!r} requires matching "
                        f"requested cluster, got {req_cluster!r}."
                    ),
                )
        return None

    def _entry_matches_isolation(
        self, entry: _IndexedRawEntry, scope: Scope, context: RunContext
    ) -> bool:
        req_env = _clean_str(scope.environment) or _clean_str(context.scope.environment)
        if entry.event_environment is not None and entry.event_environment != req_env:
            return False
        req_cluster = _clean_str(scope.cluster) or _clean_str(context.scope.cluster)
        if entry.event_cluster is not None:
            if req_cluster is None or entry.event_cluster != req_cluster:
                return False
        return True

    def _validate_window(self, window: TimeWindow) -> tuple[datetime, datetime] | Gap:
        start_norm = normalize_timestamp(window.start)
        end_norm = normalize_timestamp(window.end)
        if (
            not start_norm.is_valid
            or start_norm.utc_datetime is None
            or not end_norm.is_valid
            or end_norm.utc_datetime is None
        ):
            return Gap(
                code="INVALID_WINDOW",
                source="changes",
                retryable=False,
                detail=(
                    "Change query window requires valid timezone-aware RFC 3339 "
                    f"boundaries (start={start_norm.status.value}, "
                    f"end={end_norm.status.value})."
                ),
            )

        start_dt = start_norm.utc_datetime
        end_dt = end_norm.utc_datetime
        if start_dt > end_dt:
            return Gap(
                code="INVALID_WINDOW",
                source="changes",
                retryable=False,
                detail=(
                    f"Window start {window.start!r} must not be after "
                    f"window end {window.end!r}."
                ),
            )
        return start_dt, end_dt

    def excluded_provenance(
        self,
        scope: Scope,
        window: TimeWindow,
        sources: Iterable[ChangeSource],
        context: RunContext,
    ) -> tuple[ExcludedChangeProvenance, ...]:
        """Compute immutable provenance for events excluded under a list() query."""
        if not isinstance(scope, Scope):
            raise TypeError(f"scope must be Scope, got {type(scope).__name__}")
        if not isinstance(window, TimeWindow):
            raise TypeError(f"window must be TimeWindow, got {type(window).__name__}")
        if not isinstance(context, RunContext):
            raise TypeError(f"context must be RunContext, got {type(context).__name__}")
        if not isinstance(context.run_id, str) or not context.run_id.strip():
            raise ValueError("context.run_id must be a non-empty string")

        deduped_sources = set(_validate_source_collection(sources, name="sources"))
        if self._validate_isolation(scope, context) is not None:
            return tuple(
                entry.to_excluded_provenance("SCOPE_MISMATCH")
                for entry in self._entries
                if entry.source in deduped_sources
            )

        win_result = self._validate_window(window)
        if isinstance(win_result, Gap):
            return tuple(
                entry.to_excluded_provenance("INVALID_WINDOW")
                for entry in self._entries
                if entry.source in deduped_sources
            )
        start_dt, end_dt = win_result

        excluded: list[ExcludedChangeProvenance] = []
        for entry in self._entries:
            if entry.source not in deduped_sources:
                continue
            is_avail, src_gap = self._source_status(entry.source)
            if not is_avail and src_gap is not None:
                excluded.append(entry.to_excluded_provenance(src_gap.code))
                continue
            if not self._entry_matches_isolation(entry, scope, context):
                excluded.append(
                    entry.to_excluded_provenance("EVENT_SCOPE_ISOLATION_MISMATCH")
                )
                continue
            if not entry.valid_window_instants:
                excluded.append(
                    entry.to_excluded_provenance("NO_VALID_LIFECYCLE_TIMESTAMP")
                )
                continue
            if not any(start_dt <= ts < end_dt for ts in entry.valid_window_instants):
                excluded.append(entry.to_excluded_provenance("OUTSIDE_TIME_WINDOW"))

        return tuple(excluded)

    def list(
        self,
        scope: Scope,
        window: TimeWindow,
        sources: Iterable[ChangeSource],
        context: RunContext,
    ) -> Result[ChangePageWithSourceReceipts]:
        """List normalized ChangeRecords within [window.start, window.end) with receipts."""
        if not isinstance(scope, Scope):
            raise TypeError(f"scope must be Scope, got {type(scope).__name__}")
        if not isinstance(window, TimeWindow):
            raise TypeError(f"window must be TimeWindow, got {type(window).__name__}")
        if not isinstance(context, RunContext):
            raise TypeError(f"context must be RunContext, got {type(context).__name__}")
        if not isinstance(context.run_id, str) or not context.run_id.strip():
            raise ValueError("context.run_id must be a non-empty string")

        deduped_sources = _validate_source_collection(sources, name="sources")

        isolation_gap = self._validate_isolation(scope, context)
        if isolation_gap is not None:
            return Result.from_gap(isolation_gap)

        win_result = self._validate_window(window)
        if isinstance(win_result, Gap):
            return Result.from_gap(win_result)
        start_dt, end_dt = win_result

        matched_pairs: list[tuple[datetime, int, ChangeRecord]] = []
        receipts: list[SourceReceipt] = []

        for src in deduped_sources:
            is_avail, src_gap = self._source_status(src)
            if not is_avail and src_gap is not None:
                receipts.append(
                    SourceReceipt(
                        source=src,
                        ok=False,
                        count=None,
                        gap_code=src_gap.code,
                        detail=src_gap.detail,
                    )
                )
                continue

            src_count = 0
            undated_excluded = 0
            for entry in self._entries:
                if entry.source is not src:
                    continue
                if not self._entry_matches_isolation(entry, scope, context):
                    continue
                if not entry.valid_window_instants:
                    undated_excluded += 1
                    continue
                in_window = [
                    ts for ts in entry.valid_window_instants if start_dt <= ts < end_dt
                ]
                if in_window:
                    matched_pairs.append(
                        (
                            min(in_window),
                            entry.source_index,
                            entry.materialize(context.run_id),
                        )
                    )
                    src_count += 1

            if undated_excluded > 0:
                receipts.append(
                    SourceReceipt(
                        source=src,
                        ok=True,
                        count=src_count,
                        gap_code="UNDATED_EVENTS_EXCLUDED",
                        detail=(
                            f"Excluded {undated_excluded} event(s) without valid "
                            "timestamps establishing window membership."
                        ),
                    )
                )
            else:
                receipts.append(SourceReceipt(source=src, ok=True, count=src_count))

        matched_pairs.sort(key=lambda item: (item[0], item[1]))
        ordered_records = tuple(item[2] for item in matched_pairs)
        return Result.ok(
            ChangePageWithSourceReceipts(
                items=ordered_records,
                receipts=tuple(receipts),
                next_cursor=None,
            )
        )

    def revision(self, ref: str, context: RunContext) -> Result[Revision]:
        """Resolve a revision ref to a single-source, single-target Revision.

        Completeness policy across all ChangeSource values:
        - Matching local entries in an errored source propagate that source's Gap.
        - Already-proven ambiguity across available sources/targets returns
          AMBIGUOUS_REVISION_SOURCE or AMBIGUOUS_REVISION_TARGET.
        - Any remaining active source error prevents claiming UNKNOWN_REVISION or
          single-source uniqueness, and propagates the deterministic source Gap.
        - Any candidate source with SOURCE_AVAILABILITY_UNKNOWN prevents claiming
          UNKNOWN_REVISION or single-source uniqueness, and propagates the
          deterministic first SOURCE_AVAILABILITY_UNKNOWN Gap (sorted by source).
        - Explicitly unavailable sources (SOURCE_NOT_IN_FIXTURE) without source
          errors or unknown availability never block an unambiguous match from an
          available source.
        """
        if not isinstance(context, RunContext):
            raise TypeError(f"context must be RunContext, got {type(context).__name__}")
        if not isinstance(context.run_id, str) or not context.run_id.strip():
            raise ValueError("context.run_id must be a non-empty string")

        isolation_gap = self._validate_isolation(context.scope, context)
        if isolation_gap is not None:
            return Result.from_gap(isolation_gap)

        cleaned_ref = _clean_str(ref)
        if cleaned_ref is None or cleaned_ref.lower() == "unknown":
            return Result.from_gap(
                Gap(
                    code="UNKNOWN_REVISION",
                    source="changes",
                    retryable=False,
                    detail=f"Revision reference {ref!r} is missing or unknown.",
                )
            )

        iso_matches = [
            entry
            for entry in self._entries
            if entry.revision == cleaned_ref
            and self._entry_matches_isolation(entry, context.scope, context)
        ]

        matching_errored_sources: list[ChangeSource] = []
        unavailable_gaps: list[Gap] = []
        available_matches: list[_IndexedRawEntry] = []

        for entry in iso_matches:
            if entry.source in self._source_errors:
                matching_errored_sources.append(entry.source)
                continue
            is_avail, src_gap = self._source_status(entry.source)
            if not is_avail and src_gap is not None:
                unavailable_gaps.append(src_gap)
                continue
            available_matches.append(entry)

        if matching_errored_sources:
            matching_errored_sources.sort(key=lambda s: s.value)
            return Result.from_gap(self._source_errors[matching_errored_sources[0]])

        if available_matches:
            distinct_sources = sorted({entry.source.value for entry in available_matches})
            if len(distinct_sources) > 1:
                return Result.from_gap(
                    Gap(
                        code="AMBIGUOUS_REVISION_SOURCE",
                        source="changes",
                        retryable=False,
                        detail=(
                            f"Revision {cleaned_ref!r} matches multiple sources: "
                            f"{', '.join(distinct_sources)}."
                        ),
                    )
                )

            distinct_targets = sorted({entry.target for entry in available_matches})
            if len(distinct_targets) > 1:
                return Result.from_gap(
                    Gap(
                        code="AMBIGUOUS_REVISION_TARGET",
                        source="changes",
                        retryable=False,
                        detail=(
                            f"Revision {cleaned_ref!r} matches multiple targets: "
                            f"{', '.join(distinct_targets)}."
                        ),
                    )
                )

        if self._source_errors:
            active_errored_sources = sorted(
                self._source_errors, key=lambda s: s.value
            )
            return Result.from_gap(self._source_errors[active_errored_sources[0]])

        unknown_availability_gaps: list[Gap] = []
        for src in sorted(ChangeSource, key=lambda s: s.value):
            is_avail, src_gap = self._source_status(src)
            if (
                not is_avail
                and src_gap is not None
                and src_gap.code == "SOURCE_AVAILABILITY_UNKNOWN"
            ):
                unknown_availability_gaps.append(src_gap)
        if unknown_availability_gaps:
            return Result.from_gap(unknown_availability_gaps[0])

        if not available_matches:
            if unavailable_gaps:
                unavailable_gaps.sort(key=lambda g: g.source)
                return Result.from_gap(unavailable_gaps[0])
            return Result.from_gap(
                Gap(
                    code="UNKNOWN_REVISION",
                    source="changes",
                    retryable=False,
                    detail=f"No change records found for revision {cleaned_ref!r}.",
                )
            )

        first = available_matches[0]
        author = next((e.author for e in available_matches if e.author is not None), None)
        message = next((e.message for e in available_matches if e.message is not None), None)
        committed_at = next(
            (e.committed_at for e in available_matches if e.committed_at is not None),
            None,
        )
        changes = tuple(e.materialize(context.run_id) for e in available_matches)
        return Result.ok(
            Revision(
                revision=cleaned_ref,
                source=first.source,
                target=first.target,
                author=author,
                message=message,
                committed_at=committed_at,
                changes=changes,
            )
        )
