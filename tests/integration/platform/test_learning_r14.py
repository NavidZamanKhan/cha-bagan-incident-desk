"""Exercise R14 against PostgreSQL using two independent HTTP server processes."""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from psycopg import sql

from backend.adapters.changes.fixture_adapter import FixtureChangeEventAdapter
from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.api.app import create_app
from backend.application.agent_bridge import build_fixture_queries
from backend.application.pipeline import PipelineComponents
from backend.application.sli_bridge import build_signals_sli_callables
from backend.contracts import Queries
from backend.intelligence.evidence.correlator import correlate

DATASET = "corrected/scenario-A.compact.json"


def demo_app():
    """Test composition of Sakib's seam with Akib's real correlator and adapters."""
    fixture = json.loads((Path("fixtures") / DATASET).read_text(encoding="utf-8"))
    source = build_fixture_queries(fixture, DATASET)
    normalize, evaluate = build_signals_sli_callables()
    return create_app({"signals_real": PipelineComponents(
        queries=Queries(source.metrics, source.logs, source.traces,
                        FixtureChangeEventAdapter.from_fixture_dict(fixture)),
        mode="integrated", normalize_requests=normalize, evaluate_sli=evaluate, correlate=correlate,
    )})


@contextmanager
def running_api(env):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with subprocess.Popen(
        [sys.executable, "-B", "-m", "uvicorn", "--app-dir", "tests/integration/platform",
         "test_learning_r14:demo_app", "--factory", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
    ) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if client.get("/readyz", timeout=1).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.2)
                else:
                    raise AssertionError("R14 test API did not become ready")
                yield client, process.pid
        finally:
            process.terminate()
            process.wait(timeout=15)


def replay(client):
    response = client.post("/api/v1/runs", json={"dataset_ref": DATASET},
                           headers={"Idempotency-Key": f"r14-replay-{uuid4()}"}, timeout=25)
    assert response.status_code == 202, response.text
    assert response.json()["pipeline"]["remediation_enabled"] is False
    return response.json()["incident_id"]


@pytest.fixture
def review_database(monkeypatch):
    name = f"r14_test_{uuid4().hex}"
    with _connect() as admin:
        admin.autocommit = True
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            monkeypatch.setenv("CHA_BAGAN_PG_DATABASE", name)
            yield
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def test_correction_persists_across_api_process_restarts(tmp_path, review_database):
    _install_schema()
    token, manager_token = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
    principals = tmp_path / "principals.json"
    principals.write_text(json.dumps({"principals": [
        {"subject": subject, "role": role, "token_sha256": hashlib.sha256(raw.encode()).hexdigest()}
        for subject, role, raw in (("r14-reviewer", "sre_lead", token),
                                   ("r14-observer", "manager", manager_token))
    ]}), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key not in {
        "CHA_BAGAN_OTLP_ENDPOINT", "CHA_BAGAN_NOTIFICATION_WEBHOOK_URL",
        "CHA_BAGAN_NOTIFICATION_SINK_PATH", "CHA_BAGAN_EVALUATION_LABELS_FILE",
    }}
    # uvicorn imports the default app before calling the test factory. Use an existing
    # profile in the environment and let the test factory choose its composition.
    env.update(CHA_BAGAN_STORE_BACKEND="postgres", CHA_BAGAN_PIPELINE_PROFILE="signals_real",
               CHA_BAGAN_AUTH_PRINCIPALS_FILE=str(principals))
    with running_api(env) as (client, first_pid):
        assert client.get("/readyz").json()["database"] == "connected"
        assert client.get("/api/v1/controls/kill-switch").json()["kill_enabled"] is True
        first_id = replay(client)
        path = f"/api/v1/incidents/{first_id}"
        initial = client.get(f"{path}/learning").json()
        review = initial["learning_review"]
        assert review["evidence_path_valid"] is True, review
        assert review["correction_ref"] is None
        baseline = next(option for option in review["options"] if option["ref"] == review["baseline_ref"])
        preferred = next(option for option in review["options"] if option["gap"] == "TRACE_NOT_FOUND")
        assert preferred != baseline
        history_url = f"/api/v1/history/{first_id}"
        before = client.get(history_url, headers={"Authorization": f"Bearer {token}"}).json()["items"]
        body = {"before_ref": baseline["ref"], "after_ref": preferred["ref"],
                "rationale": "The missing request trace leaves the error mechanism unresolved.",
                "evidence_refs": preferred["evidence_refs"]}
        headers = {"Authorization": f"Bearer {token}", "If-Match": str(initial["incident_version"]),
                   "Idempotency-Key": f"r14-learn-{uuid4()}"}
        endpoint = f"{path}/corrections"
        assert client.post(endpoint, json=body, headers={**headers, "Authorization": ""}).status_code == 403
        assert client.post(endpoint, json=body, headers={**headers,
                           "Authorization": f"Bearer {manager_token}"}).status_code == 403
        assert client.post(endpoint, json={**body, "evidence_refs": ["ev-foreign"]}, headers=headers).status_code == 422
        assert client.post(endpoint, json=body, headers={**headers, "If-Match": "1"}).status_code == 409
        response = client.post(endpoint, json=body, headers=headers)
        assert response.status_code == 201, response.text
        correction = response.json()
        duplicate = client.post(endpoint, json=body, headers=headers)
        assert duplicate.status_code == 201 and duplicate.json() == correction
        conflict = client.post(endpoint, json={**body, "rationale": "Different request"}, headers=headers)
        assert conflict.status_code == 409
        after = client.get(history_url, headers={"Authorization": f"Bearer {token}"}).json()["items"]
        assert [event for event in after if event["event_id"] != correction["id"]] == before
        assert len(after) == len(before) + 1

    with running_api(env) as (client, second_pid):
        assert second_pid != first_pid
        assert client.post(endpoint, json=body, headers=headers).json() == correction
        pir = client.get(f"{path}/review").json()
        assert [item["id"] for item in pir["corrections"]] == [correction["id"]]
        assert set(correction["evidence_refs"]).issubset(pir["evidence_refs"])
        assert pir["verification"] is None
        second_id = replay(client)
        result = client.post(f"/api/v1/incidents/{second_id}/investigate",
                             headers={"Authorization": f"Bearer {token}"}, timeout=25)
        assert result.status_code == 200, result.text
        later = result.json()["learning_review"]
        assert later["correction_ref"] == correction["id"]
        assert later["selected_ref"] != later["baseline_ref"]
        assert next(item for item in later["options"] if item["ref"] == later["selected_ref"])["gap"] == preferred["gap"]
        later_events = client.get(f"/api/v1/history/{second_id}",
                                  headers={"Authorization": f"Bearer {token}"}).json()["items"]
        reuse = [event for event in later_events if event["event_type"] == "correction_reused"]
        assert len(reuse) == 1
        assert reuse[0]["payload"]["correction_ref"] == correction["id"]
        assert set(reuse[0]["evidence_refs"]).isdisjoint(correction["evidence_refs"])
        assert not {"cause_attributed", "approval_decided", "action_executed"}.intersection(
            event["event_type"] for event in later_events)
        assert client.get("/api/v1/controls/kill-switch").json()["kill_enabled"] is True
        metrics = client.get("/api/v1/evaluation").json()["metrics"]
        assert metrics["attribution_precision"] is None
        assert metrics["correct_abstention_rate"] is None
        supersession = {
            "before_ref": preferred["ref"], "after_ref": baseline["ref"],
            "rationale": "Restore the original priority for this scope.",
            "evidence_refs": baseline["evidence_refs"], "supersedes": correction["id"],
        }
        latest_version = client.get(f"{path}/learning").json()["incident_version"]
        superseded = client.post(endpoint, json=supersession, headers={
            **headers, "If-Match": str(latest_version), "Idempotency-Key": f"r14-revise-{uuid4()}",
        })
        assert superseded.status_code == 201, superseded.text
        third_id = replay(client)
        after_supersession = client.get(f"/api/v1/incidents/{third_id}/learning").json()["learning_review"]
        assert after_supersession["selected_ref"] == after_supersession["baseline_ref"]
        assert after_supersession["correction_ref"] is None
        print(f"R14 demo {first_id} -> {second_id}, {baseline['gap']} -> {preferred['gap']}, {correction['id']}")
