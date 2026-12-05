"""Final lifecycle acceptance gate against the authenticated PostgreSQL app.

Generated G1 intake, actual attribution and canonical planning are exercised.
Safety admission and independent simulated post-fix verification remain explicit blockers.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import create_app
from backend.application.intake import run_from_event
from backend.application.safety_context import build_safety_snapshot
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    EventType,
    canonical_payload_digest,
)


def _app() -> tuple[TestClient, Actor]:
    lead = Actor(f"lifecycle-lead-{uuid4().hex}", ActorRole.SRE_LEAD)
    app = create_app(actor_provider=lambda _request: lead,
                     trusted_subjects=frozenset({lead.subject}))
    assert app.state.store_mode == "postgres"
    return TestClient(app), lead


def _bearer_app(monkeypatch, tmp_path) -> tuple[TestClient, Actor, dict[str, str]]:
    lead = Actor(f"lifecycle-lead-{uuid4().hex}", ActorRole.SRE_LEAD)
    token = secrets.token_urlsafe(48)
    principals = tmp_path / "principals.json"
    principals.write_text(json.dumps({"principals": [{
        "subject": lead.subject, "role": lead.role.value,
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
    }]}), encoding="utf-8")
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(principals))
    client = TestClient(create_app())
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/v1/session", headers=headers).json() == {
        "subject": lead.subject, "role": lead.role.value,
    }
    return client, lead, headers


def _cleanup(incident_id: str, intake_key: str) -> None:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.platform_alerts WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.outbox_executions WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.outbox WHERE event_id IN "
                    "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.verifications WHERE incident_id = %s",
                    (incident_id,))
        cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s,%s,%s,%s,%s)",
                    (f"pipeline:{incident_id}", f"verification:{incident_id}",
                     f"closure:{incident_id}", f"transition:{incident_id}",
                     f"decision:{incident_id}", f"control:{incident_id}"))
        cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))
        cur.execute("DELETE FROM platform_audit.reservations "
                    "WHERE scope_key = 'replay-intake' AND idempotency_key = %s", (intake_key,))
        cur.execute("DELETE FROM platform_audit.reservations "
                    "WHERE scope_key = 'platform:kill' AND idempotency_key LIKE %s",
                    (f"{intake_key}%",))


def test_generated_lifecycle_acceptance_is_explicitly_blocked_at_safety(monkeypatch, tmp_path):
    """A green fixture or injected-stage test is not a G1-to-PIR acceptance pass.

    Required continuation after approved merges: G1 authenticated generation;
    measured SLI, correlation, attribution and impact; canonical plan event;
    human approval and safety admission; simulated-only outbox worker receipt;
    same-key duplicate replay; server-owned post-fix PASS with both verdicts;
    human closure, ordered durable history and cited PIR. Exercise kill switch,
    absent evidence and failed recovery on separate generated incidents.
    """
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "postgres")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    _install_schema()
    client, lead, headers = _bearer_app(monkeypatch, tmp_path)
    routes = {route.path for route in client.app.routes}
    assert "/api/v1/runs" in routes
    if "/api/v1/synthetic/incidents" not in routes:
        pytest.skip("BLOCKED: approved authenticated G1 generation route is absent")
    key = f"lifecycle-g1-{uuid4()}"
    incident_id = None
    ledger = PostgresAuthorization()
    original_kill = ledger.get_kill_state()["kill_enabled"]
    try:
        response = client.post("/api/v1/synthetic/incidents", json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 500,
            "failure_rate": 0.14,
            "duration_s": 300,
            "seed": 888,
        }, headers={**headers, "Idempotency-Key": key})
        assert response.status_code == 202, response.text
        generated = response.json()
        incident_id = generated["incident_id"]
        assert generated["provenance"] == "synthetic_generated"
        assert generated["store_mode"] == "postgres"
        events = client.get(f"/api/v1/history/{incident_id}", headers=headers).json()["items"]
        assert any(event["payload"].get("stage") == "observe" for event in events)
        assert any(event["payload"].get("stage") == "correlate" for event in events)
        assert any(event["payload"].get("stage") == "impact" for event in events)
        assert not any(event["event_type"] == "action_executed" for event in events)
        stored_events = client.app.state.audit_store.read(incident_id)
        run = run_from_event(stored_events[0])
        telemetry = client.app.state.synthetic_registry.get(run.id)
        assert telemetry is not None and telemetry.source_hash == run.source_hash
        rev = max(telemetry.telemetry["config_revisions"],
                  key=lambda item: item["committed_at"])
        snapshot = build_safety_snapshot(
            CommandRequest("open_revert_pr", incident_id, run.id, payload={
                "target": rev["object_name"], "target_revision": rev["commit_sha"],
                "evidence_refs": list(stored_events[0].evidence_refs[:1]),
            }), lead, run, stored_events, telemetry.telemetry,
            client.app.state.auth_ledger.get_autonomy_level(incident_id),
            client.app.state.auth_ledger.get_kill_state(),
        )
        assert snapshot is not None, "BLOCKED: G1 cannot assemble authoritative safety snapshot"
        reason = generated["pipeline"]["termination_reason"]
        assert reason is None, f"BLOCKED: generated recovery stopped at {reason}"
        view = client.get(f"/api/v1/incidents/{incident_id}", headers=headers).json()
        assert view["dependency_graph"]["nodes"]
        assert view["attribution"]["decision"] == "proposed"
        assert view["attribution"]["ranked_candidates"]["candidates"]
        assert view["attribution"]["reason"]
        assert view["impact"]["users_failed_requests"] > 0
        assert view["plans"] and view["plans"][0]["approval_state"] == "pending"
        assert any(event["event_type"] == "plan_proposed" for event in events)
        changes = [record for event in events
                   for record in event["payload"].get("change_records", ())]
        assert changes and all(record["run_id"] == run.id for record in changes)
        assert all(record["source_ref"] and record["target"] and record["revision"]
                   and record["author"] and record["committed_at"] for record in changes)
        assert TestClient(create_app()).get(
            f"/api/v1/incidents/{incident_id}", headers=headers,
        ).json()["attribution"] == view["attribution"]
        hidden = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert hidden["attribution"] is None and hidden["dependency_graph"] is None
        assert hidden["plans"] == []
        assert not any(event["event_type"] == "action_executed" for event in events)

        proposal = next(event for event in events if event["event_type"] == "plan_proposed")
        action = next(item for item in proposal["payload"]["actions"]
                      if item["operation"] == "open_revert_pr")
        version = client.get(f"/api/v1/incidents/{incident_id}", headers=headers).json()["version"]
        control = client.post(f"/api/v1/incidents/{incident_id}/control",
                              json={"level": "L2"},
                              headers={**headers, "If-Match": str(version),
                                       "Idempotency-Key": f"{key}-control"})
        assert control.status_code == 200, control.text
        version = client.get(f"/api/v1/incidents/{incident_id}", headers=headers).json()["version"]
        approved = client.post(f"/api/v1/incidents/{incident_id}/approvals",
                               json={"decision": "approve",
                                     "action_digest": proposal["payload"]["action_digest"],
                                     "plan_version": proposal["payload"]["plan_version"],
                                     "rationale": "Approve exact simulated recovery action"},
                               headers={**headers, "If-Match": str(version),
                                        "Idempotency-Key": f"{key}-approve"})
        assert approved.status_code == 200, approved.text
        if ledger.get_kill_state()["kill_enabled"]:
            state = ledger.get_kill_state()
            assert ledger.kill(lead, False, state["version"], f"{key}-kill-clear").error is None
        version = client.get(f"/api/v1/incidents/{incident_id}", headers=headers).json()["version"]
        reserved = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
            "plan_id": proposal["payload"]["plan_id"],
            "plan_version": proposal["payload"]["plan_version"],
            "action_id": action["id"], "target": action["target"],
            "operation": action["operation"], "args": action["args"],
            "target_revision": proposal["payload"]["target_revision"],
            "policy_version": proposal["payload"]["plan"]["policy_version"],
            "evidence_refs": action["evidence_refs"],
        }, headers={**headers, "If-Match": str(version),
                    "Idempotency-Key": f"{key}-action"})
        assert reserved.status_code == 409, reserved.text
        refusal = client.get(f"/api/v1/history/{incident_id}", headers=headers).json()["items"][-1]
        assert refusal["event_type"] == "action_refused"
        assert refusal["payload"]["reason"] == "SAFETY_HOLD"
        guard_codes = [item["reason_code"] for item in
                       refusal["payload"]["guard_trace"]["guards"]]
        assert "CONTROLLER_STATE_UNKNOWN" in guard_codes, guard_codes
        retry = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
            "plan_id": proposal["payload"]["plan_id"],
            "plan_version": proposal["payload"]["plan_version"],
            "action_id": action["id"], "target": action["target"],
            "operation": action["operation"], "args": action["args"],
            "target_revision": proposal["payload"]["target_revision"],
            "policy_version": proposal["payload"]["plan"]["policy_version"],
            "evidence_refs": action["evidence_refs"],
        }, headers={**headers, "If-Match": str(version),
                    "Idempotency-Key": f"{key}-action"})
        assert retry.status_code == 409 and retry.json()["error"] == "SAFETY_HOLD"
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            assert cur.fetchone()[0] == 0
        unavailable = client.post(f"/api/v1/incidents/{incident_id}/verification",
                                  json={"action_ref": "absent-effect", "target": action["target"]},
                                  headers={**headers, "Idempotency-Key": f"{key}-verify"})
        assert unavailable.status_code == 200, unavailable.text
        assert unavailable.json()["disposition"] == "unknown"
        assert unavailable.json()["cause_removed"] is None
        assert unavailable.json()["symptom_resolved"] is None
    finally:
        if ledger.get_kill_state()["kill_enabled"] != original_kill:
            state = ledger.get_kill_state()
            ledger.kill(lead, original_kill, state["version"], f"{key}-kill-restore")
        if incident_id is not None:
            _cleanup(incident_id, key)


def test_generated_r8_slo_is_measured_scoped_and_durable(monkeypatch, tmp_path):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "postgres")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    _install_schema()
    client, _lead, headers = _bearer_app(monkeypatch, tmp_path)
    key = f"r8-g1-{uuid4()}"
    incident_id = None
    try:
        generated = client.post("/api/v1/synthetic/incidents", headers={
            **headers, "Idempotency-Key": key,
        }, json={
            "target_service": "ledger-service",
            "mechanism": "connection_pool_exhaustion",
            "request_volume": 500,
            "failure_rate": 0.14,
            "duration_s": 300,
            "seed": 888,
        })
        assert generated.status_code == 202, generated.text
        incident_id = generated.json()["incident_id"]
        route = f"/api/v1/incidents/{incident_id}/slo"
        assert client.get(route).status_code == 403
        body = client.get(route, headers=headers).json()
        assert body["status"] == "measured"
        assert body["run_id"] == generated.json()["id"]
        assert body["sli"]["quality"] == "measured"
        assert body["sli"]["bad"] > 0
        assert body["sli"]["objective"] > 0
        assert body["sli"]["budget"]["spent"] is not None
        assert body["sli"]["budget"]["remaining"] is not None
        assert body["sli"]["tiers"][0]["burn_short"] is not None
        assert body["sli"]["tiers"][0]["burn_long"] is None
        assert TestClient(create_app()).get(route, headers=headers).json() == body
    finally:
        if incident_id is not None:
            _cleanup(incident_id, key)


def test_r8_slo_reports_unavailable_without_integrated_measurement(monkeypatch):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "contract_double")
    lead = Actor("slo-unavailable-lead", ActorRole.SRE_LEAD)
    client = TestClient(create_app(actor_provider=lambda _request: lead,
                                   trusted_subjects=frozenset({lead.subject})))
    started = client.post("/api/v1/runs", json={
        "dataset_ref": "corrected/scenario-A.compact.json",
    }, headers={"Idempotency-Key": f"r8-unavailable-{uuid4()}"})
    assert started.status_code == 202
    response = client.get(f"/api/v1/incidents/{started.json()['incident_id']}/slo")
    assert response.status_code == 200
    assert response.json()["status"] == "unavailable"
    assert response.json()["sli"] is None
    assert "SLI_UNAVAILABLE" in response.json()["gaps"]


def test_canonical_plan_approval_binds_exact_action_digest(monkeypatch):
    """Human approval creates admission only for the persisted action request."""
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "postgres")
    _install_schema()
    client, lead = _app()
    key = f"plan-binding-{uuid4()}"
    incident_id = None
    try:
        response = client.post("/api/v1/runs",
                               json={"dataset_ref": "corrected/scenario-A.compact.json"},
                               headers={"Idempotency-Key": key})
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        incident_id = response.json()["incident_id"]
        refs = list(client.app.state.audit_store.read(incident_id)[0].evidence_refs[:1])
        action = {"id": "a1", "target": "ledger-service", "operation": "open_revert_pr",
                  "args": {"field": "maxConnections", "value": 20}, "evidence_refs": refs}
        plan = {"plan_id": "plan-bound", "version": 1, "policy_version": "p1",
                "actions": [action]}
        proposal = {"plan_id": plan["plan_id"], "plan_version": plan["version"],
                    "plan": plan, "actions": plan["actions"],
                    "action_digest": canonical_payload_digest(plan["actions"]),
                    "snapshot_target": "ledger-service", "target_revision": "revision-1"}
        with _connect() as conn, conn.cursor() as cur:
            PostgresAuthorization()._append(cur, incident_id, run_id, lead,
                                            EventType.PLAN_PROPOSED, proposal)
        version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        approved = client.post(f"/api/v1/incidents/{incident_id}/approvals",
                               json={"decision": "approve", "action_digest": proposal["action_digest"],
                                     "plan_version": 1, "rationale": "Review exact action"},
                               headers={"If-Match": str(version),
                                        "Idempotency-Key": f"{key}-approve"})
        assert approved.status_code == 200, approved.text
        request = {"plan_id": "plan-bound", "plan_version": 1, "action_id": "a1",
                   "target": "ledger-service", "operation": "open_revert_pr",
                   "args": action["args"], "target_revision": "revision-1",
                   "policy_version": "p1", "evidence_refs": refs}
        exact_digest = canonical_payload_digest(request)
        tampered_digest = canonical_payload_digest({**request, "args": {"value": 200}})
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT action_digest, decision FROM platform_audit.safety_decisions "
                        "WHERE incident_id = %s", (incident_id,))
            rows = dict(cur.fetchall())
        assert rows[proposal["action_digest"]] == "approve"
        assert rows[exact_digest] == "approve"
        assert tampered_digest not in rows
        current = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        rejected = client.post(f"/api/v1/incidents/{incident_id}/approvals",
                               json={"decision": "reject", "action_digest": proposal["action_digest"],
                                     "plan_version": 1, "rationale": "Withdraw plan approval"},
                               headers={"If-Match": str(current),
                                        "Idempotency-Key": f"{key}-reject"})
        assert rejected.status_code == 200, rejected.text
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT decision FROM platform_audit.safety_decisions "
                        "WHERE incident_id = %s AND action_digest = %s",
                        (incident_id, exact_digest))
            assert cur.fetchone() == ("invalidated",)
    finally:
        if incident_id is not None:
            _cleanup(incident_id, key)


def test_existing_pipeline_persists_attribution_and_plan_without_execution(monkeypatch):
    """Scenario A through the actual PostgreSQL pipeline."""
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "postgres")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    _install_schema()
    client, lead = _app()
    ledger = PostgresAuthorization()
    original_kill = ledger.get_kill_state()["kill_enabled"]
    key = f"lifecycle-baseline-{uuid4()}"
    incident_id = None
    try:
        response = client.post("/api/v1/runs",
                               json={"dataset_ref": "corrected/scenario-A.compact.json"},
                               headers={"Idempotency-Key": key})
        assert response.status_code == 202, response.text
        run = response.json()
        incident_id = run["incident_id"]
        assert run["pipeline"]["termination_reason"] is None
        assert run["pipeline"]["remediation_enabled"] is False

        view = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert view["impact"]["users_failed_requests"] > 0
        assert view["severity"] == "SEV-1"
        assert view["dependency_graph"]["nodes"]
        assert view["attribution"]["decision"] == "proposed"
        assert view["plans"][0]["approval_state"] == "pending"
        history = client.get(f"/api/v1/history/{incident_id}")
        assert history.status_code == 200
        events = history.json()["items"]
        assert [event["stream_version"] for event in events] == list(range(1, len(events) + 1))
        assert any(event["payload"].get("stage") == "observe" for event in events)
        assert any(event["payload"].get("stage") == "correlate" for event in events)
        assert any(event["payload"].get("stage") == "impact" for event in events)
        assert any(event["event_type"] == "plan_proposed" for event in events)
        assert any(event["payload"].get("change_records") for event in events)
        assert not any(event["event_type"] == "action_executed" for event in events)

        # Even an apparently actionable request cannot cross the kill switch.
        if not ledger.get_kill_state()["kill_enabled"]:
            state = ledger.get_kill_state()
            enabled = ledger.kill(lead, True, state["version"], f"{key}-kill-on")
            assert enabled.error is None
        version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        action = {
            "plan_id": "absent-plan", "plan_version": 1, "action_id": "blocked-action",
            "target": "ledger-service", "operation": "open_revert_pr", "args": {},
            "target_revision": "absent-revision", "policy_version": "p1",
            "evidence_refs": [events[0]["evidence_refs"][0]],
        }
        denied = client.post(f"/api/v1/incidents/{incident_id}/actions", json=action,
                             headers={"If-Match": str(version),
                                      "Idempotency-Key": f"{key}-action"})
        assert denied.status_code == 409
        assert denied.json()["error"] == "KILL_SWITCH_ENABLED"
        retry = client.post(f"/api/v1/incidents/{incident_id}/actions", json=action,
                            headers={"If-Match": str(version),
                                     "Idempotency-Key": f"{key}-action"})
        assert retry.status_code == 409
        assert retry.json()["error"] == denied.json()["error"]
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            assert cur.fetchone()[0] == 0

        # Missing executed receipt and independent post-fix evidence cannot pass.
        missing = client.post(f"/api/v1/incidents/{incident_id}/verification",
                              json={"action_ref": "absent-effect", "target": "ledger-service"},
                              headers={"Idempotency-Key": f"{key}-verify"})
        assert missing.status_code == 200, missing.text
        assert missing.json()["disposition"] == "unknown"
        assert missing.json()["cause_removed"] is None
        assert missing.json()["symptom_resolved"] is None
        current = client.get(f"/api/v1/incidents/{incident_id}").json()
        closed = client.post(f"/api/v1/incidents/{incident_id}/closure",
                             json={"verified_ref": missing.json()["id"],
                                   "rationale": "Unverified recovery must remain open"},
                             headers={"If-Match": str(current["version"]),
                                      "Idempotency-Key": f"{key}-close"})
        assert closed.status_code == 409
        assert client.get(f"/api/v1/incidents/{incident_id}").json()["lifecycle"] != "RESOLVED"
    finally:
        if not original_kill:
            state = ledger.get_kill_state()
            ledger.kill(lead, False, state["version"], f"{key}-kill-restore")
        if incident_id is not None:
            _cleanup(incident_id, key)
