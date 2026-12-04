"""Deterministic change-event classification for evidence investigation.

Classifies raw change records from Git, GitOps controllers, Kubernetes audit logs,
and feature-flag providers into effect kinds and mutation-proof levels without
mutating inputs, fabricating timestamps, or relying on external dependencies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

_K8S_READ_ONLY_VERBS = frozenset({"get", "list", "watch"})
_K8S_MUTATION_VERBS = frozenset(
    {"create", "update", "patch", "delete", "deletecollection", "apply"}
)

_GIT_READ_ONLY_OPS = frozenset({"fetch", "clone", "diff", "log", "status"})
_GIT_MUTATION_OPS = frozenset({"commit", "merge", "revert", "push", "config_change"})

_GITOPS_READ_ONLY_OPS = frozenset({"refresh"})
_GITOPS_RECONCILE_OPS = frozenset({"sync", "reconcile", "prune", "self-heal"})
_GITOPS_SKIPPED_OPS = frozenset({"sync-skipped"})
_GITOPS_UNAPPLIED_RESULTS = frozenset({"skipped", "failed", "error", "aborted"})

_FLAG_READ_ONLY_OPS = frozenset({"get", "read", "evaluate", "list"})
_FLAG_MUTATION_OPS = frozenset(
    {"flag_change", "toggle", "update", "set", "patch", "enable", "disable"}
)


class EffectKind(str, Enum):
    """Normalized effect category of a change event."""

    MUTATION = "mutation"
    RECONCILIATION = "reconciliation"
    READ_ONLY = "read_only"
    UNKNOWN = "unknown"


class MutationProof(str, Enum):
    """Evidence strength for whether a change event altered configuration state."""

    PROVEN_FIELD_DELTA = "proven_field_delta"
    NO_FIELD_DELTA = "no_field_delta"
    ATTEMPTED_MUTATION = "attempted_mutation"
    RECONCILIATION_ONLY = "reconciliation_only"
    RECONCILIATION_NOT_APPLIED = "reconciliation_not_applied"
    READ_ONLY = "read_only"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ChangeTimestamps:
    """Distinct lifecycle timestamps preserved verbatim without fabrication."""

    committed_at: str | None = None
    merged_at: str | None = None
    synced_at: str | None = None
    observed_at: str | None = None


@dataclass(frozen=True, slots=True)
class FieldDelta:
    """Captured field-level before/after values from a change event."""

    field: str | None
    previous: Any
    current: Any

    @property
    def has_proven_delta(self) -> bool:
        """Return True only when field, previous, and current are present and differ."""
        return (
            bool(self.field)
            and self.previous is not None
            and self.current is not None
            and self.previous != self.current
        )


@dataclass(frozen=True, slots=True)
class ChangeClassification:
    """Deterministic classification result for a single raw change event."""

    source: str
    effect_kind: EffectKind
    mutation_proof: MutationProof
    operation: str | None
    target: str | None
    field_delta: FieldDelta | None
    revision: str | None
    timestamps: ChangeTimestamps
    is_causal_candidate: bool
    reason: str


def _clean_str(value: Any) -> str | None:
    """Return a stripped non-empty string, or None for non-strings/whitespace."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _extract_timestamps(raw_event: Mapping[str, Any]) -> ChangeTimestamps:
    """Extract distinct change timestamps without copying or synthesizing values."""
    return ChangeTimestamps(
        committed_at=_clean_str(raw_event.get("committed_at")),
        merged_at=_clean_str(raw_event.get("merged_at")),
        synced_at=_clean_str(raw_event.get("synced_at")),
        observed_at=_clean_str(raw_event.get("observed_at"))
        or _clean_str(raw_event.get("at")),
    )


def _detect_source(raw_event: Mapping[str, Any]) -> str:
    """Determine normalized source name from raw event fields."""
    raw_source = _clean_str(raw_event.get("source"))
    if raw_source is not None:
        return raw_source.lower()
    if _clean_str(raw_event.get("commit_sha")) is not None:
        return "git"
    return "unknown"


def _evaluate_field_delta(
    field: str | None, previous: Any, current: Any
) -> tuple[FieldDelta | None, MutationProof]:
    """Distinguish proven field-level delta, no-op delta, and attempted mutation."""
    if field is None and previous is None and current is None:
        return None, MutationProof.ATTEMPTED_MUTATION
    delta = FieldDelta(field=field, previous=previous, current=current)
    if delta.has_proven_delta:
        return delta, MutationProof.PROVEN_FIELD_DELTA
    if (
        field is not None
        and previous is not None
        and current is not None
        and previous == current
    ):
        return delta, MutationProof.NO_FIELD_DELTA
    return delta, MutationProof.ATTEMPTED_MUTATION


def _classify_k8s_audit(
    raw_event: Mapping[str, Any], timestamps: ChangeTimestamps
) -> ChangeClassification:
    raw_verb = _clean_str(raw_event.get("verb")) or _clean_str(
        raw_event.get("operation")
    )
    verb = raw_verb.lower() if raw_verb is not None else None

    target = _clean_str(raw_event.get("resource"))
    if target is None:
        obj_kind = _clean_str(raw_event.get("object_kind"))
        obj_name = _clean_str(raw_event.get("object_name"))
        if obj_kind is not None and obj_name is not None:
            target = f"{obj_kind}/{obj_name}"

    if verb in _K8S_READ_ONLY_VERBS:
        return ChangeClassification(
            source="k8s_audit",
            effect_kind=EffectKind.READ_ONLY,
            mutation_proof=MutationProof.READ_ONLY,
            operation=verb,
            target=target,
            field_delta=None,
            revision=None,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=f"Kubernetes audit verb '{verb}' is read-only observation.",
        )

    if verb in _K8S_MUTATION_VERBS:
        field = _clean_str(raw_event.get("field"))
        previous = (
            raw_event["previous"]
            if "previous" in raw_event
            else raw_event.get("previous_value")
        )
        if "value" in raw_event:
            current = raw_event["value"]
        elif "current" in raw_event:
            current = raw_event["current"]
        else:
            current = raw_event.get("current_value")

        delta, proof = _evaluate_field_delta(field, previous, current)
        if proof is MutationProof.PROVEN_FIELD_DELTA:
            reason = f"Kubernetes audit '{verb}' proved field-level change on '{field}'."
        elif proof is MutationProof.NO_FIELD_DELTA:
            reason = f"Kubernetes audit '{verb}' recorded unchanged field '{field}'."
        else:
            reason = (
                f"Kubernetes audit '{verb}' indicates an attempted mutation without "
                "complete before/after field proof."
            )
        return ChangeClassification(
            source="k8s_audit",
            effect_kind=EffectKind.MUTATION,
            mutation_proof=proof,
            operation=verb,
            target=target,
            field_delta=delta,
            revision=None,
            timestamps=timestamps,
            is_causal_candidate=(proof is not MutationProof.NO_FIELD_DELTA),
            reason=reason,
        )

    return ChangeClassification(
        source="k8s_audit",
        effect_kind=EffectKind.UNKNOWN,
        mutation_proof=MutationProof.UNKNOWN,
        operation=verb,
        target=target,
        field_delta=None,
        revision=None,
        timestamps=timestamps,
        is_causal_candidate=False,
        reason=(
            f"Unrecognized Kubernetes audit verb '{verb}'."
            if verb is not None
            else "Missing Kubernetes audit verb."
        ),
    )


def _classify_git(
    raw_event: Mapping[str, Any], timestamps: ChangeTimestamps
) -> ChangeClassification:
    raw_op = _clean_str(raw_event.get("operation"))
    op = raw_op.lower() if raw_op is not None else "commit"

    revision = (
        _clean_str(raw_event.get("commit_sha"))
        or _clean_str(raw_event.get("sha"))
        or _clean_str(raw_event.get("revision"))
    )

    obj_kind = _clean_str(raw_event.get("object_kind"))
    obj_name = _clean_str(raw_event.get("object_name"))
    if obj_kind is not None and obj_name is not None:
        target: str | None = f"{obj_kind}/{obj_name}"
    else:
        target = (
            _clean_str(raw_event.get("path"))
            or _clean_str(raw_event.get("repo"))
            or _clean_str(raw_event.get("repository"))
        )

    if op in _GIT_READ_ONLY_OPS:
        return ChangeClassification(
            source="git",
            effect_kind=EffectKind.READ_ONLY,
            mutation_proof=MutationProof.READ_ONLY,
            operation=op,
            target=target,
            field_delta=None,
            revision=revision,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=f"Git operation '{op}' is read-only.",
        )

    if op in _GIT_MUTATION_OPS:
        field = _clean_str(raw_event.get("field"))
        previous = (
            raw_event["previous"]
            if "previous" in raw_event
            else raw_event.get("previous_value")
        )
        current = (
            raw_event["current"]
            if "current" in raw_event
            else raw_event.get("current_value")
        )
        delta, proof = _evaluate_field_delta(field, previous, current)
        if proof is MutationProof.PROVEN_FIELD_DELTA:
            reason = f"Git '{op}' proved configuration field change on '{field}'."
        elif proof is MutationProof.NO_FIELD_DELTA:
            reason = f"Git '{op}' recorded no-op change on '{field}' (previous == current)."
        else:
            reason = (
                f"Git '{op}' recorded a configuration mutation without complete "
                "before/after field proof."
            )
        return ChangeClassification(
            source="git",
            effect_kind=EffectKind.MUTATION,
            mutation_proof=proof,
            operation=op,
            target=target,
            field_delta=delta,
            revision=revision,
            timestamps=timestamps,
            is_causal_candidate=(proof is not MutationProof.NO_FIELD_DELTA),
            reason=reason,
        )

    return ChangeClassification(
        source="git",
        effect_kind=EffectKind.UNKNOWN,
        mutation_proof=MutationProof.UNKNOWN,
        operation=op,
        target=target,
        field_delta=None,
        revision=revision,
        timestamps=timestamps,
        is_causal_candidate=False,
        reason=f"Unrecognized Git operation '{op}'.",
    )


def _classify_gitops(
    raw_event: Mapping[str, Any], timestamps: ChangeTimestamps
) -> ChangeClassification:
    raw_op = _clean_str(raw_event.get("event")) or _clean_str(
        raw_event.get("operation")
    )
    op = raw_op.lower() if raw_op is not None else None

    kind = _clean_str(raw_event.get("kind"))
    name = _clean_str(raw_event.get("name"))
    controller = _clean_str(raw_event.get("controller"))
    app = _clean_str(raw_event.get("app"))

    if kind is not None and name is not None:
        target: str | None = f"{kind}/{name}"
    elif controller is not None and app is not None:
        target = f"{controller}/{app}"
    else:
        target = app or name or controller

    revision = _clean_str(raw_event.get("revision")) or _clean_str(
        raw_event.get("image")
    )

    if op in _GITOPS_READ_ONLY_OPS:
        return ChangeClassification(
            source="gitops",
            effect_kind=EffectKind.READ_ONLY,
            mutation_proof=MutationProof.READ_ONLY,
            operation=op,
            target=target,
            field_delta=None,
            revision=revision,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=f"GitOps '{op}' is a read-only state refresh observation.",
        )

    raw_result = _clean_str(raw_event.get("result"))
    result_norm = raw_result.lower() if raw_result is not None else None

    if op in _GITOPS_SKIPPED_OPS or (
        op in _GITOPS_RECONCILE_OPS and result_norm in _GITOPS_UNAPPLIED_RESULTS
    ):
        return ChangeClassification(
            source="gitops",
            effect_kind=EffectKind.RECONCILIATION,
            mutation_proof=MutationProof.RECONCILIATION_NOT_APPLIED,
            operation=op,
            target=target,
            field_delta=None,
            revision=revision,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=(
                f"GitOps '{op}' was an unsuccessful reconciliation attempt "
                f"(result='{raw_result or 'unapplied'}'); does not prove revision was applied."
            ),
        )

    if op in _GITOPS_RECONCILE_OPS:
        return ChangeClassification(
            source="gitops",
            effect_kind=EffectKind.RECONCILIATION,
            mutation_proof=MutationProof.RECONCILIATION_ONLY,
            operation=op,
            target=target,
            field_delta=None,
            revision=revision,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=(
                f"GitOps '{op}' represents controller reconciliation, not an "
                "independent root configuration mutation."
            ),
        )

    return ChangeClassification(
        source="gitops",
        effect_kind=EffectKind.UNKNOWN,
        mutation_proof=MutationProof.UNKNOWN,
        operation=op,
        target=target,
        field_delta=None,
        revision=revision,
        timestamps=timestamps,
        is_causal_candidate=False,
        reason=(
            f"Unrecognized GitOps event '{op}'."
            if op is not None
            else "Missing GitOps event/operation."
        ),
    )


def _classify_feature_flag(
    raw_event: Mapping[str, Any], timestamps: ChangeTimestamps
) -> ChangeClassification:
    raw_op = _clean_str(raw_event.get("operation"))
    op = raw_op.lower() if raw_op is not None else "flag_change"

    flag = _clean_str(raw_event.get("flag")) or _clean_str(raw_event.get("field"))
    target = (
        f"feature_flag/{flag}"
        if flag is not None
        else _clean_str(raw_event.get("provider"))
    )

    if op in _FLAG_READ_ONLY_OPS:
        return ChangeClassification(
            source="feature_flag",
            effect_kind=EffectKind.READ_ONLY,
            mutation_proof=MutationProof.READ_ONLY,
            operation=op,
            target=target,
            field_delta=None,
            revision=None,
            timestamps=timestamps,
            is_causal_candidate=False,
            reason=f"Feature-flag operation '{op}' is read-only.",
        )

    if op in _FLAG_MUTATION_OPS:
        previous = (
            raw_event["previous"]
            if "previous" in raw_event
            else raw_event.get("previous_value")
        )
        if "current" in raw_event:
            current = raw_event["current"]
        elif "current_value" in raw_event:
            current = raw_event["current_value"]
        else:
            current = raw_event.get("value")

        delta, proof = _evaluate_field_delta(flag, previous, current)
        if proof is MutationProof.PROVEN_FIELD_DELTA:
            reason = f"Feature-flag '{op}' proved state change on '{flag}'."
        elif proof is MutationProof.NO_FIELD_DELTA:
            reason = f"Feature-flag '{op}' recorded unchanged state on '{flag}'."
        else:
            reason = (
                f"Feature-flag '{op}' indicates an attempted change without "
                "complete before/after proof."
            )
        return ChangeClassification(
            source="feature_flag",
            effect_kind=EffectKind.MUTATION,
            mutation_proof=proof,
            operation=op,
            target=target,
            field_delta=delta,
            revision=None,
            timestamps=timestamps,
            is_causal_candidate=(proof is not MutationProof.NO_FIELD_DELTA),
            reason=reason,
        )

    return ChangeClassification(
        source="feature_flag",
        effect_kind=EffectKind.UNKNOWN,
        mutation_proof=MutationProof.UNKNOWN,
        operation=op,
        target=target,
        field_delta=None,
        revision=None,
        timestamps=timestamps,
        is_causal_candidate=False,
        reason=f"Unrecognized feature-flag operation '{op}'.",
    )


def classify_change_event(raw_event: Mapping[str, Any]) -> ChangeClassification:
    """Classify a raw change event deterministically without mutating input."""
    if not isinstance(raw_event, Mapping):
        raise TypeError(f"raw_event must be a Mapping, got {type(raw_event).__name__}")

    timestamps = _extract_timestamps(raw_event)
    source = _detect_source(raw_event)

    if source == "k8s_audit":
        return _classify_k8s_audit(raw_event, timestamps)
    if source == "git":
        return _classify_git(raw_event, timestamps)
    if source == "gitops":
        return _classify_gitops(raw_event, timestamps)
    if source == "feature_flag":
        return _classify_feature_flag(raw_event, timestamps)

    op = (
        _clean_str(raw_event.get("operation"))
        or _clean_str(raw_event.get("verb"))
        or _clean_str(raw_event.get("event"))
    )
    target = (
        _clean_str(raw_event.get("resource"))
        or _clean_str(raw_event.get("path"))
        or _clean_str(raw_event.get("flag"))
    )
    return ChangeClassification(
        source=source,
        effect_kind=EffectKind.UNKNOWN,
        mutation_proof=MutationProof.UNKNOWN,
        operation=op,
        target=target,
        field_delta=None,
        revision=_clean_str(raw_event.get("revision")) or _clean_str(raw_event.get("sha")),
        timestamps=timestamps,
        is_causal_candidate=False,
        reason=f"Unknown or unsupported change source '{source}'.",
    )


def classify_change_events(
    raw_events: Iterable[Mapping[str, Any]],
) -> tuple[ChangeClassification, ...]:
    """Classify an iterable of raw change events into an immutable tuple."""
    return tuple(classify_change_event(event) for event in raw_events)
