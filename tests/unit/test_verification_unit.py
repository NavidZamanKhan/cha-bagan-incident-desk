"""Docker-free unit tests for Step 12 independent verification, hold gates, and Scenario M."""

from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from backend.adapters.persistence.authorization import MemoryAuthorization
from backend.adapters.persistence.memory import MemoryAuditStore
from backend.api.app import create_app
from backend.application.commands import PlatformIncidentCommand
from backend.application.intake import project_incident
from backend.application import verification as verification_module
from backend.application.verification import HoldPolicy, RecoveryVerificationService
from backend.contracts import (
    Actor,
    ActorRole,
    DataQuality,
    EffectReceipt,
    ReceiptStatus,
    Scope,
    SliEvaluation,
    SliMethod,
    SyncObservation,
    TimeWindow,
    Verification,
    VerificationDisposition,
)


def _sample(idx: int, coverage: float | None = 1.0) -> SliEvaluation:
    return SliEvaluation(
        id=f"sli-{idx}",
        scope=Scope(environment="unit", service="ledger-service"),
        objective=0.999,
        method=SliMethod.OCCURRENCES,
        window=TimeWindow(f"2026-12-03T02:0{idx}:00Z", f"2026-12-03T02:0{idx + 1}:00Z"),
        good=100,
        bad=0,
        total=100,
        unit="requests",
        coverage=coverage,
        quality=DataQuality.MEASURED,
        config_version="v0.1",
    )


def _receipt() -> EffectReceipt:
    return EffectReceipt("cmd-1", ReceiptStatus.APPLIED, "eff-1", "ledger-service",
                         provider_ref="pr:1@abc")


def _service(verifier=None, policy: HoldPolicy | None = None) -> RecoveryVerificationService:
    store = MemoryAuditStore(project_incident)
    ledger = MemoryAuthorization(store)
    cmd = PlatformIncidentCommand(store, ledger, frozenset({"lead"}))
    return RecoveryVerificationService(cmd, verify_recovery=verifier, default_hold_policy=policy)


def test_fails_closed_when_verifier_unavailable(monkeypatch):
    monkeypatch.setattr("backend.application.verification.discover_verify_recovery_fn", lambda: None)
    svc = _service(verifier=None)
    res = svc.evaluate(_receipt(), None, (_sample(1), _sample(2), _sample(3)))
    assert res.disposition is VerificationDisposition.UNKNOWN
    assert res.cause_removed is None and res.symptom_resolved is None
    assert res.remaining_gap == "VERIFIER_UNAVAILABLE"


def test_hold_duration_interval_coverage_and_sync_gates():
    # Verifier claims PASS, but platform hold/coverage/sync gates check all preconditions.
    def optimistic_verifier(receipt, sync_obs, sli, _pol) -> Verification:
        return Verification(
            id="ver-opt",
            action_ref=receipt.effect_key,
            cause_removed=True,
            symptom_resolved=True,
            hold_start="2026-12-03T02:05:00Z",
            hold_end="2026-12-03T02:10:00Z",  # 300s
            coverage=0.99,
            sli_refs=tuple(s.id for s in sli),
            disposition=VerificationDisposition.PASS,
        )

    svc = _service(verifier=optimistic_verifier, policy=HoldPolicy(min_intervals=3, min_hold_seconds=300, min_coverage=0.95))
    samples_3 = (_sample(1), _sample(2), _sample(3))

    # 1. Fewer than 3 intervals -> UNKNOWN
    too_few = svc.evaluate(_receipt(), None, samples_3[:2])
    assert too_few.disposition is VerificationDisposition.UNKNOWN
    assert too_few.remaining_gap == "INSUFFICIENT_HOLD_OR_COVERAGE"

    # 2. Hold window shorter than required 600s -> UNKNOWN
    too_short = svc.evaluate(_receipt(), None, samples_3,
                             hold_policy=HoldPolicy(min_intervals=3, min_hold_seconds=600, min_coverage=0.95))
    assert too_short.disposition is VerificationDisposition.UNKNOWN

    # 3. Missing/low coverage -> HOLD (sliding time with no data never passes)
    no_cov = _service(verifier=lambda r, _s, sli, _p: Verification(
        "ver-nocov", r.effect_key, True, True, "2026-12-03T02:05:00Z",
        "2026-12-03T02:10:00Z", None, ("sli-1",), VerificationDisposition.PASS,
    )).evaluate(_receipt(), None, samples_3)
    assert no_cov.disposition is VerificationDisposition.UNKNOWN

    # 4. Deployment sync explicitly False -> HOLD
    unsynced = SyncObservation("ledger-service", "sha-2", "sha-1", False, "2026-12-03T02:06:00Z")
    sync_hold = svc.evaluate(_receipt(), unsynced, samples_3)
    assert sync_hold.disposition is VerificationDisposition.HOLD
    assert sync_hold.remaining_gap == "DEPLOYMENT_SYNC_PENDING"

    # 5. require_sync=True when synced=None (Git merged, no controller sync yet) -> HOLD
    git_only = SyncObservation("ledger-service", "sha-2", None, None, "2026-12-03T02:06:00Z")
    unconf = svc.evaluate(_receipt(), git_only, samples_3,
                          hold_policy=HoldPolicy(require_sync=True))
    assert unconf.disposition is VerificationDisposition.HOLD
    assert unconf.remaining_gap == "DEPLOYMENT_SYNC_UNCONFIRMED"

    # 6. All gates satisfied -> PASS
    synced = SyncObservation("ledger-service", "sha-2", "sha-2", True, "2026-12-03T02:06:00Z")
    passed = svc.evaluate(_receipt(), synced, samples_3,
                          hold_policy=HoldPolicy(require_sync=True))
    assert passed.disposition is VerificationDisposition.PASS


def test_scenario_m_cause_removed_but_symptoms_persist_holds():
    svc = _service()
    samples = tuple(replace(_sample(i), good=90, bad=10) for i in (1, 2, 3))
    sync = SyncObservation("ledger-service", "sha-2", "sha-2", True,
                           "2026-12-03T02:06:00Z")
    res = svc.evaluate(_receipt(), sync, samples)
    assert res.disposition is VerificationDisposition.HOLD
    assert res.cause_removed is True and res.symptom_resolved is False
    assert res.remaining_gap == "CAUSE_REMOVED_SYMPTOM_PERSISTS"


def test_two_bad_minutes_remain_unknown():
    samples = tuple(replace(_sample(i), good=90, bad=10) for i in (1, 2))
    sync = SyncObservation("ledger-service", "sha-2", "sha-2", True,
                           "2026-12-03T02:06:00Z")
    res = _service().evaluate(_receipt(), sync, samples)
    assert res.disposition is VerificationDisposition.UNKNOWN
    assert res.remaining_gap == "INSUFFICIENT_HOLD_OR_COVERAGE"


def test_policy_cannot_shorten_three_minute_minimum():
    sync = SyncObservation("ledger-service", "sha-2", "sha-2", True,
                           "2026-12-03T02:06:00Z")
    res = _service().evaluate(
        _receipt(), sync, (_sample(1),), extra_policy={"min_hold_intervals": 1},
    )
    assert res.disposition is VerificationDisposition.UNKNOWN


def test_http_verification_projects_in_memory_mode_and_closure_refuses_non_durable(monkeypatch):
    monkeypatch.delenv("CHA_BAGAN_PG_PASSWORD_FILE", raising=False)
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    lead = Actor("lead-mem", ActorRole.SRE_LEAD)
    client = TestClient(create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject}),
    ))
    run = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"}).json()
    inc_id = run["incident_id"]

    ver = client.post(f"/api/v1/incidents/{inc_id}/verification", json={
        "action_ref": "eff-mem-1",
        "target": "ledger-service",
    }, headers={"Idempotency-Key": "mem-ver-1"})
    assert ver.status_code == 200
    v_body = ver.json()
    for key in ("id", "action_ref", "cause_removed", "symptom_resolved",
                "hold_start", "hold_end", "coverage", "sli_refs", "disposition"):
        assert key in v_body
    assert v_body["disposition"] == "unknown"
    assert v_body["remaining_gap"] == "POST_FIX_PROVENANCE_UNAVAILABLE"

    inc_view = client.get(f"/api/v1/incidents/{inc_id}").json()
    assert inc_view["verification"]["id"] == v_body["id"]

    # Closure in memory mode is refused with NON_DURABLE_MODE.
    cls_resp = client.post(f"/api/v1/incidents/{inc_id}/closure", json={
        "verified_ref": v_body["id"],
        "rationale": "Attempt closure in memory mode",
    }, headers={"If-Match": str(inc_view["version"]), "Idempotency-Key": "mem-cls-1"})
    assert cls_resp.status_code == 409
    assert cls_resp.json()["error"] == "NON_DURABLE_MODE"
