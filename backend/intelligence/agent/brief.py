"""Deterministic, read-only incident brief builder (pure stdlib + backend.contracts)."""

from __future__ import annotations

from typing import Any

from backend.contracts import (
    AttributionDecision,
    AutonomyLevel,
    EventEnvelope,
    EventType,
    HumanDecisionState,
    IncidentView,
    LifecycleState,
)


def _dedupe_refs(candidates: list[str] | tuple[str, ...]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for ref in candidates:
        if isinstance(ref, str) and ref and ref not in seen:
            seen.add(ref)
            ordered.append(ref)
    return ordered


def _collect_verified_evidence_refs(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
) -> list[str]:
    collected: list[str] = []
    collected.extend(incident.sli_refs)
    for event in events:
        collected.extend(event.evidence_refs)
        payload_refs = event.payload.get("evidence_refs")
        if isinstance(payload_refs, (list, tuple)):
            for ref in payload_refs:
                if isinstance(ref, str):
                    collected.append(ref)

    if incident.attribution is not None:
        for finding in incident.attribution.findings:
            collected.extend(finding.evidence_refs)
        for cand in incident.attribution.ranked_candidates.candidates:
            collected.extend(cand.support)
            collected.extend(cand.against)
            if cand.change_ref:
                collected.append(cand.change_ref)
            for finding in cand.fields:
                collected.extend(finding.evidence_refs)
            for feat in cand.features:
                collected.extend(feat.evidence_refs)

    for plan in incident.plans:
        for action in plan.actions:
            collected.extend(action.evidence_refs)

    return _dedupe_refs(collected)


def _extract_latest_impact(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
) -> dict[str, Any] | None:
    if incident.impact is not None:
        return {
            "observed": incident.impact.observed,
            "potential": incident.impact.potential,
            "users_failed_requests": incident.impact.users_failed_requests,
            "attempts": incident.impact.attempts,
            "merchant_count": incident.impact.merchant_count,
            "amplification": incident.impact.amplification,
        }
    for event in reversed(events):
        if event.event_type is EventType.SEVERITY_CHANGED:
            imp = event.payload.get("impact")
            if isinstance(imp, dict):
                return dict(imp)
    return None


def _extract_latest_agent_observation(
    events: tuple[EventEnvelope, ...],
) -> tuple[str, tuple[str, ...]] | None:
    for event in reversed(events):
        if event.event_type is EventType.AGENT_STEP_RECORDED:
            summary = event.payload.get("reasoning_summary")
            if isinstance(summary, str) and summary.strip():
                raw_refs = event.payload.get("evidence_refs")
                refs: list[str] = []
                if isinstance(raw_refs, (list, tuple)):
                    refs.extend(r for r in raw_refs if isinstance(r, str) and r)
                refs.extend(r for r in event.evidence_refs if r)
                return summary.strip(), tuple(_dedupe_refs(refs))
    return None


def _extract_control_state(events: tuple[EventEnvelope, ...]) -> tuple[bool, AutonomyLevel | None]:
    for event in reversed(events):
        if event.event_type is EventType.CONTROL_CHANGED:
            kill_enabled = bool(event.payload.get("kill_switch_enabled", False))
            raw_level = event.payload.get("autonomy_level")
            level: AutonomyLevel | None = None
            if isinstance(raw_level, str):
                try:
                    level = AutonomyLevel(raw_level)
                except ValueError:
                    level = None
            return kill_enabled, level
    return False, None


def _format_sli_problem_clause(sli_summary: dict[str, Any] | None) -> tuple[str, bool]:
    """Return (plain-English SLI clause, missing_long_burn_window)."""
    if sli_summary is None:
        return "SLI is unmeasured.", False

    good = sli_summary.get("good")
    bad = sli_summary.get("bad")
    total = sli_summary.get("total")
    parts: list[str] = []
    if bad is not None and total is not None:
        if good is not None:
            parts.append(f"Measured SLI: {bad}/{total} bad requests ({good} good)")
        else:
            parts.append(f"Measured SLI: {bad}/{total} bad requests")
    else:
        parts.append("Measured SLI counts are partial or unmeasured")

    tiers = sli_summary.get("tiers") or ()
    missing_burn_long = False
    if isinstance(tiers, (list, tuple)) and tiers:
        top_tier = tiers[0]
        if isinstance(top_tier, dict):
            burn_short = top_tier.get("burn_short")
            threshold = top_tier.get("threshold")
            tier_name = top_tier.get("tier_name")
            burn_long = top_tier.get("burn_long")
            if burn_long is None:
                missing_burn_long = True
            if burn_short is not None and threshold is not None:
                label = f"tier {tier_name} " if tier_name else ""
                parts.append(f"{label}short burn {burn_short}x vs threshold {threshold}x")
            elif threshold is not None:
                parts.append(f"burn threshold {threshold}x (short burn unmeasured)")

    exclusions = sli_summary.get("exclusions") or ()
    if isinstance(exclusions, (list, tuple)) and exclusions:
        parts.append(f"{len(exclusions)} exclusion(s) applied")

    return "; ".join(parts) + ".", missing_burn_long


def _format_impact_summary(impact: dict[str, Any] | None) -> str:
    if impact is None:
        return "Impact metrics not yet measured"

    observed = str(impact.get("observed") or "").strip()
    potential = str(impact.get("potential") or "").strip()
    amplification = impact.get("amplification")
    failed = impact.get("users_failed_requests")
    attempts = impact.get("attempts")
    merchants = impact.get("merchant_count")

    pieces: list[str] = []
    if observed:
        pieces.append(f"Observed: {observed}")
    if potential:
        pieces.append(f"Potential: {potential}")
    if failed is not None:
        pieces.append(f"failed requests={failed}")
    if attempts is not None:
        pieces.append(f"attempts={attempts}")
    if merchants is not None:
        pieces.append(f"merchants={merchants}")
    if amplification is not None:
        pieces.append(f"amplification={amplification}x")

    return "; ".join(pieces) if pieces else "Impact metrics not yet measured"


def _format_cause(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
) -> str:
    if incident.attribution is not None:
        attr = incident.attribution
        status_label = (
            "Confirmed"
            if attr.decision is AttributionDecision.CONFIRMED
            else ("Proposed" if attr.decision is AttributionDecision.PROPOSED else "Abstained")
        )
        top = attr.ranked_candidates.candidates[0] if attr.ranked_candidates.candidates else None
        if top is not None:
            delta = ""
            if top.field and (top.previous is not None or top.current is not None):
                delta = f" ({top.field}: {top.previous} -> {top.current})"
            return f"{status_label} cause: {top.entity} via {top.mechanism}{delta}. {attr.reason}"
        return f"{status_label} attribution: {attr.reason}"

    agent_obs = _extract_latest_agent_observation(events)
    if agent_obs is not None:
        summary, refs = agent_obs
        ref_note = f" [evidence: {', '.join(refs)}]" if refs else ""
        return f"Unconfirmed agent observation (ATTRIBUTOR_UNAVAILABLE): {summary}{ref_note}"

    return "Root cause not yet attributed (ATTRIBUTOR_UNAVAILABLE)"


def _extract_learning_question(learning_review: dict[str, Any] | None) -> str | None:
    if not isinstance(learning_review, dict):
        return None
    options = learning_review.get("options")
    selected_ref = learning_review.get("selected_ref")
    if isinstance(options, (list, tuple)) and options:
        chosen = None
        if selected_ref:
            for opt in options:
                if isinstance(opt, dict) and opt.get("ref") == selected_ref:
                    chosen = opt
                    break
        if chosen is None and isinstance(options[0], dict):
            chosen = options[0]
        if isinstance(chosen, dict):
            q = chosen.get("question")
            if isinstance(q, str) and q.strip():
                gap = chosen.get("gap")
                return f"{gap}: {q.strip()}" if gap else q.strip()
    open_qs = learning_review.get("open_questions")
    if isinstance(open_qs, (list, tuple)) and open_qs:
        first = open_qs[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
    q = learning_review.get("question")
    if isinstance(q, str) and q.strip():
        return q.strip()
    return None


def _build_next_action(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
) -> str:
    kill_active, autonomy_level = _extract_control_state(events)
    if kill_active or autonomy_level is AutonomyLevel.L0:
        return (
            "Kill switch / L0 observe-only mode is active: keep remediation blocked, "
            "review verified evidence with an SRE Lead, and require explicit authorization "
            "and approval before any state-changing action."
        )
    if incident.lifecycle is LifecycleState.AWAITING_APPROVAL or (
        incident.plans and incident.decision is HumanDecisionState.PENDING
    ):
        return (
            "Review the proposed recovery plan with an authorized human approver, "
            "confirm approval state, and require dual-verdict verification after execution."
        )
    if incident.lifecycle is LifecycleState.VERIFYING or (
        incident.verification is not None and incident.lifecycle is not LifecycleState.RESOLVED
    ):
        return (
            "Complete dual-verdict post-action verification (SLI recovery and safety checks) "
            "before marking the incident resolved."
        )
    if incident.lifecycle is LifecycleState.RESOLVED:
        return "Incident is resolved; complete post-incident review and learning follow-ups."
    if incident.attribution is None:
        return (
            "Continue read-only evidence collection to resolve ATTRIBUTOR_UNAVAILABLE "
            "and confirm root cause before proposing a recovery plan for human approval."
        )
    return (
        "Propose a reversible, evidence-grounded recovery plan for human approval "
        "followed by dual-verdict verification."
    )


def build_incident_brief(
    incident: IncidentView,
    events: tuple[EventEnvelope, ...],
    *,
    provenance: str,
    sli_summary: dict[str, Any] | None = None,
    learning_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, read-only plain-English command-center brief."""
    scope_parts = [incident.scope.environment]
    if incident.scope.service:
        scope_parts.append(f"service={incident.scope.service}")
    if incident.scope.route:
        scope_parts.append(f"route={incident.scope.route}")
    scope_label = ", ".join(scope_parts)

    sli_clause, missing_burn_long = _format_sli_problem_clause(sli_summary)
    problem = (
        f"{incident.severity.value} incident in {scope_label} "
        f"(lifecycle={incident.lifecycle.value}). {sli_clause}"
    )

    impact_dict = _extract_latest_impact(incident, events)
    impact = _format_impact_summary(impact_dict)
    cause = _format_cause(incident, events)

    uncertainty: list[str] = []
    if incident.attribution is None:
        uncertainty.append("ATTRIBUTOR_UNAVAILABLE: root cause attribution is not yet confirmed.")
    for gap in incident.gaps:
        entry = f"Gap: {gap}"
        if entry not in uncertainty:
            uncertainty.append(entry)
    for src in incident.degraded_sources:
        entry = f"Degraded source: {src}"
        if entry not in uncertainty:
            uncertainty.append(entry)
    if sli_summary is None:
        uncertainty.append("SLI_UNMEASURED: no measured SLI evaluation is available.")
    elif missing_burn_long:
        uncertainty.append("Missing long burn window (burn_long is None).")

    top_question = _extract_learning_question(learning_review)
    if top_question:
        uncertainty.append(f"Learning review open question: {top_question}")

    return {
        "incident_id": incident.incident_id,
        "run_id": incident.run_id,
        "provenance": provenance,
        "generated_by": "deterministic",
        "as_of": incident.as_of,
        "version": incident.version,
        "problem": problem,
        "impact": impact,
        "cause": cause,
        "uncertainty": uncertainty,
        "next_action": _build_next_action(incident, events),
        "evidence_refs": _collect_verified_evidence_refs(incident, events),
    }
