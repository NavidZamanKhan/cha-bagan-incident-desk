"""Evidence checks, precedence, and held-out label accounting for R14."""

from dataclasses import asdict, replace

from backend.application.learning import LearningService, _cause_key, select_review
from backend.contracts import (
    Actor, ActorRole, Attribution, AttributionDecision, CandidateSet, Contradiction,
    Correction, DataQuality, EventEnvelope, EventType, EvidenceBundle, EvidenceGap,
    EvidenceJoin, EvidenceKind, EvidenceRef, FieldFinding, JoinMethod, Precedents,
    RunContext, Scope, TimeWindow,
)


WINDOW = TimeWindow("2026-12-03T00:00:00Z", "2026-12-03T00:05:00Z")
SCOPE = Scope("fixture-replay", "payments-api", "/payments")
CONTEXT = RunContext("later", SCOPE, WINDOW.end, "v1", "fixture-corrected", "test")


def example_bundle():
    span = EvidenceRef("later-span", CONTEXT.run_id, EvidenceKind.SPAN, "payments-api",
                       "trace/span", "a" * 64, CONTEXT.adapter_profile, DataQuality.PARTIAL)
    log = replace(span, id="later-log", kind=EvidenceKind.LOG, source_ref="logs/line")
    return EvidenceBundle("bundle", CONTEXT.run_id, WINDOW, evidence=(span, log), missing=(
        EvidenceGap("SPAN_TIMING_UNMEASURED", "trace", "Missing timing", False, (span.id,)),
        EvidenceGap("TRACE_NOT_FOUND", "trace", "Missing trace", False, (log.id,)),
    ))


def learned_correction():
    return Correction("prior", SCOPE, {"gap": "SPAN_TIMING_UNMEASURED"},
                      {"gap": "TRACE_NOT_FOUND"}, ("earlier-log",), "reviewer",
                      "Prioritize the trace that distinguishes the mechanism.",
                      "env=fixture-replay|service=payments-api|route=/payments|mechanism=evidence review",
                      1, "2026-12-05T00:00:00Z")


def test_current_evidence_and_scope_control_reuse():
    bundle = example_bundle()
    correction = learned_correction()
    precedents = Precedents((correction,))
    chosen = select_review(bundle, CONTEXT, precedents, bundle_event_id="later-event")
    assert chosen["correction_ref"] == correction.id
    assert chosen["selected_ref"] == "later-event:TRACE_NOT_FOUND"
    assert chosen["options"][1]["evidence_refs"] == ["later-log"]

    contrary = Contradiction("conflict", "Trace alignment disputed", ("later-log",), "Conflicting observation")
    other_scope = replace(CONTEXT, scope=replace(SCOPE, service="other-service"))
    less_specific = replace(CONTEXT, scope=replace(SCOPE, route=None))
    cases = (
        (replace(bundle, contradictions=(contrary,)), CONTEXT, precedents),
        (bundle, other_scope, precedents),
        (bundle, less_specific, precedents),
        (replace(bundle, missing=bundle.missing[:1]), CONTEXT, precedents),
        (bundle, CONTEXT, Precedents((correction, replace(
            correction, id="superseding", after={"gap": "SPAN_TIMING_UNMEASURED"},
            version=2, supersedes=correction.id,
        )))),
    )
    for evidence, context, corrections in cases:
        decision = select_review(evidence, context, corrections, bundle_event_id="later-event")
        assert decision["selected_ref"] == decision["baseline_ref"]
        assert decision["correction_ref"] is None


def test_dangling_join_and_cross_run_evidence_never_score_as_valid():
    bundle = example_bundle()
    bad_join = EvidenceJoin("later-log", "absent-span", JoinMethod.EXACT, ("trace_id",), "test")
    partial = replace(bundle, joins=(bad_join,), evidence=(replace(bundle.evidence[0], run_id="old"),
                                                          bundle.evidence[1]))
    review = select_review(partial, CONTEXT, Precedents(), bundle_event_id="later-event")
    assert review["evidence_path_valid"] is False
    assert len(review["evidence_path_errors"]) == 2
    assert review["options"] == []
    unknown = select_review(EvidenceBundle("empty", CONTEXT.run_id, WINDOW), CONTEXT,
                            Precedents(), bundle_event_id="later-event")
    assert unknown["evidence_path_valid"] is None


def test_evaluation_excludes_training_repeats_and_missing_decisions():
    finding = FieldFinding("mesh", "pool", "3", "1", "commit", ())
    proposed = Attribution("a", AttributionDecision.PROPOSED, CandidateSet((), "v1", "test"),
                           (finding,), "Observed revision")
    abstained = replace(proposed, decision=AttributionDecision.ABSTAINED, findings=())
    streams = {}

    def add(run, digest, *, dataset=None, decision=proposed, correction=False, reused=False):
        actor = Actor("pipeline", ActorRole.SYSTEM)
        event = EventEnvelope(run, run, 1, EventType.INCIDENT_DETECTED, 1,
                              WINDOW.start, WINDOW.start, actor, run, run, run,
                              {"run": {"source_hash": digest, "dataset_ref": dataset or digest}})
        items = [event]
        if decision is not None:
            items.append(replace(event, event_type=EventType.CAUSE_DECLINED, payload={
                "source": "integrated", "attribution": asdict(decision),
            }))
        if correction:
            items.append(replace(event, event_type=EventType.ATTRIBUTION_CORRECTED, payload={
                "learning_only": True, "correction": asdict(learned_correction()),
            }))
        if reused:
            items.append(replace(event, event_type=EventType.EVIDENCE_LINKED, payload={
                "source": "integrated", "learning_review": {"correction_ref": "prior", "evidence_path_valid": True},
            }))
        streams[run] = tuple(items)

    add("01", "trained", correction=True)
    add("02", "new-hash", dataset="trained")
    add("03", "learned", reused=True)
    add("04", "correct")
    add("05", "correct")
    add("06", "false-positive")
    add("07", "right-abstention", decision=abstained)
    add("08", "wrong-abstention", decision=abstained)
    add("09", "unavailable", decision=None)
    expected = {"cause_key": _cause_key((finding,)), "should_abstain": False}
    labels = {key: expected for key in ("trained", "new-hash", "learned", "correct",
                                       "wrong-abstention", "unavailable")}
    labels.update({"false-positive": {"should_abstain": True},
                   "right-abstention": {"should_abstain": True}})

    class Store:
        read = staticmethod(streams.__getitem__)

    metrics = LearningService(Store(), lambda: tuple(rows[0] for rows in streams.values())).evaluation(labels)
    assert metrics["labelled_runs_excluded_by_learning"] == 3
    assert metrics["attribution_precision_denominator"] == 2
    assert metrics["attribution_hits"] == 1
    assert metrics["attribution_precision"] == 0.5
    assert metrics["correct_abstentions"] == 1
    assert metrics["labelled_abstentions"] == 2
    assert metrics["expected_abstentions"] == 2
    assert metrics["correct_abstention_rate"] == metrics["abstention_recall"] == 0.5
    assert metrics["unlabelled_runs"] == 5
