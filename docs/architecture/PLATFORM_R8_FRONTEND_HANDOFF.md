# R8 SLO frontend handoff for Tahmid

Scope: the authorized `5145e6e` playground checkpoint integrated on `feat/platform-recovery`. The later R8 minute-series and recording-rule commits are outside this checkpoint pending integration authorization.

## Available endpoint

`GET /api/v1/incidents/{incident_id}/slo` requires a trusted bearer or same-origin demo session with access to the incident scope. `403` denies missing or out-of-scope identity; `404` means the incident is absent. The response is rebuilt from the persisted, run-scoped `INDICATOR_COMPUTED` event, so it remains the same across API replicas and process restarts. `POST /api/v1/synthetic/incidents` also returns this object as `sli_summary` at intake.

```ts
type IncidentSloResponse = {
  incident_id: string;
  run_id: string;
  status: "measured" | "insufficient_data" | "unavailable";
  sli: SliEvaluation | null; // canonical persisted contract object
  gaps: string[];
};
```

`SliEvaluation` carries `id`, `scope`, `objective`, `method`, `window`, `good`, `bad`, `total`, `unit`, `coverage`, `quality`, `config_version`, `exclusions`, `counterfactuals`, `tiers`, and `budget`. Each tier carries its short/long window counts, burn rates, threshold, action, and tri-state `page_decision`. `budget` carries `horizon_s`, `allowance`, `spent`, `remaining`, and `basis`. Unknown windows stay `null`; `page_decision: null` is not a page or a pass. `method` is the selected Occurrences or Timeslices method; the authorized checkpoint's evaluator currently calculates occurrence counts for the generated request population.

Redacted excerpt captured from a PostgreSQL-backed, authenticated generated run (500 requests, seed 888):

```json
{
  "incident_id": "<redacted>",
  "run_id": "<redacted>",
  "status": "measured",
  "gaps": ["SOURCE_NOT_IN_FIXTURE", "EXEMPLARS_UNAVAILABLE", "LONG_WINDOW_MISSING"],
  "sli": {
    "id": "<redacted>",
    "quality": "measured",
    "method": "occurrences",
    "objective": 0.999,
    "good": 430,
    "bad": 70,
    "total": 500,
    "budget": {"horizon_s": 2592000, "allowance": 4320.000000000005,
               "spent": 70.0, "remaining": 4250.000000000005, "basis": "projected"},
    "tiers": [{"tier_name": "tier-1", "short_window_s": 300, "long_window_s": 3600,
               "burn_short": 139.9999999999999, "burn_long": null,
               "threshold": 14.4, "page_decision": null, "action": "page"}]
  }
}
```

The excerpt omits other canonical SLI fields and three additional tiers for readability; the API returns the full object. No browser value is hardcoded.

## Explicit unavailable states

When no integrated SLI event exists, the endpoint returns `status: "unavailable"`, `sli: null`, and a `SLI_UNAVAILABLE` gap. The authorized checkpoint does not contain Tahmid's `series.py`, `series_sli.py`, or `rule_export.py`. Per-merchant SLI, latency histograms, minute Timeslices, and recording-rule exports therefore have **no executable endpoint yet**; the frontend must show them as unavailable. `impact.merchant_count` on the incident projection is measured impact, not a merchant SLI. OpenSLO export is not implemented in this checkpoint.
