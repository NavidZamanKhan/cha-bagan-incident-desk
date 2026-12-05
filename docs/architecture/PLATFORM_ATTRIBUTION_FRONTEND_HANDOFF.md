# Attribution and dependency graph API handoff

The platform persists Akib's actual attributor output and the correlated DependencyGraph as canonical events. Tahmid can read them from `GET /api/v1/incidents/{incident_id}` with a trusted bearer session and incident scope. `GET /api/v1/history/{incident_id}` gives the ordered source events, including `change_records`, `dependency_graph`, `evidence_gaps`, `cause_attributed`, and `plan_proposed`. `GET /api/v1/runs/{run_id}` gives the eight-stage pipeline progress. `GET /api/v1/incidents/{incident_id}/slo` gives measured SLI and budget data.

The incident response adds `dependency_graph: {nodes, edges} | null` alongside the existing IncidentView fields. Its `attribution` is the canonical Attribution object: `decision`, `ranked_candidates.candidates`, `ranked_candidates.ranking_basis`, `findings`, `reason`, `alternative`, `reviewer`, and `correction_ref`. Each candidate can carry `mechanism`, `entity`, `fields`, `score`, `features`, `support`, `against`, and `missing`. `score` is an uncalibrated relative ranking, **not a probability**. Candidate `fields[].evidence_refs` and `findings[].evidence_refs` point to the run's evidence. `plans[]` contains the pending canonical recovery plan and proposed actions. The top candidate is a proposed cause, never an automatically confirmed one.

Illustrative redacted shape; values and candidate count vary by run:

```json
{
  "incident_id": "[REDACTED]",
  "attribution": {
    "decision": "proposed",
    "ranked_candidates": {
      "ranking_basis": "deterministic ordinal ranking; not a probability",
      "candidates": [{
        "mechanism": "[derived mechanism]",
        "entity": "DestinationRule/[target]",
        "fields": [{"field": "[field]", "change_ref": "[source reference]", "evidence_refs": ["[evidence ID]"]}],
        "score": 1.0,
        "support": ["[supporting observation]"],
        "against": [],
        "missing": []
      }]
    },
    "reason": "[causal explanation]"
  },
  "dependency_graph": {"nodes": [{"id": "[node ID]"}], "edges": []},
  "plans": [{"approval_state": "pending", "actions": []}],
  "gaps": ["[optional or blocking source code]"]
}
```

Display `decision: proposed` as awaiting human review. A pending plan and an approval do not mean execution is permitted. The generated run is presently held by `CONTROLLER_STATE_UNKNOWN`; the safe UI state is a visible safety hold with no execution claim. Unauthenticated incident reads redact attribution, graph, and plans; scoped history requires authorization. Do not infer a successful remediation from `pipeline.termination_reason: null`, because that field covers the initial attribution and planning pass only.
