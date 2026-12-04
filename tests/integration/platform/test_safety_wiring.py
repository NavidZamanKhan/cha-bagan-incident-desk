"""Approved safety chain is wired through the API and its durable admission audit."""

from uuid import uuid4

from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import create_app
from backend.contracts import Actor, ActorRole


def test_scenario_g_guard_refusal_and_audit_persistence():
    _install_schema()
    lead = Actor("safety-integration-lead", ActorRole.SRE_LEAD)
    client = TestClient(create_app(actor_provider=lambda _request: lead,
                                   trusted_subjects=frozenset({lead.subject})))
    key = f"safety-{uuid4()}"
    incident_id = None
    try:
        response = client.post("/api/v1/runs",
                               json={"dataset_ref": "corrected/scenario-G.compact.json"},
                               headers={"Idempotency-Key": key})
        assert response.status_code == 202
        incident_id = response.json()["incident_id"]
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT body->'evidence_refs'->>0 FROM platform_audit.events "
                        "WHERE stream_id = %s ORDER BY stream_version LIMIT 1", (incident_id,))
            evidence_ref = cur.fetchone()[0]
        ledger = PostgresAuthorization()
        kill_version = ledger.get_kill_state()["version"]
        assert client.put("/api/v1/controls/kill-switch", json={"enabled": False},
                          headers={"If-Match": str(kill_version),
                                   "Idempotency-Key": f"{key}-clear"}).status_code == 200
        version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        assert client.post(f"/api/v1/incidents/{incident_id}/control",
                           json={"level": "L2"}, headers={"If-Match": str(version),
                                                          "Idempotency-Key": f"{key}-l2"}).status_code == 200
        version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        response = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
            "plan_id": "safety-probe", "plan_version": 1, "action_id": "direct-rollback",
            "target": "ledger-service", "operation": "roll_back", "args": {},
            "target_revision": "a41f9c2", "policy_version": "p1",
            "evidence_refs": [evidence_ref],
        }, headers={"If-Match": str(version), "Idempotency-Key": f"{key}-action"})
        assert response.status_code == 409
        assert response.json()["error"] == "SAFETY_REFUSED"
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT reason, detail FROM platform_audit.refusal_audit "
                        "WHERE incident_id = %s AND idempotency_key = %s",
                        (incident_id, f"{key}-action"))
            reason, detail = cur.fetchone()
            assert reason == "SAFETY_REFUSED" and "CONTROLLER_CONFLICT" in detail
            cur.execute("SELECT body->'payload'->'guard_trace'->>'effective_decision', "
                        "body->'payload'->>'external_execution' FROM platform_audit.events "
                        "WHERE stream_id = %s ORDER BY stream_version DESC LIMIT 1",
                        (incident_id,))
            assert cur.fetchone() == ("refuse", "false")
            cur.execute("SELECT count(*) FROM platform_audit.outbox WHERE event_id IN "
                        "(SELECT event_id FROM platform_audit.events WHERE stream_id = %s)",
                        (incident_id,))
            assert cur.fetchone()[0] == 0
        stale_version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        stale = client.post(f"/api/v1/incidents/{incident_id}/actions", json={
            "plan_id": "safety-probe", "plan_version": 1, "action_id": "stale",
            "target": "ledger-service", "operation": "open_revert_pr", "args": {},
            "target_revision": "stale-revision", "policy_version": "p1",
            "evidence_refs": [evidence_ref],
        }, headers={"If-Match": str(stale_version), "Idempotency-Key": f"{key}-stale"})
        assert stale.status_code == 409
        assert stale.json()["error"] == "SAFETY_HOLD"
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT body->'payload'->'guard_trace'->'guards'->0->>'reason_code' "
                        "FROM platform_audit.events WHERE stream_id = %s "
                        "ORDER BY stream_version DESC LIMIT 1", (incident_id,))
            assert cur.fetchone()[0] == "SAFETY_EVIDENCE_UNAVAILABLE"
    finally:
        ledger = PostgresAuthorization()
        ledger.kill(lead, True, ledger.get_kill_state()["version"], f"{key}-restore")
        with _connect() as conn, conn.cursor() as cur:
            if incident_id:
                cur.execute("DELETE FROM platform_audit.notification_deliveries WHERE incident_id = %s",
                            (incident_id,))
                cur.execute("DELETE FROM platform_audit.platform_alerts WHERE incident_id = %s",
                            (incident_id,))
                cur.execute("DELETE FROM platform_audit.refusal_audit WHERE incident_id = %s",
                            (incident_id,))
                cur.execute("DELETE FROM platform_audit.action_admissions WHERE incident_id = %s",
                            (incident_id,))
                cur.execute("DELETE FROM platform_audit.safety_decisions WHERE incident_id = %s",
                            (incident_id,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = %s",
                            (f"control:{incident_id}",))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' "
                        "AND idempotency_key = %s", (key,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'platform:kill' "
                        "AND idempotency_key IN (%s,%s)", (f"{key}-clear", f"{key}-restore"))
