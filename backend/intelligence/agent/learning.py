"""Pure-core R14 correction precedent reuse and measured calibration metrics.

Strict architectural boundary (AGENTS.md §3):
- Imports ONLY Python stdlib and `backend.contracts`.
- Zero I/O, zero third-party packages, zero cross-layer imports.
- Never fabricates ground truth or coerces zero-denominator rates to 0.0.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from backend.contracts import (
    Attribution, Correction, EvidenceBundle, Precedents, Scope, Severity,
    validate_attribution, validate_evidence_bundle,
)


def check_evidence_path(bundle: EvidenceBundle, attribution: Attribution | None = None) -> tuple[str, ...]:
    """Check the correlator's provenance graph, including its gap references."""
    errors = validate_evidence_bundle(bundle)
    refs = {item.id for item in bundle.evidence}
    if len(refs) != len(bundle.evidence):
        errors.append("DUPLICATE_EVIDENCE_ID")
    for item in bundle.evidence:
        if (not all((item.id, item.source_ref, item.adapter))
                or not re.fullmatch(r"[0-9a-f]{64}", item.raw_digest)):
            errors.append(f"MISSING_EVIDENCE_PROVENANCE:{item.id}")
    for gap in bundle.missing:
        if not refs.issuperset(gap.related_refs):
            errors.append(f"UNRESOLVED_GAP_REFERENCE:{gap.code}")
    if attribution is not None:
        errors.extend(validate_attribution(attribution, bundle))
        for candidate in attribution.ranked_candidates.candidates:
            citations = tuple(ref for finding in candidate.fields for ref in finding.evidence_refs)
            citations += tuple(ref for feature in candidate.features for ref in feature.evidence_refs)
            citations += tuple(ref for gap in candidate.missing for ref in gap.related_refs)
            if not refs.issuperset(citations):
                errors.append(f"UNRESOLVED_CANDIDATE_REFERENCE:{candidate.id}")
    return tuple(errors)

_SCOPE_MATCH_FIELDS: tuple[str, ...] = (
    "environment",
    "service",
    "route",
    "merchant",
    "cluster",
    "subset",
)

_SIGNATURE_EXACT_BONUS: float = 100.0


def _normalize_token(value: str | None) -> str | None:
    """Return a canonical trimmed, single-spaced lowercase token or None if blank."""
    if value is None:
        return None
    normalized = " ".join(value.strip().lower().split())
    return normalized if normalized else None


def build_feature_signature(
    scope: Scope,
    mechanism: str | None = None,
    field: str | None = None,
) -> str:
    """Build a canonical deterministic feature signature for precedent lookup."""
    env = _normalize_token(scope.environment)
    if env is None:
        raise ValueError("Scope.environment must be a non-empty string.")

    parts: list[str] = [f"env={env}"]
    optional_pairs: tuple[tuple[str, str | None], ...] = (
        ("service", scope.service),
        ("route", scope.route),
        ("merchant", scope.merchant),
        ("cluster", scope.cluster),
        ("subset", scope.subset),
        ("mechanism", mechanism),
        ("field", field),
    )
    for key, raw_value in optional_pairs:
        normalized = _normalize_token(raw_value)
        if normalized is not None:
            parts.append(f"{key}={normalized}")
    return "|".join(parts)


def active_corrections(precedents: Precedents) -> tuple[Correction, ...]:
    """Return non-superseded corrections in deterministic order.

    Any correction whose `id` is referenced by another correction's `supersedes`
    field is excluded. Ordering is deterministic: higher `version` first, then
    lexicographical `id`.
    """
    superseded_ids = {
        correction.supersedes
        for correction in precedents.corrections
        if correction.supersedes is not None
        and correction.supersedes.strip()
        and correction.supersedes != correction.id
    }
    active = [
        correction
        for correction in precedents.corrections
        if correction.id not in superseded_ids
    ]
    active.sort(key=lambda item: (-item.version, item.id))
    return tuple(active)


@dataclass(frozen=True)
class PrecedentMatch:
    """Deterministic match between a query scope/signature and an active correction."""

    correction: Correction
    match_score: float
    matched_fields: tuple[str, ...]
    signature_exact: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "matched_fields", tuple(self.matched_fields))


def match_precedents(
    precedents: Precedents,
    scope: Scope,
    feature_signature: str | None = None,
    *,
    limit: int = 5,
) -> tuple[PrecedentMatch, ...]:
    """Match active corrections by exact feature signature and compatible scope.

    Rules:
    - Superseded corrections are excluded via `active_corrections`.
    - `environment` compatibility is strictly required (never matches across environments).
    - Any optional scope field (`service`, `route`, `merchant`, `cluster`, `subset`)
      specified on both query and correction must agree; conflicting values reject the match.
    - Deterministic ranking: exact signature -> matched scope specificity -> higher version -> id.
    """
    if limit <= 0:
        return ()

    query_env = _normalize_token(scope.environment)
    if query_env is None:
        return ()

    query_sig = _normalize_token(feature_signature)
    matches: list[PrecedentMatch] = []

    for correction in active_corrections(precedents):
        corr_env = _normalize_token(correction.scope.environment)
        if corr_env is None or corr_env != query_env:
            continue

        matched_fields: list[str] = ["environment"]
        conflict = False
        for field_name in _SCOPE_MATCH_FIELDS[1:]:
            q_val = _normalize_token(getattr(scope, field_name))
            c_val = _normalize_token(getattr(correction.scope, field_name))
            if q_val is not None and c_val is not None:
                if q_val != c_val:
                    conflict = True
                    break
                matched_fields.append(field_name)

        if conflict:
            continue

        corr_sig = _normalize_token(correction.feature_signature)
        signature_exact = (
            query_sig is not None and corr_sig is not None and query_sig == corr_sig
        )
        score = (_SIGNATURE_EXACT_BONUS if signature_exact else 0.0) + float(
            len(matched_fields)
        )
        matches.append(
            PrecedentMatch(
                correction=correction,
                match_score=score,
                matched_fields=tuple(matched_fields),
                signature_exact=signature_exact,
            )
        )

    matches.sort(
        key=lambda item: (
            not item.signature_exact,
            -len(item.matched_fields),
            -item.correction.version,
            item.correction.id,
        )
    )
    return tuple(matches[:limit])


@dataclass(frozen=True)
class LabelledRunOutcome:
    """Single run's predicted vs actual labelled outcomes for R14 calibration."""

    run_id: str
    predicted_page: bool | None
    actual_page: bool | None
    predicted_cause: str | None
    actual_cause: str | None
    predicted_severity: Severity | None = None
    actual_severity: Severity | None = None
    abstained: bool = False
    evidence_grounded: bool | None = None
    label_source: str | None = None
    should_abstain: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("LabelledRunOutcome.run_id must be a non-empty string.")
        if not isinstance(self.abstained, bool):
            raise ValueError("LabelledRunOutcome.abstained must be a boolean.")


@dataclass(frozen=True)
class CalibrationMetrics:
    """Measured R14 calibration counts and rates over actual labelled runs.

    Any rate whose denominator is zero is strictly `None` (never coerced to 0.0).
    """

    total_runs: int
    labelled_page_runs: int
    page_tp: int
    page_fp: int
    page_tn: int
    page_fn: int
    page_precision: float | None
    page_recall: float | None
    labelled_attribution_runs: int
    attribution_hits: int
    attribution_accuracy: float | None
    abstention_count: int
    labelled_severity_runs: int
    severity_hits: int
    severity_accuracy: float | None
    grounded_checks: int
    grounded_passes: int
    grounded_rate: float | None
    unlabelled_runs: int
    attribution_precision_denominator: int
    attribution_precision: float | None
    labelled_abstentions: int
    expected_abstentions: int
    correct_abstentions: int
    correct_abstention_rate: float | None
    abstention_recall: float | None


def compute_calibration(outcomes: Sequence[LabelledRunOutcome]) -> CalibrationMetrics:
    """Compute exact calibration metrics strictly from supplied labelled outcomes.

    Never invents ground truth:
    - Runs with no actual labels (`actual_page`, `actual_cause`, `actual_severity` all
      missing/blank) increment `unlabelled_runs` and are never counted as hits or misses.
    - Abstained runs increment `abstention_count` and are excluded from attribution
      accuracy denominators rather than counted as hits or misses.
    - Every ratio returns `None` whenever its denominator is 0.
    """
    total_runs = len(outcomes)
    labelled_page_runs = 0
    page_tp = 0
    page_fp = 0
    page_tn = 0
    page_fn = 0

    labelled_attribution_runs = 0
    attribution_hits = 0
    abstention_count = 0

    labelled_severity_runs = 0
    severity_hits = 0

    grounded_checks = 0
    grounded_passes = 0

    unlabelled_runs = 0
    attribution_precision_denominator = 0
    labelled_abstentions = 0
    expected_abstentions = 0
    correct_abstentions = 0

    for outcome in outcomes:
        actual_cause = _normalize_token(outcome.actual_cause)
        predicted_cause = _normalize_token(outcome.predicted_cause)

        has_actual_label = (
            outcome.actual_page is not None
            or actual_cause is not None
            or outcome.actual_severity is not None
            or outcome.should_abstain is not None
        )
        if not has_actual_label:
            unlabelled_runs += 1

        if outcome.abstained:
            abstention_count += 1
            if outcome.should_abstain is not None:
                labelled_abstentions += 1
                correct_abstentions += int(outcome.should_abstain)
        if outcome.should_abstain is True:
            expected_abstentions += 1
        if (not outcome.abstained and predicted_cause is not None
                and (actual_cause is not None or outcome.should_abstain is True)):
            attribution_precision_denominator += 1

        if outcome.actual_page is not None and outcome.predicted_page is not None:
            labelled_page_runs += 1
            if outcome.predicted_page and outcome.actual_page:
                page_tp += 1
            elif outcome.predicted_page and not outcome.actual_page:
                page_fp += 1
            elif not outcome.predicted_page and not outcome.actual_page:
                page_tn += 1
            else:
                page_fn += 1

        if (
            not outcome.abstained
            and actual_cause is not None
            and predicted_cause is not None
        ):
            labelled_attribution_runs += 1
            if predicted_cause == actual_cause:
                attribution_hits += 1

        if (
            outcome.actual_severity is not None
            and outcome.predicted_severity is not None
        ):
            labelled_severity_runs += 1
            if outcome.predicted_severity == outcome.actual_severity:
                severity_hits += 1

        if outcome.evidence_grounded is not None:
            grounded_checks += 1
            if outcome.evidence_grounded:
                grounded_passes += 1

    precision_denom = page_tp + page_fp
    recall_denom = page_tp + page_fn

    page_precision = (page_tp / precision_denom) if precision_denom > 0 else None
    page_recall = (page_tp / recall_denom) if recall_denom > 0 else None
    attribution_accuracy = (
        (attribution_hits / labelled_attribution_runs)
        if labelled_attribution_runs > 0
        else None
    )
    severity_accuracy = (
        (severity_hits / labelled_severity_runs)
        if labelled_severity_runs > 0
        else None
    )
    grounded_rate = (
        (grounded_passes / grounded_checks) if grounded_checks > 0 else None
    )

    return CalibrationMetrics(
        total_runs=total_runs,
        labelled_page_runs=labelled_page_runs,
        page_tp=page_tp,
        page_fp=page_fp,
        page_tn=page_tn,
        page_fn=page_fn,
        page_precision=page_precision,
        page_recall=page_recall,
        labelled_attribution_runs=labelled_attribution_runs,
        attribution_hits=attribution_hits,
        attribution_accuracy=attribution_accuracy,
        abstention_count=abstention_count,
        labelled_severity_runs=labelled_severity_runs,
        severity_hits=severity_hits,
        severity_accuracy=severity_accuracy,
        grounded_checks=grounded_checks,
        grounded_passes=grounded_passes,
        grounded_rate=grounded_rate,
        unlabelled_runs=unlabelled_runs,
        attribution_precision_denominator=attribution_precision_denominator,
        attribution_precision=(attribution_hits / attribution_precision_denominator
                               if attribution_precision_denominator else None),
        labelled_abstentions=labelled_abstentions,
        expected_abstentions=expected_abstentions,
        correct_abstentions=correct_abstentions,
        correct_abstention_rate=(correct_abstentions / labelled_abstentions
                                 if labelled_abstentions else None),
        abstention_recall=(correct_abstentions / expected_abstentions
                           if expected_abstentions else None),
    )
