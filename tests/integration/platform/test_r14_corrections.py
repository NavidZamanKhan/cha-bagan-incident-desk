"""Production bearer and PostgreSQL path for R14 operator corrections."""

import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import PostgresAuditStore, _connect, _install_schema
from backend.api.app import create_app
from backend.application.corrections import correction_from_event
from backend.application.intake import project_incident
from backend.contracts import Actor, ActorRole, EventType


@pytest.fixture
def correction_case(tmp_path, monkeypatch):
    _install_schema()
    tokens = {name: secrets.token_urlsafe(40) for name in ("sre", "service", "other", "mesh", "manager")}
    principals = [
        {"subject": name, "role": role, "token_sha256": hashlib.sha256(tokens[name].encode()).hexdigest(), **grants}
        for name, role, grants in (
            ("sre", "sre_lead", {}),
            ("service", "service_owner", {"owned_services": ["payments-api"]}),
            ("other", "service_owner", {"owned_services": ["other-service"]}),
            ("mesh", "mesh_owner", {}),
            ("manager", "manager", {}),
        )
    ]
    identity_file = tmp_path / "principals.json"
    identity_file.write_text(json.dumps({"principals": principals}), encoding="utf-8")
    monkeypatch.setenv("CHA_BAGAN_AUTH_PRINCIPALS_FILE", str(identity_file))
    key = f"r14-{uuid4()}"
    client = TestClient(create_app())
    run = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"},
                      headers={"Idempotency-Key": key}).json()
    incident_id = run["incident_id"]
    store = PostgresAuditStore(project_incident)
    events = store.read(incident_id)
    ref = events[0].evidence_refs[0]
    latest = events[-1]
    linked = replace(latest, event_id=f"evt-{uuid4()}", stream_version=latest.stream_version + 1,
                     event_type=EventType.EVIDENCE_LINKED, actor=Actor("pipeline", ActorRole.SYSTEM),
                     payload={"source": "integrated", "simulated": False,
                              "evidence_provenance": [{"id": ref, "quality": "measured",
                                                       "raw_digest": "source-digest"}]},
                     evidence_refs=(ref,))
    foreign_ref = f"ev-foreign-{uuid4()}"
    foreign = replace(linked, event_id=f"evt-{uuid4()}",
                      stream_version=linked.stream_version + 1, run_id=f"foreign-{uuid4()}",
                      payload={"source": "integrated", "simulated": False,
                               "evidence_provenance": [{"id": foreign_ref, "quality": "measured",
                                                        "raw_digest": "foreign-digest"}]},
                      evidence_refs=(foreign_ref,))
    proposal = replace(linked, event_id=f"evt-{uuid4()}", stream_version=foreign.stream_version + 1,
                       event_type=EventType.CAUSE_ATTRIBUTED, actor=Actor("agent", ActorRole.AGENT),
                       payload={"provisional_proposal": True, "entity": "payments-api",
                                "mechanism": "old-mechanism", "field": "pool",
                                "evidence_refs": [ref, foreign_ref]}, evidence_refs=())
    store.commit(incident_id, latest.stream_version, (linked, foreign, proposal))
    body = {"proposal_ref": proposal.event_id,
            "after": {"entity": "payments-api", "mechanism": "connection_pool_overflow", "field": "pool"},
            "evidence_refs": [ref], "rationale": "Operator verified the source metric"}
    path = f"/api/v1/incidents/{incident_id}/corrections"

    def headers(name="sre", *, version=None, retry_key=None):
        result = {"Authorization": f"Bearer {tokens[name]}"}
        if version is not None:
            result["If-Match"] = str(version)
            result["Idempotency-Key"] = retry_key or f"{key}-correction"
        return result

    try:
        yield client, store, run, path, body, headers, proposal.stream_version, ref, foreign_ref
    finally:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM platform_audit.command_attempts WHERE scope_key = %s",
                        (f"correction:{incident_id}",))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key = 'replay-intake' AND idempotency_key = %s",
                        (key,))
            cur.execute("DELETE FROM platform_audit.reservations WHERE scope_key IN (%s,%s)",
                        (f"pipeline:{incident_id}", f"correction:{incident_id}"))
            cur.execute("DELETE FROM platform_audit.events WHERE stream_id = %s", (incident_id,))
            cur.execute("DELETE FROM platform_audit.streams WHERE stream_id = %s", (incident_id,))


def test_authenticated_correction_replays_and_rebuilds_attribution(correction_case):
    client, store, run, path, body, headers, version, ref, _foreign_ref = correction_case
    assert client.get(path).status_code == 403
    assert client.get(f"/api/v1/history/{run['incident_id']}").status_code == 403
    assert client.get(path, headers=headers("manager")).status_code == 403
    assert client.post(path, json=body, headers=headers("other", version=version)).status_code == 403
    assert client.post(path, json=body, headers=headers("mesh", version=version)).status_code == 403
    assert client.post(path, json={**body, "evidence_refs": ["unknown-ref"]},
                       headers=headers(version=version, retry_key=f"bad-{uuid4()}")).status_code == 400
    recorded = client.post(path, json=body, headers=headers("service", version=version))
    assert recorded.status_code == 200, recorded.text
    restarted = TestClient(create_app())
    replay = restarted.post(path, json=body, headers=headers("service", version=version))
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert replay.json()["command_id"] == recorded.json()["command_id"]
    changed = restarted.post(path, json={**body, "rationale": "changed"},
                             headers=headers("service", version=version))
    assert changed.status_code == 409
    item = restarted.get(path, headers=headers("service")).json()["items"][0]
    assert item["actor"]["subject"] == "service"
    assert item["run_id"] == run["id"] and item["evidence_refs"] == [ref]
    correction = correction_from_event(store.read(run["incident_id"])[-1])
    assert correction.before["proposal_ref"] == body["proposal_ref"]
    assert correction.reviewer == "service" and correction.feature_signature
    assert correction.valid_from and correction.rationale == body["rationale"]
    rebuilt = store.load_projection(run["incident_id"])
    assert rebuilt.attribution.correction_ref == correction.id
    assert rebuilt.attribution.ranked_candidates.candidates[0].mechanism == body["after"]["mechanism"]
    assert restarted.get(f"/api/v1/incidents/{run['incident_id']}").json()["attribution"] is None
    assert restarted.get(f"/api/v1/incidents/{run['incident_id']}",
                         headers=headers("service")).json()["attribution"]["correction_ref"] == correction.id
    assert restarted.get(f"/api/v1/history/{run['incident_id']}",
                         headers=headers("other")).status_code == 403


def test_concurrent_retries_and_cross_run_evidence_fail_closed(correction_case):
    client, store, run, path, body, headers, version, _ref, foreign_ref = correction_case
    assert client.post(path, json={**body, "evidence_refs": [foreign_ref]},
                       headers=headers(version=version, retry_key=f"foreign-{uuid4()}")).status_code == 400
    assert client.post(path, json={**body, "before": {"spoofed": True}},
                       headers=headers(version=version, retry_key=f"spoof-{uuid4()}")).status_code == 400

    def submit(_):
        with TestClient(create_app()) as worker:
            response = worker.post(path, json=body, headers=headers(version=version))
            return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(submit, range(6)))
    assert all(status == 200 for status, _ in outcomes), outcomes
    assert sum(not item["replayed"] for _, item in outcomes) == 1
    assert len({item["command_id"] for _, item in outcomes}) == 1
    assert len([e for e in store.read(run["incident_id"])
                if e.event_type is EventType.ATTRIBUTION_CORRECTED]) == 1
