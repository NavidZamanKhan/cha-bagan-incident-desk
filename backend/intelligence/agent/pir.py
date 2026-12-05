"""Pure-core R14 grounded Post-Incident Review (PIR) generator.

Strict architectural boundary (AGENTS.md §3):
- Imports ONLY Python stdlib and `backend.contracts`.
- Zero I/O, zero third-party packages, zero cross-layer imports.
- Never invents root causes, never emits ungrounded citations, and preserves
  `None` verbatim for missing impact, budget, or verification records.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from backend.contracts import (
    Attribution,
    AttributionDecision,
    Correction,
    EffectReceipt,
    EventEnvelope,
    IncidentView,
    PostIncidentReview,
    Verification,
    VerificationDisposition,
)


class UngroundedCitationError(ValueError):
    """Raised in strict mode when one or more candidate PIR citations are unverified."""

    def __init__(self, ungrounded_refs: Sequence[str]) -> None:
        self.ungrounded_refs: tuple[str, ...] = tuple(ungrounded_refs)
        refs_display = ", ".join(repr(ref) for ref in self.ungrounded_refs)
        super().__init__(
            f"PIR contains ungrounded evidence citation(s): {refs_display}."
        )


def _clean_refs(refs: Iterable[str]) -> tuple[str, ...]:
    """Return non-empty stripped evidence ref strings preserving order without duplicates."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in refs:
        if not isinstance(raw, str):
            continue
        ref = raw.strip()
        if ref and ref not in seen:
            seen.add(ref)
            cleaned.append(ref)
    return tuple(cleaned)


def _collect_attribution_refs(attribution: Attribution | None) -> tuple[str, ...]:
    """Extract all candidate evidence refs from an Attribution in deterministic order."""
    if attribution is None:
        return ()
    refs: list[str] = []
    for finding in attribution.findings:
        refs.extend(finding.evidence_refs)
    for candidate in attribution.ranked_candidates.candidates:
        refs.extend(candidate.support)
        refs.extend(candidate.against)
        for nested_finding in candidate.fields:
            refs.extend(nested_finding.evidence_refs)
        for feature in candidate.features:
            refs.extend(feature.evidence_refs)
    return _clean_refs(refs)


def _format_bool_fact(value: bool | None) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "unknown"


def _build_causal_narrative(
    incident: IncidentView,
    receipts: Sequence[EffectReceipt],
    corrections: Sequence[Correction],
) -> str:
    """Build a concise, strictly factual causal narrative from verified inputs only."""
    parts: list[str] = []

    scope_bits = [f"environment={incident.scope.environment}"]
    if incident.scope.service:
        scope_bits.append(f"service={incident.scope.service}")
    if incident.scope.route:
        scope_bits.append(f"route={incident.scope.route}")
    scope_desc = ", ".join(scope_bits)

    header = (
        f"Incident {incident.incident_id} (run {incident.run_id}; {scope_desc}) "
        f"reached lifecycle {incident.lifecycle.value} at severity {incident.severity.value}."
    )
    if incident.severity_reason.strip():
        header = f"{header} Severity basis: {incident.severity_reason.strip()}."
    parts.append(header)

    attribution = incident.attribution
    if attribution is None:
        parts.append("Attribution: unavailable (no attribution recorded).")
    elif attribution.decision == AttributionDecision.ABSTAINED:
        detail = f"Attribution: abstained ({attribution.reason.strip()})."
        if attribution.alternative and attribution.alternative.strip():
            detail = f"{detail} Alternative: {attribution.alternative.strip()}."
        parts.append(detail)
    else:
        finding_bits: list[str] = []
        for finding in attribution.findings:
            prev_text = finding.previous if finding.previous is not None else "unknown"
            curr_text = finding.current if finding.current is not None else "unknown"
            finding_bits.append(
                f"{finding.entity}.{finding.field} ({prev_text} -> {curr_text}; change={finding.change_ref})"
            )
        if finding_bits:
            findings_summary = "; ".join(finding_bits)
            parts.append(
                f"Attribution ({attribution.decision.value}): {findings_summary}. "
                f"Reason: {attribution.reason.strip()}."
            )
        elif attribution.ranked_candidates.candidates:
            top = attribution.ranked_candidates.candidates[0]
            parts.append(
                f"Attribution ({attribution.decision.value}): top candidate "
                f"{top.entity} ({top.mechanism}). Reason: {attribution.reason.strip()}."
            )
        else:
            parts.append(
                f"Attribution ({attribution.decision.value}): no field findings recorded. "
                f"Reason: {attribution.reason.strip()}."
            )

    if not receipts:
        parts.append("Actions: no verified effect receipts available.")
    else:
        action_bits = [
            f"{receipt.command_id} on {receipt.target} (status={receipt.status.value})"
            for receipt in receipts
        ]
        parts.append(f"Actions: {'; '.join(action_bits)}.")

    verification: Verification | None = incident.verification
    if verification is None:
        parts.append("Verification: not performed (no verification record).")
    else:
        is_fully_passed = (
            verification.disposition == VerificationDisposition.PASS
            and verification.cause_removed is True
            and verification.symptom_resolved is True
        )
        ver_status = (
            "passed"
            if is_fully_passed
            else f"incomplete/not passed (disposition={verification.disposition.value})"
        )
        ver_sentence = (
            f"Verification: {ver_status}; "
            f"cause_removed={_format_bool_fact(verification.cause_removed)}, "
            f"symptom_resolved={_format_bool_fact(verification.symptom_resolved)}."
        )
        if verification.remaining_gap and verification.remaining_gap.strip():
            ver_sentence = f"{ver_sentence} Remaining gap: {verification.remaining_gap.strip()}."
        parts.append(ver_sentence)

    if corrections:
        corr_ids = ", ".join(correction.id for correction in corrections)
        parts.append(f"Human corrections cited: {len(corrections)} ({corr_ids}).")

    return " ".join(parts)


def generate_post_incident_review(
    incident: IncidentView,
    events: Sequence[EventEnvelope],
    *,
    verified_evidence_refs: Iterable[str] | None = None,
    receipts: Sequence[EffectReceipt] = (),
    corrections: Sequence[Correction] = (),
    strict_citations: bool = True,
) -> PostIncidentReview:
    """Generate a strictly grounded PostIncidentReview from verified incident records.

    Guarantees:
    - Verifies every event belongs to `incident.incident_id` and `incident.run_id`,
      ordering timeline events deterministically by `(stream_version, recorded_at, event_id)`.
    - Grounding:
      * When `verified_evidence_refs` is supplied, validates all candidate citations
        (events, receipts, incident attribution, corrections) against that authoritative set.
        If `strict_citations=True`, any unverified citation raises `UngroundedCitationError`.
        If `strict_citations=False`, drops ungrounded refs and appends
        `UNGROUNDED_CITATION_EXCLUDED:<ref>` to `gaps`.
      * When `verified_evidence_refs` is `None`, builds the authoritative set from
        the verified `events` and `receipts`; any unverified citation from attribution
        or corrections is excluded and recorded as `UNGROUNDED_CITATION_EXCLUDED:<ref>`.
    - Preserves `impact`, `budget`, and `verification` verbatim (never coercing `None`).
    """
    verified_events: list[EventEnvelope] = []
    for event in events:
        if event.entity_id != incident.incident_id or event.run_id != incident.run_id:
            raise ValueError(
                f"Event {event.event_id!r} belongs to entity={event.entity_id!r}, "
                f"run_id={event.run_id!r}; expected entity={incident.incident_id!r}, "
                f"run_id={incident.run_id!r}."
            )
        verified_events.append(event)

    verified_events.sort(
        key=lambda ev: (ev.stream_version, ev.recorded_at, ev.event_id)
    )

    seen_event_ids: set[str] = set()
    timeline_event_ids: list[str] = []
    for ev in verified_events:
        if ev.event_id not in seen_event_ids:
            seen_event_ids.add(ev.event_id)
            timeline_event_ids.append(ev.event_id)

    event_and_receipt_refs: list[str] = []
    for ev in verified_events:
        event_and_receipt_refs.extend(ev.evidence_refs)
    for receipt in receipts:
        event_and_receipt_refs.extend(receipt.evidence_refs)

    supplied_verified_set: frozenset[str] | None = (
        frozenset(_clean_refs(verified_evidence_refs))
        if verified_evidence_refs is not None
        else None
    )
    authoritative_refs: frozenset[str] = (
        supplied_verified_set
        if supplied_verified_set is not None
        else frozenset(_clean_refs(event_and_receipt_refs))
    )

    candidate_refs_list: list[str] = []
    candidate_refs_list.extend(event_and_receipt_refs)
    candidate_refs_list.extend(_collect_attribution_refs(incident.attribution))
    for correction in corrections:
        candidate_refs_list.extend(correction.evidence_refs)
    candidate_refs = _clean_refs(candidate_refs_list)

    ungrounded = tuple(
        ref for ref in candidate_refs if ref not in authoritative_refs
    )

    if ungrounded and strict_citations and supplied_verified_set is not None:
        raise UngroundedCitationError(ungrounded)

    grounded_refs = tuple(
        sorted(ref for ref in candidate_refs if ref in authoritative_refs)
    )

    sanitized_receipts = tuple(
        replace(
            receipt,
            evidence_refs=tuple(
                ref
                for ref in _clean_refs(receipt.evidence_refs)
                if ref in authoritative_refs
            ),
        )
        for receipt in receipts
    )
    sanitized_corrections = tuple(
        replace(
            correction,
            evidence_refs=tuple(
                ref
                for ref in _clean_refs(correction.evidence_refs)
                if ref in authoritative_refs
            ),
        )
        for correction in corrections
    )

    gap_list: list[str] = []
    seen_gaps: set[str] = set()

    def _add_gap(code: str) -> None:
        cleaned = code.strip()
        if cleaned and cleaned not in seen_gaps:
            seen_gaps.add(cleaned)
            gap_list.append(cleaned)

    for gap in incident.gaps:
        _add_gap(gap)

    for source in incident.degraded_sources:
        cleaned_source = source.strip()
        if cleaned_source:
            _add_gap(f"DEGRADED_SOURCE:{cleaned_source}")

    if not timeline_event_ids:
        _add_gap("MISSING_TIMELINE_EVENTS")

    if incident.attribution is None:
        _add_gap("MISSING_ATTRIBUTION")
    elif incident.attribution.decision == AttributionDecision.ABSTAINED:
        _add_gap("ATTRIBUTION_ABSTAINED")

    if incident.impact is None:
        _add_gap("MISSING_IMPACT_SUMMARY")

    if incident.budget is None:
        _add_gap("MISSING_ERROR_BUDGET")

    if incident.verification is None:
        _add_gap("MISSING_VERIFICATION")
    else:
        if (
            incident.verification.disposition != VerificationDisposition.PASS
            or incident.verification.cause_removed is not True
            or incident.verification.symptom_resolved is not True
        ):
            _add_gap("VERIFICATION_INCOMPLETE")
        if incident.verification.remaining_gap:
            _add_gap(incident.verification.remaining_gap)

    for ref in ungrounded:
        _add_gap(f"UNGROUNDED_CITATION_EXCLUDED:{ref}")

    narrative = _build_causal_narrative(
        incident=incident,
        receipts=sanitized_receipts,
        corrections=sanitized_corrections,
    )

    return PostIncidentReview(
        incident_id=incident.incident_id,
        run_id=incident.run_id,
        timeline_event_ids=tuple(timeline_event_ids),
        impact=incident.impact,
        budget=incident.budget,
        causal_narrative=narrative,
        gaps=tuple(gap_list),
        actions=sanitized_receipts,
        verification=incident.verification,
        corrections=sanitized_corrections,
        evidence_refs=grounded_refs,
    )


def _format_optional_scalar(value: Any) -> str:
    """Format an optional scalar value, preserving `None` as 'Unknown'."""
    if value is None:
        return "Unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _format_correction_endpoint(endpoint: Mapping[str, Any]) -> str:
    """Render a correction endpoint (`before` or `after`) preferring its `ref`."""
    ref = endpoint.get("ref")
    if isinstance(ref, str) and ref.strip():
        return ref.strip()
    gap = endpoint.get("gap")
    if isinstance(gap, str) and gap.strip():
        return gap.strip()
    if endpoint:
        pairs = ", ".join(f"{key}={endpoint[key]}" for key in sorted(endpoint))
        return f"{{{pairs}}}"
    return "Unknown"


def format_pir_markdown(review: PostIncidentReview) -> str:
    """Render a strictly evidence-grounded Markdown PIR from `PostIncidentReview`.

    Preserves `"Unknown"` for any `None` field (never coercing `None` to `0`)
    and only emits citations present in `review`.
    """
    lines: list[str] = [
        f"# Post-Incident Review: {review.incident_id}",
        "",
        f"- **Incident ID:** `{review.incident_id}`",
        f"- **Run ID:** `{review.run_id}`",
        f"- **Timeline Events:** {len(review.timeline_event_ids)}",
        "",
        "## Causal Narrative",
        "",
        review.causal_narrative.strip() if review.causal_narrative.strip() else "Unknown",
        "",
        "## Customer Impact & Error Budget",
        "",
        "### Customer Impact",
        "",
    ]

    if review.impact is None:
        lines.append("- **Status:** Unknown (no impact summary recorded)")
    else:
        lines.extend(
            [
                f"- **Observed:** {review.impact.observed or 'Unknown'}",
                f"- **Potential:** {review.impact.potential or 'Unknown'}",
                f"- **Users / Failed Requests:** {_format_optional_scalar(review.impact.users_failed_requests)}",
                f"- **Attempts:** {_format_optional_scalar(review.impact.attempts)}",
                f"- **Merchant Count:** {_format_optional_scalar(review.impact.merchant_count)}",
                f"- **Amplification:** {_format_optional_scalar(review.impact.amplification)}",
            ]
        )

    lines.extend(["", "### Error Budget", ""])
    if review.budget is None:
        lines.append("- **Status:** Unknown (no error budget recorded)")
    else:
        lines.extend(
            [
                f"- **Horizon (s):** {_format_optional_scalar(review.budget.horizon_s)}",
                f"- **Basis:** {review.budget.basis.value}",
                f"- **Allowance:** {_format_optional_scalar(review.budget.allowance)}",
                f"- **Spent:** {_format_optional_scalar(review.budget.spent)}",
                f"- **Remaining:** {_format_optional_scalar(review.budget.remaining)}",
            ]
        )

    lines.extend(["", "## Remediation Actions", ""])
    if not review.actions:
        lines.append("No remediation actions recorded.")
    else:
        for action in review.actions:
            refs_text = (
                ", ".join(f"`{ref}`" for ref in action.evidence_refs)
                if action.evidence_refs
                else "none"
            )
            lines.append(
                f"- **`{action.command_id}`** on `{action.target}` "
                f"(status: `{action.status.value}`, effect_key: `{action.effect_key}`, "
                f"applied_at: {_format_optional_scalar(action.applied_at)}, "
                f"provider_ref: {_format_optional_scalar(action.provider_ref)}, "
                f"evidence_refs: {refs_text})"
            )

    lines.extend(["", "## Dual-Verdict Verification", ""])
    if review.verification is None:
        lines.extend(
            [
                "- **Disposition:** Unknown",
                "- **Cause Removed:** Unknown",
                "- **Symptom Resolved:** Unknown",
                "- **Remaining Gap:** Unknown",
            ]
        )
    else:
        remaining_gap = (
            review.verification.remaining_gap.strip()
            if review.verification.remaining_gap and review.verification.remaining_gap.strip()
            else "None"
        )
        lines.extend(
            [
                f"- **Verification ID:** `{review.verification.id}`",
                f"- **Action Ref:** `{review.verification.action_ref}`",
                f"- **Disposition:** `{review.verification.disposition.value}`",
                f"- **Cause Removed:** {_format_optional_scalar(review.verification.cause_removed)}",
                f"- **Symptom Resolved:** {_format_optional_scalar(review.verification.symptom_resolved)}",
                f"- **Coverage:** {_format_optional_scalar(review.verification.coverage)}",
                f"- **Remaining Gap:** {remaining_gap}",
            ]
        )

    lines.extend(["", "## Operator Corrections History", ""])
    if not review.corrections:
        lines.append("No operator corrections recorded.")
    else:
        for index, correction in enumerate(review.corrections, start=1):
            before_label = _format_correction_endpoint(correction.before)
            after_label = _format_correction_endpoint(correction.after)
            supersedes_text = correction.supersedes if correction.supersedes is not None else "None"
            refs_text = (
                ", ".join(f"`{ref}`" for ref in correction.evidence_refs)
                if correction.evidence_refs
                else "none"
            )
            lines.append(
                f"{index}. `{correction.id}`: `{before_label}` -> `{after_label}` | "
                f"reviewer: `{correction.reviewer}` | rationale: {correction.rationale} | "
                f"supersedes: `{supersedes_text}` | evidence_refs: {refs_text}"
            )

    lines.extend(["", "## Open Gaps", ""])
    if not review.gaps:
        lines.append("No open gaps recorded.")
    else:
        for gap in review.gaps:
            lines.append(f"- `{gap}`")

    lines.extend(["", "## Verified Evidence References", ""])
    if not review.evidence_refs:
        lines.append("No verified evidence references recorded.")
    else:
        for ref in review.evidence_refs:
            lines.append(f"- `{ref}`")

    return "\n".join(lines) + "\n"
