"""R14 corrections share the incident audit stream and survive API restarts."""

from uuid import uuid4

from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.api.app import create_app
from backend.contracts import Actor, ActorRole, EventType


def test_authorized_correction_is_durable_scoped_and_idempotent():
    _install_schema()
    actor = Actor("r14-reviewer", ActorRole.SRE_LEAD)
    key = f"r14-{uuid4()}"
    client = TestClient(create_app(actor_provider=lambda _r: actor,
                                   trusted_subjects=frozenset({actor.subject})))
    incident_id = None
    try:
        run = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        before_events = PostgresAuditStore().read(incident_id)
        ref = before_events[0].evidence_refs[0]
        version = before_events[-1].stream_version
        body = {"before": {"candidate": "old"}, "after": {"candidate": "reviewed"},
                "evidence_refs": [ref], "rationale": "Operator checked the source metric",
                "feature_signature": "route:/v1/payments/charge"}
        path = f"/api/v1/incidents/{incident_id}/corrections"
        rejected = client.post(path, json={**body, "evidence_refs": ["unknown-ref"]},
                               headers={"If-Match": str(version),
                                        "Idempotency-Key": f"{key}-invalid"})
        assert rejected.status_code == 400
        manager = Actor("r14-manager", ActorRole.MANAGER)
        read_only = TestClient(create_app(actor_provider=lambda _r: manager,
                                          trusted_subjects=frozenset({manager.subject})))
        assert read_only.post(path, json=body, headers={
            "If-Match": str(version), "Idempotency-Key": f"{key}-manager",
        }).status_code == 403
        recorded = client.post(path, json=body, headers={"If-Match": str(version),
                                                         "Idempotency-Key": f"{key}-correction"})
        assert recorded.status_code == 200, recorded.text
        assert recorded.json()["version"] == version + 1
        restarted = TestClient(create_app(actor_provider=lambda _r: actor,
                                           trusted_subjects=frozenset({actor.subject})))
        repeated = restarted.post(path, json=body, headers={"If-Match": str(version),
                                                           "Idempotency-Key": f"{key}-correction"})
        assert repeated.status_code == 200 and repeated.json()["replayed"] is True
        conflict = restarted.post(path, json={**body, "rationale": "Changed rationale"},
                                  headers={"If-Match": str(version),
                                           "Idempotency-Key": f"{key}-correction"})
        assert conflict.status_code == 409
        items = restarted.get(path).json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["actor"] == {"subject": actor.subject, "role": actor.role.value}
        assert item["run_id"] == run["id"]
        assert item["evidence_refs"] == [ref]
        correction = item["correction"]
        assert correction["scope"]["service"] == "payments-api"
        assert correction["reviewer"] == actor.subject
        assert correction["rationale"] == body["rationale"]
        assert correction["before"] == body["before"] and correction["after"] == body["after"]
        assert correction["feature_signature"] == body["feature_signature"]
        assert correction["valid_from"] and item["recorded_at"]
        events = PostgresAuditStore().read(incident_id)
        assert len([e for e in events if e.event_type is EventType.ATTRIBUTION_CORRECTED
                    and e.payload.get("id") == correction["id"]]) == 1
        assert restarted.get(f"/api/v1/history/{incident_id}").json()["items"][-1]["event_type"] == "attribution_corrected"
    finally:
        if incident_id:
            with _connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key = %s",
                            (f"correction:{incident_id}",))
                cur.execute("DELETE FROM platform_audit.reservations "
                            "WHERE scope_key = 'replay-intake' AND idempotency_key = %s", (key,))
                cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s)",
                            (f"pipeline:{incident_id}", f"correction:{incident_id}"))
                cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
                cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))
