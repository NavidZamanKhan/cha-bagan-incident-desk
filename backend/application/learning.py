"""Read models and append-only operator corrections for R14."""

from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from uuid import uuid4

from pydantic import TypeAdapter

from backend.application.intake import project_incident
from backend.contracts import (
    Actor, Attribution, AttributionDecision, AuditStore, CommandReservation, Correction, DataQuality,
    EffectReceipt, EventEnvelope, EventType, EvidenceBundle, IdempotencyConflictError,
    PostIncidentReview, Precedents, RunContext, Scope, StaleVersionError, SystemClock,
    canonical_payload_digest,
)
from backend.intelligence.agent.learning import (
    LabelledRunOutcome, build_feature_signature, check_evidence_path, compute_calibration,
    match_precedents,
)
from backend.intelligence.agent.pir import generate_post_incident_review


_CORRECTION = TypeAdapter(Correction)
_ATTRIBUTION = TypeAdapter(Attribution)
_RECEIPT = TypeAdapter(EffectReceipt)
_QUESTIONS = {
    "SPAN_TIMING_UNMEASURED": "Can you provide measured span timestamps for the affected trace?",
    "TRACE_NOT_FOUND": "Can you retrieve the missing trace linked to the affected request log?",
    "METRIC_PARTIAL_COVERAGE": "Can you verify metric coverage over the affected window?",
    "CHANGE_FIELD_DELTA_INCOMPLETE": "Can you verify the before and after values of the changed field?",
}


def _corrections(events: tuple[EventEnvelope, ...]) -> tuple[Correction, ...]:
    return tuple(
        _CORRECTION.validate_python(event.payload["correction"])
        for event in events if event.event_type is EventType.ATTRIBUTION_CORRECTED
        and event.payload.get("learning_only") is True
    )


def latest_review(events: tuple[EventEnvelope, ...]) -> dict | None:
    return next((event.payload["learning_review"] for event in reversed(events)
                 if event.event_type is EventType.EVIDENCE_LINKED
                 and event.payload.get("source") == "integrated"
                 and "learning_review" in event.payload), None)


def _attribution(events: tuple[EventEnvelope, ...]) -> Attribution | None:
    for event in reversed(events):
        if (event.event_type in (EventType.CAUSE_ATTRIBUTED, EventType.CAUSE_DECLINED)
                and event.payload.get("source") == "integrated"
                and "attribution" in event.payload):
            return _ATTRIBUTION.validate_python(event.payload["attribution"])
    return None


class InvalidCorrection(ValueError):
    """The correction does not match an evaluated review option."""


def record_correction(
    store: AuditStore, incident_id: str, actor: Actor, expected_version: int, key: str,
    before_ref: str, after_ref: str, rationale: str, evidence_refs: tuple[str, ...],
    supersedes: str | None,
) -> Correction:
    scope_key = f"learning-correction:{incident_id}"
    digest = canonical_payload_digest({
        "actor": actor.subject, "version": expected_version, "before_ref": before_ref,
        "after_ref": after_ref, "rationale": rationale, "evidence_refs": sorted(evidence_refs),
        "supersedes": supersedes,
    })
    previous = store.lookup_command(scope_key, key)
    if previous is not None:
        if previous.payload_digest != digest:
            raise IdempotencyConflictError("Correction key already belongs to a different request")
        return _CORRECTION.validate_python(previous.outcome_payload["correction"])

    events = store.read(incident_id)
    if not events:
        raise LookupError(incident_id)
    if events[-1].stream_version != expected_version:
        raise StaleVersionError("Incident changed before correction")
    review = latest_review(events)
    if review is None or review["contradictory_evidence"]:
        raise InvalidCorrection("The source review is missing, contradicted, or no longer selected")
    options = {option["ref"]: option for option in review["options"]}
    existing = _corrections(events)
    current_ref = existing[-1].after["ref"] if existing else review["selected_ref"]
    if current_ref != before_ref:
        raise InvalidCorrection("Before reference must match the current review decision")
    before, after = options.get(before_ref), options.get(after_ref)
    refs = tuple(sorted(set(evidence_refs)))
    if (before is None or after is None or before_ref == after_ref or not refs
            or not set(refs).issubset(after["evidence_refs"])):
        raise InvalidCorrection("Choose a different review option and cite its source-run evidence")

    if existing:
        if supersedes != existing[-1].id:
            raise InvalidCorrection("Supersede the current correction explicitly")
    elif supersedes is not None:
        raise InvalidCorrection("Superseded correction must belong to this incident")
    scope = Scope(**review["scope"])
    now = SystemClock().now_utc()
    correction = Correction(
        id=f"corr-{uuid4()}", scope=scope, before=before, after=after,
        evidence_refs=refs, reviewer=actor.subject, rationale=rationale,
        feature_signature=build_feature_signature(scope, "evidence review"),
        version=expected_version + 1, valid_from=now, supersedes=supersedes,
    )
    payload = {"learning_only": True, "correction": asdict(correction)}
    event = EventEnvelope(correction.id, incident_id, expected_version + 1,
                          EventType.ATTRIBUTION_CORRECTED, 1, now, now, actor,
                          incident_id, events[0].correlation_id, events[0].run_id,
                          payload, refs, review["bundle_event_id"])
    reservation = CommandReservation(scope_key, key, digest, correction.id, "applied", payload)
    receipt = store.commit(incident_id, expected_version, (event,), (reservation,))
    if event.event_id not in receipt.committed_event_ids:
        replay = store.lookup_command(scope_key, key)
        return _CORRECTION.validate_python(replay.outcome_payload["correction"])
    return correction


def select_review(
    bundle: EvidenceBundle, context: RunContext, precedents: Precedents, *,
    bundle_event_id: str,
) -> dict:
    errors = check_evidence_path(bundle)
    if bundle.run_id != context.run_id:
        errors += ("CORRELATION_RUN_MISMATCH",)
    options = []
    usable_refs = {item.id for item in bundle.evidence
                   if item.quality in (DataQuality.MEASURED, DataQuality.PARTIAL)}
    for code, question in _QUESTIONS.items():
        refs = sorted({ref for gap in bundle.missing if gap.code == code
                       for ref in gap.related_refs if ref in usable_refs})
        if refs and not errors:
            options.append({"ref": f"{bundle_event_id}:{code}", "gap": code,
                            "question": question, "evidence_refs": refs})
    default = options[0] if options else None
    selected = default
    used = None
    if options and context.scope.service and context.scope.route and not bundle.contradictions:
        signature = build_feature_signature(context.scope, "evidence review")
        current = {option["gap"]: option for option in options}
        matches = match_precedents(precedents, context.scope, signature, limit=len(precedents.corrections))
        for match in sorted(matches, key=lambda item: datetime.fromisoformat(item.correction.valid_from),
                            reverse=True):
            # Missing scope dimensions cannot act as wildcards for runtime reuse.
            if not match.signature_exact or match.correction.scope != context.scope:
                continue
            preferred = current.get(match.correction.after.get("gap"))
            if preferred is not None:
                selected = preferred
                if selected != default:
                    used = match.correction.id
                break
    return {
        "bundle_event_id": bundle_event_id, "scope": asdict(context.scope),
        "options": options, "baseline_ref": default["ref"] if default else None,
        "selected_ref": selected["ref"] if selected else None,
        "correction_ref": used, "contradictory_evidence": bool(bundle.contradictions),
        "evidence_path_valid": None if not bundle.evidence and not errors else not errors,
        "evidence_path_errors": list(errors),
    }


class LearningService:
    def __init__(self, store: AuditStore, list_intakes: Callable[[], tuple[EventEnvelope, ...]],
                 held_out: frozenset[str] = frozenset()):
        self.store = store
        self.list_intakes = list_intakes
        self.held_out = held_out

    def precedents(self, current: EventEnvelope, scope: Scope) -> Precedents:
        if current.payload["run"]["source_hash"] in self.held_out:
            return Precedents()
        cutoff = datetime.fromisoformat(current.recorded_at)
        corrections = []
        for intake in self.list_intakes():
            if (intake.run_id == current.run_id or intake.payload.get("service") != scope.service
                    or datetime.fromisoformat(intake.recorded_at) >= cutoff
                    or intake.payload["run"]["adapter_profile"] != current.payload["run"]["adapter_profile"]):
                continue
            corrections.extend(item for item in _corrections(self.store.read(intake.stream_id))
                               if datetime.fromisoformat(item.valid_from) < cutoff and item.scope == scope)
        version = canonical_payload_digest({"corrections": sorted(item.id for item in corrections)})
        return Precedents(tuple(corrections), version)

    def review(self, incident_id: str) -> PostIncidentReview:
        events = self.store.read(incident_id)
        if not events:
            raise LookupError(incident_id)
        incident = project_incident(events)
        verified = {ref for event in events if event.event_type is EventType.INCIDENT_DETECTED
                    or (event.event_type is EventType.EVIDENCE_LINKED
                        and event.payload.get("learning_review", {}).get("evidence_path_valid") is True)
                    for ref in event.evidence_refs}
        receipts = tuple(_RECEIPT.validate_python(event.payload["receipt"]) for event in events
                         if event.event_type is EventType.ACTION_EXECUTED and "receipt" in event.payload)
        return generate_post_incident_review(
            replace(incident, attribution=_attribution(events)), events,
            verified_evidence_refs=verified, receipts=receipts,
            corrections=_corrections(events), strict_citations=False,
        )

    def evaluation(self, labels: dict[str, dict]) -> dict:
        runs = [(intake, self.store.read(intake.stream_id)) for intake in self.list_intakes()]
        trained = [intake.payload["run"] for intake, events in runs if _corrections(events)]
        training_hashes = {run["source_hash"] for run in trained}
        training_datasets = {run["dataset_ref"] for run in trained}
        scored_hashes: set[str] = set()
        outcomes = []
        excluded_by_learning = 0
        for intake, events in sorted(runs, key=lambda pair: (pair[0].recorded_at, pair[0].run_id)):
            digest = intake.payload["run"]["source_hash"]
            review = latest_review(events)
            decision = _attribution(events)
            label = labels.get(digest)
            if (digest in training_hashes or intake.payload["run"]["dataset_ref"] in training_datasets
                    or (review and review["correction_ref"])):
                excluded_by_learning += int(label is not None)
                label = None
            if decision is None or digest in scored_hashes:
                label = None
            if label is not None:
                scored_hashes.add(digest)
            predicted = None
            if decision is not None and decision.decision is not AttributionDecision.ABSTAINED:
                if decision.findings:
                    predicted = _cause_key(decision.findings)
                elif decision.ranked_candidates.candidates:
                    predicted = _cause_key(decision.ranked_candidates.candidates[:1])
            outcomes.append(LabelledRunOutcome(
                run_id=intake.run_id, predicted_page=None, actual_page=None,
                predicted_cause=predicted, actual_cause=label.get("cause_key") if label else None,
                should_abstain=label.get("should_abstain") if label else None,
                abstained=decision is not None and decision.decision is AttributionDecision.ABSTAINED,
                evidence_grounded=review["evidence_path_valid"] if review else None,
            ))
        metrics = asdict(compute_calibration(outcomes))
        return {**metrics, "evidence_path_checks": metrics["grounded_checks"],
                "valid_evidence_paths": metrics["grounded_passes"],
                "evidence_path_validity": metrics["grounded_rate"],
                "evidence_path_unknown_runs": len(outcomes) - metrics["grounded_checks"],
                "labelled_runs_excluded_by_learning": excluded_by_learning}


def _cause_key(findings) -> str:
    """Canonical comparison key for the diagnosed object/field/value tuple or set."""
    parts = [(item.entity, item.field, item.previous, item.current, item.change_ref) for item in findings]
    return canonical_payload_digest({"findings": sorted(parts, key=str)})
