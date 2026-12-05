"""Trusted command gate; deterministic safety policy is injected, never recreated here."""

from collections.abc import Callable
from dataclasses import asdict
from uuid import uuid4

from backend.adapters.persistence.authorization import MemoryAuthorization, PostgresAuthorization
from backend.application.corrections import corrected_fields, proposal_before, signature
from backend.application.learning import record_correction
from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    AutonomyLevel,
    CommandRequest,
    Correction,
    EvaluateGuardsFn,
    EventType,
    GuardEntry,
    GuardOutcome,
    GuardTrace,
    IncidentView,
    Outcome,
    PlannedAction,
    ReceiptStatus,
    SafetySnapshot,
    Scope,
)

_HUMAN = {ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD, ActorRole.MESH_OWNER,
          ActorRole.SERVICE_OWNER}
_SRE = {ActorRole.SRE_ON_CALL, ActorRole.SRE_LEAD}
_AGENT_SAFE_COMMANDS = frozenset({
    "propose_attribution",
    "propose_plan",
    "ask_operator",
    "record_agent_step",
})


class PlatformIncidentCommand:
    """Sole Step 8 mutation entry; no external remediation provider is held."""

    def __init__(
        self, store: AuditStore, ledger: PostgresAuthorization | MemoryAuthorization,
        trusted_subjects: frozenset[str],
        evaluate_guards: EvaluateGuardsFn | None = None,
        snapshot_provider: Callable[[CommandRequest, Actor], SafetySnapshot | None] | None = None,
        action_provider: Callable[[CommandRequest], PlannedAction | None] | None = None,
        authoritative_guard: bool = False,
        max_actions_per_hour: int = 0,
        may_access_scope: Callable[[Actor, Scope], bool] | None = None,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.trusted_subjects = trusted_subjects
        self.evaluate_guards = evaluate_guards
        self.snapshot_provider = snapshot_provider
        self.action_provider = action_provider
        self.authoritative_guard = authoritative_guard
        self.max_actions_per_hour = max_actions_per_hour
        self.may_access_scope = may_access_scope or (lambda actor, _scope: actor.role in _SRE)

    def incident(self, incident_id: str) -> IncidentView | None:
        return self.store.load_projection(incident_id)

    def correct_review(
        self, incident_id: str, actor: Actor, expected_version: int, idempotency_key: str,
        *, before_ref: str, after_ref: str, rationale: str, evidence_refs: tuple[str, ...],
        supersedes: str | None,
    ) -> Correction:
        if actor.subject not in self.trusted_subjects or actor.role not in _SRE:
            raise PermissionError("Trusted SRE role required for learning corrections")
        if expected_version < 1 or not idempotency_key.strip() or not rationale.strip():
            raise ValueError("A current version, idempotency key and rationale are required")
        return record_correction(
            self.store, incident_id, actor, expected_version, idempotency_key, before_ref, after_ref,
            rationale, evidence_refs, supersedes,
        )

    def handle(
        self, command: CommandRequest, actor: Actor,
        expected_version: int | None, idempotency_key: str,
    ) -> Outcome:
        if not isinstance(actor, Actor) or actor.subject not in self.trusted_subjects:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="FORBIDDEN", detail="Trusted session actor required")
        kind = command.command_type
        if kind in _AGENT_SAFE_COMMANDS:
            if actor.role not in (_HUMAN | {ActorRole.AGENT}):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="Operational or agent role required")
            if not idempotency_key or (expected_version is not None and expected_version < 0):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="INVALID_FIELD", detail="Valid key and non-negative version required")
            if kind == "record_agent_step":
                return self.ledger.record_agent_step(command, actor, expected_version, idempotency_key)
            return self.ledger.record_proposal(command, actor, expected_version, idempotency_key)
        if actor.role not in _HUMAN:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="FORBIDDEN", detail="Human operational role required")
        if expected_version is None or expected_version < 0 or not idempotency_key:
            return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                           error="INVALID_FIELD", detail="Version and key required")
        if kind == "record_correction":
            view = self.store.load_projection(command.incident_id or "")
            if view is None:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="UNKNOWN_ENTITY")
            if not self.may_access_scope(actor, view.scope):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="FORBIDDEN")
            payload = command.payload
            refs = tuple(payload.get("evidence_refs") or ())
            events = self.store.read(view.incident_id)
            proposal = next((event for event in events
                             if event.event_id == payload.get("proposal_ref")), None)
            before = proposal_before(proposal, view.run_id) if proposal else None
            after = corrected_fields(payload.get("after"))
            linked = {item.get("id") for event in events
                      if event.event_type is EventType.EVIDENCE_LINKED
                      and event.run_id == view.run_id
                      and event.payload.get("source") == "integrated"
                      and not event.payload.get("simulated")
                      for item in event.payload.get("evidence_provenance", ())
                      if isinstance(item, dict) and item.get("quality") == "measured"
                      and item.get("raw_digest") and item.get("id") in event.evidence_refs}
            proposal_refs = set(proposal.payload.get("evidence_refs") or ()) if proposal else set()
            prior_ids = {event.payload.get("id") for event in events
                         if event.event_type is EventType.ATTRIBUTION_CORRECTED}
            if (before is None or after is None
                    or (payload.get("before") is not None and payload["before"] != before)
                    or (payload.get("feature_signature") is not None
                        and payload["feature_signature"] != signature(view.scope, after))
                    or not isinstance(payload.get("rationale"), str)
                    or not payload["rationale"].strip()
                    or not refs or len(refs) != len(set(refs))
                    or not set(refs) <= linked & proposal_refs
                    or (payload.get("supersedes") is not None
                        and payload["supersedes"] not in prior_ids)):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="INVALID_FIELD", detail="Correction evidence or fields invalid")
            trusted = CommandRequest(
                command.command_type, view.incident_id, view.run_id,
                payload={"proposal_ref": proposal.event_id, "before": before,
                         "after": after, "rationale": payload["rationale"],
                         "feature_signature": signature(view.scope, after),
                         "supersedes": payload.get("supersedes"),
                         "evidence_refs": refs, "scope": asdict(view.scope)},
            )
            return self.ledger.record_correction(trusted, actor, expected_version, idempotency_key)
        if kind == "kill":
            enabled = command.payload.get("enabled")
            if not isinstance(enabled, bool):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="INVALID_FIELD")
            if not enabled and actor.role is not ActorRole.SRE_LEAD:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE lead required to clear kill")
            return self.ledger.kill(actor, enabled,
                                    expected_version, idempotency_key,
                                    command.payload.get("rationale", ""))
        if kind == "decision":
            if command.payload.get("decision") not in {"approve", "reject", "edit", "correct"}:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="INVALID_FIELD")
            if command.payload.get("decision") != "correct" and actor.role not in _SRE:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE role required for decision")
            if not command.payload.get("action_digest") or not command.payload.get("plan_version"):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="INVALID_FIELD")
            return self.ledger.decision(command, actor, expected_version, idempotency_key)
        if kind == "control":
            try:
                AutonomyLevel(command.payload["level"])
            except (KeyError, ValueError):
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED, error="INVALID_FIELD")
            return self.ledger.control(command, actor, expected_version, idempotency_key)
        if kind == "transition":
            return self.ledger.transition(command, actor, expected_version, idempotency_key)
        if kind == "record_verification":
            return self.ledger.record_verification(command, actor, expected_version, idempotency_key)
        if kind == "close_incident":
            if actor.role not in _SRE:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE role required for closure")
            return self.ledger.close_incident(command, actor, expected_version, idempotency_key)
        if kind == "reserve_action":
            if actor.role not in _SRE:
                return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                               error="FORBIDDEN", detail="SRE role required for remediation")
            guard: GuardTrace | None = None
            snapshot: SafetySnapshot | None = None
            authoritative = False
            if (self.authoritative_guard and self.evaluate_guards
                    and self.snapshot_provider and self.action_provider):
                snapshot = self.snapshot_provider(command, actor)
                action = self.action_provider(command)
                if snapshot is not None and action is not None:
                    guard = self.evaluate_guards(action, snapshot, {})
                    if snapshot.controller_state is None:
                        controller_hold = GuardEntry(
                            "platform_controller_evidence", GuardOutcome.HOLD,
                            "CONTROLLER_STATE_UNKNOWN",
                            "Run-scoped controller evidence is missing or uncertain; holding.",
                            snapshot.evidence_refs, "mesh_owner",
                        )
                        guard = GuardTrace(
                            guard.guards + (controller_hold,),
                            GuardOutcome.REFUSE if guard.effective_decision is GuardOutcome.REFUSE
                            else GuardOutcome.HOLD,
                        )
                    authoritative = not bool(getattr(guard, "simulated", False))
                else:
                    guard = GuardTrace((GuardEntry(
                        "platform_safety_evidence", GuardOutcome.HOLD,
                        "SAFETY_EVIDENCE_UNAVAILABLE",
                        "Run-scoped safety evidence or typed action is missing or stale.",
                    ),), GuardOutcome.HOLD)
            return self.ledger.reserve(
                command, actor, expected_version, idempotency_key, guard,
                authoritative, self.max_actions_per_hour, snapshot,
            )
        return Outcome(f"cmd-{uuid4()}", ReceiptStatus.REFUSED,
                       error="INVALID_FIELD", detail="Unknown command")
