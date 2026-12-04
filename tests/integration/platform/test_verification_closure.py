"""PostgreSQL integration tests for Step 12 verification, Scenario M, closure, and reopen."""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import create_app
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    EventType,
    ReceiptStatus,
    Verification,
    VerificationDisposition,
)


def _advance_to_verifying(ledger: PostgresAuthorization, incident_id: str, run_id: str, actor: Actor) -> None:
    with _connect() as conn, conn.cursor() as cur:
        ledger._append(cur, incident_id, run_id, actor, EventType.CAUSE_ATTRIBUTED,
                       {"entity": "ledger-service"})
        ledger._append(cur, incident_id, run_id, actor, EventType.ACTION_EXECUTED,
                       {"effect_key": "eff-1", "simulated": True})
        ledger._append(cur, incident_id, run_id, actor, EventType.CONTROL_CHANGED,
                       {"lifecycle": "VERIFYING"})


def _samples_payload() -> list[dict]:
    return [
        {"id": "sli-1", "window_start": "2026-12-03T02:05:00Z", "window_end": "2026-12-03T02:06:00Z",
         "good": 6000, "bad": 0, "total": 6000, "coverage": 1.0},
        {"id": "sli-2", "window_start": "2026-12-03T02:06:00Z", "window_end": "2026-12-03T02:07:00Z",
         "good": 6000, "bad": 0, "total": 6000, "coverage": 1.0},
        {"id": "sli-3", "window_start": "2026-12-03T02:07:00Z", "window_end": "2026-12-03T02:10:00Z",
         "good": 18000, "bad": 2, "total": 18002, "coverage": 0.99},
    ]


def _cleanup_incident(incident_id: str | None) -> None:
    if not incident_id:
        return
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM platform_audit.incident_closures WHERE incident_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.verifications WHERE incident_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s,%s)",
                    ("replay-intake", f"pipeline:{incident_id}", f"verification:{incident_id}",
                     f"closure:{incident_id}", f"transition:{incident_id}"))
        cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))


def test_scenario_m_blocks_closure_and_permits_escalation_and_resume():
    _install_schema()
    lead = Actor("sre-lead-m", ActorRole.SRE_LEAD)
    ledger = PostgresAuthorization()

    def scenario_m_verifier(receipt, _sync, sli, _pol) -> Verification:
        return Verification(
            id=f"ver-m-{uuid4().hex[:8]}",
            action_ref=receipt.effect_key,
            cause_removed=True,
            symptom_resolved=False,
            hold_start="2026-12-03T02:05:00Z",
            hold_end="2026-12-03T02:10:00Z",
            coverage=1.0,
            sli_refs=tuple(s.id for s in sli),
            disposition=VerificationDisposition.FAIL,
            remaining_gap="CAUSE_REMOVED_SYMPTOMS_PERSIST",
        )

    client = TestClient(create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject}),
        verify_recovery=scenario_m_verifier,
    ))
    key = f"scen-m-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        _advance_to_verifying(ledger, incident_id, run["id"], lead)

        ver_resp = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={"action_ref": "eff-m-1", "target": "payments-api",
                  "post_effect_sli": _samples_payload()},
            headers={"Idempotency-Key": f"{key}-ver"},
        )
        assert ver_resp.status_code == 200
        v_body = ver_resp.json()
        assert v_body["cause_removed"] is True
        assert v_body["symptom_resolved"] is False
        assert v_body["disposition"] == "fail"
        assert v_body["remaining_gap"] == "CAUSE_REMOVED_SYMPTOMS_PERSIST"

        # IncidentView projects Scenario M verification failure.
        view = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert view["verification"]["disposition"] == "fail"

        # Premature closure MUST be refused with VERIFICATION_REQUIRED!
        refused = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": v_body["id"], "rationale": "Try to close despite retry storm"},
            headers={"If-Match": str(view["version"]), "Idempotency-Key": f"{key}-cls"},
        )
        assert refused.status_code == 409
        assert refused.json()["error"] == "VERIFICATION_REQUIRED"

        # Operator escalates cleanly (VERIFYING -> ESCALATED) and resumes (ESCALATED -> PLANNING).
        v_after_refusal = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        esc = client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"lifecycle": "ESCALATED", "rationale": "Metastable retry storm persists after revert"},
            headers={"If-Match": str(v_after_refusal), "Idempotency-Key": f"{key}-esc"},
        )
        assert esc.status_code == 200
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["lifecycle"] == "ESCALATED"

        # Resume without rationale fails closed; with rationale succeeds.
        no_reason = client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"lifecycle": "PLANNING", "rationale": "   "},
            headers={"If-Match": str(esc.json()["version"]), "Idempotency-Key": f"{key}-res-bad"},
        )
        assert no_reason.status_code == 400
        v_cur = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        resumed = client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"lifecycle": "PLANNING", "rationale": "Add load-shedding plan"},
            headers={"If-Match": str(v_cur), "Idempotency-Key": f"{key}-res-ok"},
        )
        assert resumed.status_code == 200
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["lifecycle"] == "PLANNING"
    finally:
        _cleanup_incident(incident_id)


def test_human_closure_idempotency_agent_block_and_reopen_preserves_history():
    _install_schema()
    lead = Actor("sre-lead-close", ActorRole.SRE_LEAD)
    ledger = PostgresAuthorization()

    def passing_verifier(receipt, _sync, sli, _pol) -> Verification:
        return Verification(
            id=f"ver-pass-{uuid4().hex[:8]}",
            action_ref=receipt.effect_key,
            cause_removed=True,
            symptom_resolved=True,
            hold_start="2026-12-03T02:05:00Z",
            hold_end="2026-12-03T02:10:00Z",
            coverage=0.99,
            sli_refs=tuple(s.id for s in sli),
            disposition=VerificationDisposition.PASS,
        )

    authed_app = create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject, "agent-local"}),
        verify_recovery=passing_verifier,
    )
    client = TestClient(authed_app)
    key = f"close-reopen-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]

        # Cannot close while still in DETECTED.
        v0 = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        early = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": "ver-missing", "rationale": "Too early"},
            headers={"If-Match": str(v0), "Idempotency-Key": f"{key}-early"},
        )
        assert early.status_code == 409 and early.json()["error"] == "INVALID_TRANSITION"

        _advance_to_verifying(ledger, incident_id, run["id"], lead)
        ver1 = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={
                "action_ref": "eff-pass-1",
                "target": "ledger-service",
                "sync_observation": {
                    "target": "ledger-service", "desired_sha": "sha-good",
                    "applied_sha": "sha-good", "synced": True,
                },
                "post_effect_sli": _samples_payload(),
                "require_sync": True,
            },
            headers={"Idempotency-Key": f"{key}-ver-1"},
        ).json()
        assert ver1["disposition"] == "pass"

        # Agent role MUST NEVER be permitted to close an incident!
        agent_close = authed_app.state.command_service.handle(
            CommandRequest("close_incident", incident_id, run["id"], payload={
                "verified_ref": ver1["id"], "rationale": "agent auto-close",
                "config_version": "contract-v0.1",
            }),
            Actor("agent-local", ActorRole.AGENT),
            client.get(f"/api/v1/incidents/{incident_id}").json()["version"],
            f"{key}-agent-close",
        )
        assert agent_close.status is ReceiptStatus.REFUSED and agent_close.error == "FORBIDDEN"

        # Authorized human SRE_LEAD closes incident; duplicate retry replays cleanly.
        v_pre_close = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        closed = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": ver1["id"], "rationale": "SLI recovered for 5m hold",
                  "config_version": "contract-v0.1"},
            headers={"If-Match": str(v_pre_close), "Idempotency-Key": f"{key}-close-1"},
        )
        assert closed.status_code == 200
        c_body = closed.json()
        for field in ("verified_ref", "actor", "at", "rationale", "config_version"):
            assert field in c_body
        assert c_body["verified_ref"] == ver1["id"]
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["lifecycle"] == "RESOLVED"

        replay = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": ver1["id"], "rationale": "SLI recovered for 5m hold",
                  "config_version": "contract-v0.1"},
            headers={"If-Match": str(v_pre_close), "Idempotency-Key": f"{key}-close-1"},
        )
        assert replay.status_code == 200

        # Reopen (RESOLVED -> ATTRIBUTING) requires rationale, clears active verification in view,
        # preserves prior closure record, and invalidates stale pre-reopen verified_ref!
        v_resolved = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        reopened = client.patch(
            f"/api/v1/incidents/{incident_id}",
            json={"lifecycle": "ATTRIBUTING", "rationale": "Errors recurred on /v1/payments/charge"},
            headers={"If-Match": str(v_resolved), "Idempotency-Key": f"{key}-reopen"},
        )
        assert reopened.status_code == 200
        reopened_view = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert reopened_view["lifecycle"] == "ATTRIBUTING"
        assert reopened_view["verification"] is None
        assert len(ledger.list_closures(incident_id)) == 1  # Prior closure preserved!

        # Advance back to VERIFYING and verify old pre-reopen `ver1["id"]` is rejected!
        _advance_to_verifying(ledger, incident_id, run["id"], lead)
        v_re_verifying = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        stale_close = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": ver1["id"], "rationale": "Reuse stale pre-reopen verification"},
            headers={"If-Match": str(v_re_verifying), "Idempotency-Key": f"{key}-stale-close"},
        )
        assert stale_close.status_code == 409
        assert stale_close.json()["error"] == "VERIFICATION_REQUIRED"

        # Fresh post-reopen verification allows second closure, preserving BOTH closure records!
        ver2 = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={"action_ref": "eff-pass-2", "target": "ledger-service",
                  "post_effect_sli": _samples_payload()},
            headers={"Idempotency-Key": f"{key}-ver-2"},
        ).json()
        v_pre_close2 = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        closed2 = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": ver2["id"], "rationale": "Second remediation verified",
                  "config_version": "contract-v0.1"},
            headers={"If-Match": str(v_pre_close2), "Idempotency-Key": f"{key}-close-2"},
        )
        assert closed2.status_code == 200
        closures = ledger.list_closures(incident_id)
        assert len(closures) == 2
        assert [c["verified_ref"] for c in closures] == [ver1["id"], ver2["id"]]
    finally:
        _cleanup_incident(incident_id)
