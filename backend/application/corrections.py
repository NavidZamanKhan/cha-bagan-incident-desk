"""Validate persisted R14 corrections and reconstruct their read models."""

from backend.contracts import (
    Attribution,
    AttributionDecision,
    CandidateSet,
    CauseCandidate,
    Correction,
    EventEnvelope,
    EventType,
    Scope,
)
from backend.intelligence.agent.learning import build_feature_signature


def proposal_before(event: EventEnvelope, run_id: str) -> dict | None:
    """Only a recorded attribution proposal in this run can be corrected."""
    if event.event_type is not EventType.CAUSE_ATTRIBUTED or event.run_id != run_id:
        return None
    payload = event.payload
    if payload.get("simulated") or not payload.get("provisional_proposal"):
        return None
    entity, mechanism = payload.get("entity"), payload.get("mechanism")
    field = payload.get("field")
    if (not isinstance(entity, str) or not entity.strip()
            or not isinstance(mechanism, str) or not mechanism.strip()
            or (field is not None and (not isinstance(field, str) or not field.strip()))):
        return None
    return {"proposal_ref": event.event_id, "entity": entity.strip(),
            "mechanism": mechanism.strip(), "field": field.strip() if field else None}


def corrected_fields(value: object) -> dict | None:
    if not isinstance(value, dict) or set(value) - {"entity", "mechanism", "field"}:
        return None
    entity, mechanism, field = value.get("entity"), value.get("mechanism"), value.get("field")
    if (not isinstance(entity, str) or not entity.strip()
            or not isinstance(mechanism, str) or not mechanism.strip()
            or (field is not None and (not isinstance(field, str) or not field.strip()))):
        return None
    return {"entity": entity.strip(), "mechanism": mechanism.strip(),
            "field": field.strip() if field else None}


def signature(scope: Scope, after: dict) -> str:
    return build_feature_signature(scope, after["mechanism"], after["field"])


def correction_from_event(event: EventEnvelope) -> Correction:
    """Map a complete persisted correction; reject legacy decision-only events."""
    if event.event_type is not EventType.ATTRIBUTION_CORRECTED:
        raise ValueError("Not a correction event")
    value = event.payload
    before, after = value.get("before"), corrected_fields(value.get("after"))
    if (not isinstance(before, dict) or after is None
            or not isinstance(value.get("proposal_ref"), str)
            or before.get("proposal_ref") != value["proposal_ref"]
            or not isinstance(value.get("scope"), dict)
            or not isinstance(value.get("id"), str)
            or not isinstance(value.get("reviewer"), str)
            or value["reviewer"] != event.actor.subject
            or tuple(value.get("evidence_refs") or ()) != event.evidence_refs
            or not isinstance(value.get("rationale"), str) or not value["rationale"].strip()
            or not isinstance(value.get("valid_from"), str)):
        raise ValueError("Incomplete persisted correction")
    scope = Scope(**value["scope"])
    if value.get("feature_signature") != signature(scope, after):
        raise ValueError("Invalid persisted correction signature")
    return Correction(
        id=value["id"], scope=scope, before=before, after=after,
        evidence_refs=event.evidence_refs, reviewer=value["reviewer"],
        rationale=value["rationale"], feature_signature=value["feature_signature"],
        version=event.stream_version, valid_from=value["valid_from"],
        supersedes=value.get("supersedes"),
    )


def attribution_from_correction(correction: Correction) -> Attribution:
    after = correction.after
    candidate = CauseCandidate(
        id=correction.id, mechanism=after["mechanism"], entity=after["entity"],
        field=after["field"], support=correction.evidence_refs,
    )
    return Attribution(
        id=correction.id, decision=AttributionDecision.CONFIRMED,
        ranked_candidates=CandidateSet((candidate,), "human-correction", "operator review"),
        findings=(), reason=correction.rationale, reviewer=correction.reviewer,
        correction_ref=correction.id,
    )
