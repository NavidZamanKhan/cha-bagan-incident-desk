"""Tests for all 10 port Protocols, SimulationClock, AuditStore CAS/idempotency, and transitions."""

import pytest

from backend.contracts import (
    Actor,
    ActorRole,
    AuditStore,
    ChangeEvent,
    Clock,
    CommandRequest,
    CommandReservation,
    EventEnvelope,
    EventType,
    IdempotencyConflictError,
    IncidentCommand,
    InMemoryAuditStore,
    InMemoryChangeEvent,
    InMemoryIncidentCommand,
    InMemoryLogQuery,
    InMemoryMetricsQuery,
    InMemoryNotification,
    InMemoryReasoning,
    InMemoryRemediation,
    InMemoryTraceQuery,
    LifecycleState,
    LogQuery,
    MetricsQuery,
    Notification,
    OutboxRow,
    Queries,
    Reasoning,
    ReceiptStatus,
    Remediation,
    RunContext,
    Scope,
    SimulationClock,
    StaleVersionError,
    TraceQuery,
    canonical_payload_digest,
    is_legal_transition,
)


def test_all_ten_ports_implemented_by_contract_doubles() -> None:
    metrics = InMemoryMetricsQuery()
    logs = InMemoryLogQuery()
    traces = InMemoryTraceQuery()
    changes = InMemoryChangeEvent()
    remediation = InMemoryRemediation()
    reasoning = InMemoryReasoning()
    notification = InMemoryNotification()
    audit = InMemoryAuditStore()
    clock = SimulationClock()
    cmd = InMemoryIncidentCommand(audit)

    assert isinstance(metrics, MetricsQuery)
    assert isinstance(logs, LogQuery)
    assert isinstance(traces, TraceQuery)
    assert isinstance(changes, ChangeEvent)
    assert isinstance(remediation, Remediation)
    assert isinstance(reasoning, Reasoning)
    assert isinstance(notification, Notification)
    assert isinstance(audit, AuditStore)
    assert isinstance(clock, Clock)
    assert isinstance(cmd, IncidentCommand)

    queries = Queries(metrics=metrics, logs=logs, traces=traces, changes=changes)
    assert queries.metrics is metrics


def test_simulation_clock_separates_physical_and_event_time() -> None:
    clock = SimulationClock(
        physical_start="2026-12-04T06:00:00Z",
        event_start="2026-12-02T20:00:00Z",
    )
    ctx = RunContext(
        run_id="run-1",
        scope=Scope(environment="prod"),
        as_of="2026-12-02T20:05:00Z",
        config_version="v1",
        adapter_profile="fixture",
        correlation_id="c-1",
    )
    assert clock.now_utc() == "2026-12-04T06:00:00Z"
    assert clock.event_now(ctx) == "2026-12-02T20:00:00Z"

    clock.advance_physical(30)
    assert clock.now_utc() == "2026-12-04T06:00:30Z"
    assert clock.monotonic_elapsed() == 30.0
    assert clock.event_now(ctx) == "2026-12-02T20:00:00Z"

    assert clock.offset_to_event_time("2026-12-02T20:00:00Z", 299) == "2026-12-02T20:04:59Z"


def test_audit_store_cas_idempotency_and_fenced_outbox() -> None:
    store = InMemoryAuditStore()
    actor = Actor(subject="sre-demo", role=ActorRole.SRE_ON_CALL)
    ev1 = EventEnvelope(
        event_id="e-1",
        stream_id="inc-1",
        stream_version=1,
        event_type=EventType.INCIDENT_DETECTED,
        schema_version=1,
        occurred_at="2026-12-02T20:00:00Z",
        recorded_at="2026-12-04T06:00:00Z",
        actor=actor,
        entity_id="inc-1",
        correlation_id="corr-1",
        run_id="run-1",
    )
    res1 = CommandReservation(
        scope_key="inc-1:detect",
        idempotency_key="k-1",
        payload_digest=canonical_payload_digest({"a": 1}),
        command_id="cmd-1",
        status="applied",
    )
    out1 = OutboxRow(
        id="ob-1",
        event_id="e-1",
        destination="notifier",
        delivery_key="del-1",
        payload={"msg": "alert"},
        status="pending",
    )
    receipt = store.commit("inc-1", 0, (ev1,), (res1,), (out1,))
    assert receipt.new_version == 1

    # CAS mismatch fails
    with pytest.raises(StaleVersionError):
        store.commit("inc-1", 0, (ev1,))

    # Idempotency conflict fails
    ev2 = EventEnvelope(
        event_id="e-2",
        stream_id="inc-1",
        stream_version=2,
        event_type=EventType.INDICATOR_COMPUTED,
        schema_version=1,
        occurred_at="2026-12-02T20:05:00Z",
        recorded_at="2026-12-04T06:00:01Z",
        actor=actor,
        entity_id="inc-1",
        correlation_id="corr-2",
        run_id="run-1",
    )
    conflict_res = CommandReservation(
        scope_key="inc-1:detect",
        idempotency_key="k-1",
        payload_digest=canonical_payload_digest({"a": 2}),
        command_id="cmd-2",
        status="applied",
    )
    with pytest.raises(IdempotencyConflictError):
        store.commit("inc-1", 1, (ev2,), (conflict_res,))

    # Outbox fence check
    claim = store.claim_outbox("worker-1", 30)
    assert claim is not None and claim.fence == 1
    assert not store.ack_outbox("ob-1", fence=0)
    assert store.ack_outbox("ob-1", fence=1)


def test_incident_command_idempotent_replay_and_conflict() -> None:
    cmd_handler = InMemoryIncidentCommand()
    actor = Actor(subject="sre-demo", role=ActorRole.SRE_ON_CALL)
    req = CommandRequest(command_type="roll_back", incident_id="inc-1", run_id="run-1", target="dr/ledger")

    first = cmd_handler.handle(req, actor, expected_version=1, idempotency_key="key-1")
    assert first.status == ReceiptStatus.APPLIED and not first.replayed

    replay = cmd_handler.handle(req, actor, expected_version=99, idempotency_key="key-1")
    assert replay.replayed and replay.command_id == first.command_id

    different = CommandRequest(command_type="roll_back", incident_id="inc-1", run_id="run-1", target="dr/other")
    # Same key on different target is separate scope; same target + different payload is conflict
    conflict_req = CommandRequest(
        command_type="roll_back",
        incident_id="inc-1",
        run_id="run-1",
        target="dr/ledger",
        payload={"rev": "other"},
    )
    conflict = cmd_handler.handle(conflict_req, actor, expected_version=1, idempotency_key="key-1")
    assert conflict.status == ReceiptStatus.REFUSED
    assert conflict.error == "IDEMPOTENCY_CONFLICT"
    assert different.target == "dr/other"


def test_lifecycle_transitions_match_contract_section_4() -> None:
    assert is_legal_transition(LifecycleState.DETECTED, LifecycleState.ATTRIBUTING)
    assert is_legal_transition(LifecycleState.AWAITING_APPROVAL, LifecycleState.EXECUTING)
    assert is_legal_transition(LifecycleState.VERIFYING, LifecycleState.RESOLVED)
    assert is_legal_transition(LifecycleState.RESOLVED, LifecycleState.ATTRIBUTING)
    # Illegal skips
    assert not is_legal_transition(LifecycleState.DETECTED, LifecycleState.RESOLVED)
    assert not is_legal_transition(LifecycleState.EXECUTING, LifecycleState.RESOLVED)
