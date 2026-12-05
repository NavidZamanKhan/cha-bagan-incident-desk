"""Export real pipeline output as frontend mock data.

Runs each corrected scenario through the actual backend (signals_real profile, in-memory store)
and saves what the API returns: the run, the incident view, its history, and the measured SLI.
Nothing is typed by hand, so Mock mode shows exactly what the backend computes.

Usage (from the repo root, with the project venv):
    .venv\\Scripts\\python.exe tools\\export_mock_scenarios.py
Writes docs/contracts/mocks/generated/scenario-<X>.json for every scenario in the catalog.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "docs" / "contracts" / "mocks" / "generated"

os.environ["CHA_BAGAN_STORE_BACKEND"] = "memory"
os.environ["CHA_BAGAN_PIPELINE_PROFILE"] = "signals_real"
os.environ.pop("CHA_BAGAN_SLO_CONFIG_PATH", None)
os.environ.pop("CHA_BAGAN_OTLP_ENDPOINT", None)

from fastapi.testclient import TestClient  # noqa: E402

from backend.api.app import create_app  # noqa: E402
from backend.contracts import Actor, ActorRole  # noqa: E402


def main() -> int:
    lead = Actor("mock-export-lead", ActorRole.SRE_LEAD)
    app = create_app(actor_provider=lambda _r: lead, trusted_subjects=frozenset({lead.subject}))
    OUT.mkdir(parents=True, exist_ok=True)
    written = []
    with TestClient(app) as client:
        catalog = client.get("/api/v1/scenarios").json()
        for item in catalog["scenarios"]:
            sid, ref = item["id"], item["dataset_ref"]
            run = client.post("/api/v1/runs", json={"dataset_ref": ref, "reading": catalog.get("reading", "corrected")})
            if run.status_code != 202:
                print(f"  {sid}: run failed HTTP {run.status_code}: {run.text[:200]}")
                continue
            run_body = run.json()
            incident_id = run_body.get("incident_id")
            incident = history = sli = None
            if incident_id:
                incident = client.get(f"/api/v1/incidents/{incident_id}").json()
                history = client.get(f"/api/v1/history/{incident_id}").json()["items"]
                observe = next((e for e in history if e.get("payload", {}).get("stage") == "observe"), None)
                sli = (observe or {}).get("payload", {}).get("summary", {}).get("sli")
            doc = {
                "generated_by": "tools/export_mock_scenarios.py (real signals_real pipeline, in-memory store)",
                "scenario": {"id": sid, "title": item.get("title"), "dataset_ref": ref},
                "run": run_body,
                "incident": incident,
                "sli": sli,
                "history": history or [],
            }
            path = OUT / f"scenario-{sid}.json"
            path.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
            written.append(sid)
            sev = (incident or {}).get("severity", "no incident")
            stop = (run_body.get("pipeline") or {}).get("termination_reason")
            print(f"  {sid}: {sev}, stopped at {stop}, sli={'yes' if sli else 'no'} -> {path.relative_to(ROOT)}")
    print(f"Wrote {len(written)} scenario file(s): {', '.join(written)}")
    return 0 if written else 1


if __name__ == "__main__":
    raise SystemExit(main())
