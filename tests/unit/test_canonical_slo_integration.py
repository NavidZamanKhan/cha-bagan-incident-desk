"""Replay the corrected incident populations through Tahmid's merged implementation."""

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.contracts import Actor, ActorRole


def _readable_app():
    lead = Actor("slo-history-lead", ActorRole.SRE_LEAD)
    return create_app(actor_provider=lambda _request: lead,
                      trusted_subjects=frozenset({lead.subject}))


@pytest.mark.parametrize(
    ("scenario", "expected_bad", "expected_total"),
    (("A", 4260, 30000), ("B", 18, 25758),
     ("F", 4260, 30000), ("G", 4260, 30000)),
)
def test_canonical_replay_populations_and_unknown_windows(
    monkeypatch, scenario, expected_bad, expected_total,
):
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    monkeypatch.delenv("CHA_BAGAN_SLO_CONFIG_PATH", raising=False)
    with TestClient(_readable_app()) as client:
        response = client.post(
            "/api/v1/runs",
            json={"dataset_ref": f"corrected/scenario-{scenario}.compact.json"},
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["pipeline"]["termination_reason"] == "ATTRIBUTOR_UNAVAILABLE"
        incident_id = body["incident_id"]
        events = client.get(f"/api/v1/history/{incident_id}").json()["items"]
        observe = next(e for e in events if e["payload"].get("stage") == "observe")
        sli = observe["payload"]["summary"]["sli"]
        assert observe["payload"]["source"] == "integrated"
        assert (sli["bad"], sli["total"]) == (expected_bad, expected_total)
        assert sli["scope"]["service"] == "payments-api"
        assert len(sli["exclusions"]) == 3
        assert len(sli["counterfactuals"]) == 4
        assert len(sli["tiers"]) == 4
        assert sli["tiers"][0]["burn_long"] is None
        assert sli["tiers"][0]["page_decision"] is (False if scenario == "B" else None)
        assert sli["budget"]["basis"] == "projected"
        view = client.get(f"/api/v1/incidents/{incident_id}").json()
        assert view["sli_refs"] == [sli["id"]]
        assert view["impact"]["users_failed_requests"] == expected_bad
        assert view["severity"] == ("SEV-2" if scenario == "B" else "SEV-1")
        impact_event = next(e for e in events if e["payload"].get("stage") == "impact")
        assert impact_event["event_type"] == "severity_changed"
        assert impact_event["evidence_refs"]
        assert view["allowed_actions"] == []


def test_slo_yaml_reaches_domain_evaluator_and_run_version(monkeypatch, tmp_path):
    path = tmp_path / "slo.yaml"
    path.write_text("config_version: custom-v1\nobjective: 0.995\n", encoding="utf-8")
    monkeypatch.setenv("CHA_BAGAN_STORE_BACKEND", "memory")
    monkeypatch.setenv("CHA_BAGAN_PIPELINE_PROFILE", "signals_real")
    monkeypatch.setenv("CHA_BAGAN_SLO_CONFIG_PATH", str(path))
    with TestClient(_readable_app()) as client:
        response = client.post(
            "/api/v1/runs", json={"dataset_ref": "corrected/scenario-A.compact.json"},
        )
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["config_version"] == "custom-v1"
        events = client.get(f"/api/v1/history/{body['incident_id']}").json()["items"]
        observe = next(e for e in events if e["payload"].get("stage") == "observe")
        sli = observe["payload"]["summary"]["sli"]
        assert sli["objective"] == 0.995
        assert sli["config_version"] == "custom-v1"
