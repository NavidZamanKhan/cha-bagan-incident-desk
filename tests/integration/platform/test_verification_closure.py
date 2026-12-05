"""PostgreSQL integration tests for Step 12 verification, Scenario M, closure, and reopen."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.adapters.persistence._postgres import _connect, _install_schema
from backend.adapters.persistence.authorization import PostgresAuthorization
from backend.api.app import create_app
from backend.application.postfix_live import LivePostFixSource
from backend.application.verification import PostFixEvidence, PostFixSample
from backend.contracts import (
    Actor,
    ActorRole,
    CommandRequest,
    DataQuality,
    EventType,
    Gap,
    LogRecord,
    MetricPoint,
    MetricSeries,
    Page,
    ReceiptStatus,
    Result,
    SeriesSet,
    SyncObservation,
    TimeWindow,
    canonical_payload_digest,
)


class _LiveLogs:
    def __init__(self, errors: int = 0, outage: bool = False):
        self.errors = errors
        self.outage = outage

    def search(self, spec, window, cursor, context):
        if self.outage:
            return Result(gap=Gap("LOG_UNAVAILABLE", "test", True, "outage"))
        start = datetime.fromisoformat(window.start)
        records = tuple(LogRecord(
            id=f"log-{start.isoformat()}-{i}", run_id=context.run_id,
            source_ref=f"test:{start.isoformat()}:{i}",
            observed_at=(start + timedelta(seconds=i)).isoformat(),
            severity="info", body="request", request_id=f"{start.isoformat()}:{i}",
            attributes={"service": spec.scope.service, "route": spec.scope.route or "/v1/payments/charge",
                        "outcome": "error" if i < self.errors else "success"},
        ) for i in range(10) if start.second == 0)
        return Result(value=Page(records))


class _LiveMetrics:
    def __init__(self, errors: int = 0, outage: bool = False):
        self.errors = errors
        self.outage = outage

    def range(self, spec, context):
        if self.outage:
            return Result(gap=Gap("METRIC_UNAVAILABLE", "test", True, "outage"))
        count = self.errors if spec.metric_name == "http_requests_errors_total" else 10
        series = MetricSeries(spec.metric_name, "counter", {"run_id": context.run_id},
                              (MetricPoint(spec.window.end, float(count)),), 60, 1.0)
        return Result(value=SeriesSet((series,), spec.window, DataQuality.MEASURED))


@pytest.mark.parametrize("variant", ("success", "scenario-m", "logs-outage", "metrics-outage", "wrong-provenance"))
def test_live_postfix_authority_and_closure(variant):
    _install_schema()
    lead = Actor("live-lead", ActorRole.SRE_LEAD)
    ledger = PostgresAuthorization()
    errors = 1 if variant == "scenario-m" else 0
    source = LivePostFixSource(_LiveMetrics(errors, variant == "metrics-outage"),
                               _LiveLogs(errors, variant == "logs-outage"))

    def live_source(incident_id, run, action, scope):
        evidence = source(incident_id, run, action, scope)
        if variant == "wrong-provenance" and evidence is not None:
            return replace(evidence, action_receipt_digest="wrong-digest")
        return evidence

    def sync_source(_incident_id, _run, action):
        return SyncObservation(action.payload["target"], action.payload["desired_sha"],
                               action.payload["desired_sha"], True, datetime.now(UTC).isoformat())

    client = TestClient(create_app(actor_provider=lambda _r: lead,
                                   trusted_subjects=frozenset({lead.subject}),
                                   live_post_fix_source=live_source,
                                   trusted_sync_source=sync_source))
    key = f"live-postfix-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        _advance_to_verifying(ledger, incident_id, run["id"], lead, "eff-live")
        with _connect() as conn, conn.cursor() as cur:
            ledger._append(cur, incident_id, run["id"], lead, EventType.ACTION_EXECUTED,
                           {"effect_key": "eff-live", "simulated": False,
                            "external_execution": True, "target": "ledger-service",
                            "provider_ref": "server-receipt", "desired_sha": "sha-good",
                            "applied_at": (datetime.now(UTC) - timedelta(minutes=6)).isoformat()})
        verified = client.post(f"/api/v1/incidents/{incident_id}/verification",
                               json={"action_ref": "eff-live", "target": "client-spoof",
                                     "sync_observation": _sync_payload(),
                                     "post_effect_sli": _samples_payload()},
                               headers={"Idempotency-Key": f"{key}-verify"})
        assert verified.status_code == 200, verified.text
        body = verified.json()
        if variant == "success":
            assert body["disposition"] == "pass", (body["remaining_gap"], body["sli_refs"])
            view = client.get(f"/api/v1/incidents/{incident_id}").json()
            closed = client.post(f"/api/v1/incidents/{incident_id}/closure",
                                 json={"verified_ref": body["id"], "rationale": "Live post-fix recovered"},
                                 headers={"If-Match": str(view["version"]),
                                          "Idempotency-Key": f"{key}-close"})
            assert closed.status_code == 200, closed.text
            with _connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT provenance FROM platform_audit.verifications WHERE incident_id = %s "
                            "ORDER BY recorded_at DESC LIMIT 1", (incident_id,))
                provenance = cur.fetchone()[0]
            assert provenance["action_receipt_digest"]
            assert provenance["metric_digest"]
        else:
            assert body["disposition"] == ("hold" if variant == "scenario-m" else "unknown"), body
            view = client.get(f"/api/v1/incidents/{incident_id}").json()
            closed = client.post(f"/api/v1/incidents/{incident_id}/closure",
                                 json={"verified_ref": body["id"], "rationale": "Not verified"},
                                 headers={"If-Match": str(view["version"]),
                                          "Idempotency-Key": f"{key}-close"})
            assert closed.status_code == 409
    finally:
        _cleanup_incident(incident_id)


def _advance_to_verifying(ledger: PostgresAuthorization, incident_id: str, run_id: str,
                          actor: Actor, effect_key: str) -> None:
    with _connect() as conn, conn.cursor() as cur:
        ledger._append(cur, incident_id, run_id, actor, EventType.CAUSE_ATTRIBUTED,
                       {"entity": "ledger-service"})
        ledger._append(cur, incident_id, run_id, actor, EventType.ACTION_EXECUTED,
                       {"effect_key": effect_key, "simulated": True})
        ledger._append(cur, incident_id, run_id, actor, EventType.CONTROL_CHANGED,
                       {"lifecycle": "VERIFYING"})


def _samples_payload(bad_per_minute: int = 0) -> list[dict]:
    return [
        {
            "window_start": f"2026-12-03T02:{minute:02d}:00+06:00",
            "window_end": f"2026-12-03T02:{minute + 1:02d}:00+06:00",
            "request_observations": [
                {"timestamp": second, "route": "/v1/payments/charge",
                 "service": "payments-api", "outcome": "error" if second < bad_per_minute
                 else "success", "attempt_number": 1, "is_canary": False,
                 "mesh_rejected": False}
                for second in range(10)
            ],
        }
        for minute in (5, 6, 7)
    ]


def _fixture_source(bad_per_minute: int = 0, variant: str = "valid"):
    def source(_incident_id, run, action_ref):
        if variant == "source-error":
            raise RuntimeError("post-fix adapter unavailable")
        samples = tuple(
            PostFixSample(TimeWindow(item["window_start"], item["window_end"]),
                          tuple(item["request_observations"]))
            for item in _samples_payload(bad_per_minute)
        )
        digest = canonical_payload_digest({"samples": [
            {"window": asdict(item.window), "rows": item.rows} for item in samples
        ]})
        evidence = PostFixEvidence(
            run_id=run.id, action_ref=action_ref, source="fixture-replay",
            source_ref=f"fixture:{run.dataset_ref}:post-fix",
            fixture_hash=run.source_hash, observed_at=datetime.now(UTC).isoformat(),
            source_digest=digest, samples=samples,
        )
        if variant == "stale":
            return replace(evidence, observed_at=(datetime.now(UTC) - timedelta(minutes=6)).isoformat())
        if variant == "fabricated":
            return replace(evidence, source_digest="fabricated")
        if variant == "wrong-fixture":
            return replace(evidence, fixture_hash="wrong-fixture-hash")
        if variant == "wrong-action":
            return replace(evidence, action_ref="wrong-action")
        if variant == "stale-window":
            old = PostFixSample(TimeWindow("2026-12-03T01:00:00Z", "2026-12-03T01:01:00Z"),
                                samples[0].rows)
            stale_samples = (old, *samples[1:])
            return replace(evidence, samples=stale_samples, source_digest=canonical_payload_digest({
                "samples": [{"window": asdict(item.window), "rows": item.rows}
                            for item in stale_samples],
            }))
        return evidence
    return source


def _sync_payload() -> dict:
    return {"target": "ledger-service", "desired_sha": "sha-good",
            "applied_sha": "sha-good", "synced": True}


@pytest.mark.parametrize("variant", (
    "missing", "source-error", "stale", "stale-window", "fabricated",
    "wrong-fixture", "wrong-action",
))
def test_client_rows_cannot_authorize_closure_without_trusted_postfix_provenance(variant):
    _install_schema()
    lead = Actor("provenance-lead", ActorRole.SRE_LEAD)
    source = None if variant == "missing" else _fixture_source(variant=variant)
    client = TestClient(create_app(
        actor_provider=lambda _r: lead, trusted_subjects=frozenset({lead.subject}),
        post_fix_source=source,
    ))
    key = f"provenance-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        _advance_to_verifying(PostgresAuthorization(), incident_id, run["id"], lead, "eff-proof")
        verified = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={"action_ref": "eff-proof", "target": "ledger-service",
                  "sync_observation": _sync_payload(),
                  "post_effect_sli": _samples_payload()},
            headers={"Idempotency-Key": f"{key}-verification"},
        )
        assert verified.status_code == 200
        assert verified.json()["disposition"] == "unknown"
        assert verified.json()["remaining_gap"] == "POST_FIX_PROVENANCE_UNAVAILABLE"
        version = client.get(f"/api/v1/incidents/{incident_id}").json()["version"]
        closed = client.post(
            f"/api/v1/incidents/{incident_id}/closure",
            json={"verified_ref": verified.json()["id"], "rationale": "untrusted rows"},
            headers={"If-Match": str(version), "Idempotency-Key": f"{key}-closure"},
        )
        assert closed.status_code == 409
        assert closed.json()["error"] == "VERIFICATION_REQUIRED"
    finally:
        _cleanup_incident(incident_id)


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

    client = TestClient(create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject}),
        post_fix_source=_fixture_source(bad_per_minute=1),
    ))
    key = f"scen-m-{uuid4()}"
    incident_id = None
    try:
        run = client.post("/api/v1/runs",
                          json={"dataset_ref": "corrected/scenario-A.compact.json"},
                          headers={"Idempotency-Key": key}).json()
        incident_id = run["incident_id"]
        _advance_to_verifying(ledger, incident_id, run["id"], lead, "eff-m-1")

        ver_resp = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={"action_ref": "eff-m-1", "target": "payments-api",
                  "sync_observation": _sync_payload(),
                  "post_effect_sli": _samples_payload(bad_per_minute=1)},
            headers={"Idempotency-Key": f"{key}-ver"},
        )
        assert ver_resp.status_code == 200
        v_body = ver_resp.json()
        assert v_body["cause_removed"] is True
        assert v_body["symptom_resolved"] is False
        assert v_body["disposition"] == "hold"
        assert v_body["remaining_gap"] == "CAUSE_REMOVED_SYMPTOM_PERSISTS"

        # IncidentView projects Scenario M's authoritative hold.
        view = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert view["verification"]["disposition"] == "hold"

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

    authed_app = create_app(
        actor_provider=lambda _r: lead,
        trusted_subjects=frozenset({lead.subject, "agent-local"}),
        post_fix_source=_fixture_source(),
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

        _advance_to_verifying(ledger, incident_id, run["id"], lead, "eff-pass-1")
        with _connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT body->>'event_type', body->'payload'->>'effect_key' "
                        "FROM platform_audit.events WHERE stream_id = %s "
                        "AND body->'payload' ? 'effect_key'", (incident_id,))
            assert cur.fetchall() == [("action_executed", "eff-pass-1")]
        ver1_response = client.post(
            f"/api/v1/incidents/{incident_id}/verification",
            json={
                "action_ref": "eff-pass-1",
                "target": "ledger-service",
                "sync_observation": _sync_payload(),
                "post_effect_sli": _samples_payload(),
                "require_sync": True,
            },
            headers={"Idempotency-Key": f"{key}-ver-1"},
        )
        assert ver1_response.status_code == 200, ver1_response.json()
        ver1 = ver1_response.json()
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
        _advance_to_verifying(ledger, incident_id, run["id"], lead, "eff-pass-2")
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
                  "sync_observation": _sync_payload(),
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
