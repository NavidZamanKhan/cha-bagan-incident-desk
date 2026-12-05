# R14 learning API and demonstration

The first learning decision is which current evidence gap to investigate next. A reviewer can change that priority. A later run may reuse the priority when the exact scope matches, the gap is still supported by that run's evidence, and its evidence contains no contradiction. Reuse never confirms a cause or grants approval. The audit history identifies the source correction and cites evidence from the later run separately.

## Frontend integration for Tahmid

Use the existing API base URL and bearer identity from `POST /api/v1/session`. All routes below use `/api/v1`. The API's existing error envelope contains `error`, `message`, and `detail`.

| Request | Response |
| --- | --- |
| `GET /incidents/{id}/learning` | `200` with `incident_id`, `run_id`, `incident_version`, and `learning_review`. The review is `null` when there is no integrated correlation record. Unknown incident returns `404`. |
| `POST /incidents/{id}/investigate` | Existing response with an additional nullable `learning_review`. Its selected question is advisory, including during L0. |
| `POST /incidents/{id}/corrections` | `201` and the persisted `Correction`. Requires a trusted `sre_on_call` or `sre_lead` bearer identity, numeric `If-Match` from the learning response, and an `Idempotency-Key`. An exact retry returns the same object. Missing or disallowed identity returns `403`, unknown incident returns `404`, stale version or a conflicting retry returns `409`, and invalid options, evidence, or rationale return `422`. |
| `GET /incidents/{id}/review` | `200` with `PostIncidentReview`. Unknown incident returns `404`. |
| `GET /evaluation` | `200` with `dataset_version` (nullable string), `labelled_runs` (integer), and `metrics` (object). An explicitly requested `?dataset_version=...` that is unavailable returns `404`. |
| `GET /history/{id}` | Existing history feed. A `correction_reused` event includes `payload.correction_ref`, `baseline_ref`, `selected_ref`, and `question`. The event's `evidence_refs` belong to this run. |

A non-null `learning_review` contains:

```ts
type ReviewOption = {
  ref: string;
  gap: string;
  question: string;
  evidence_refs: string[];
};

type LearningReview = {
  bundle_event_id: string;
  scope: {
    environment: string;
    service: string | null;
    route: string | null;
    merchant: string | null;
    pod: string | null;
    reporter: string | null;
    cluster: string | null;
    subset: string | null;
  };
  options: ReviewOption[];
  baseline_ref: string | null;
  selected_ref: string | null;
  correction_ref: string | null;
  contradictory_evidence: boolean;
  evidence_path_valid: boolean | null;
  evidence_path_errors: string[];
};

type CorrectionRequest = {
  before_ref: string;
  after_ref: string;
  rationale: string;
  evidence_refs: string[];
  supersedes?: string | null;
};
```

Use the selected option as `before_ref` for the first correction. Use its replacement's `ref` and at least one of that replacement's cited evidence IDs. To revise a correction, use the latest correction's `after.ref` as `before_ref` and include its `id` as `supersedes`. The PIR exposes ordinary and superseded corrections in history order. Each response `Correction` contains `id`, `scope`, `before` and `after` (both `ReviewOption`), `evidence_refs`, `reviewer`, `rationale`, `feature_signature`, `version`, `valid_from`, and nullable `supersedes`. The original review options and selected ref remain in the audit history.

`PostIncidentReview` contains `incident_id`, `run_id`, `timeline_event_ids`, `impact`, `budget`, `causal_narrative`, `gaps`, `actions`, `verification`, `corrections`, and `evidence_refs`. `impact`, `budget`, and `verification` can be `null`. Treat `correction_ref` as knowledge provenance and `evidence_refs` as incident evidence.

| Metric | Numerator | Denominator |
| --- | --- | --- |
| `attribution_precision` | `attribution_hits` | `attribution_precision_denominator` |
| `correct_abstention_rate` | `correct_abstentions` | `labelled_abstentions` |
| `abstention_recall` | `correct_abstentions` | `expected_abstentions` |
| `evidence_path_validity` | `valid_evidence_paths` | `evidence_path_checks` |

Rates are decimal fractions or `null` when the denominator is zero. `unlabelled_runs`, `evidence_path_unknown_runs`, and `labelled_runs_excluded_by_learning` are counts. Path validity measures structural integrity and source provenance of the recorded correlation output. It does not measure causal correctness or guarantee that every underlying source supports an HTTP drill-down.

Independent labels are optional. Set `CHA_BAGAN_EVALUATION_LABELS_FILE` to a private JSON file with `dataset_version` and `labels`, keyed by the SHA-256 hash of each labelled fixture. Each label has `cause_key` (nullable SHA-256 digest) and `should_abstain` (nullable boolean). The cause key uses the shared canonical digest of `{"findings": [...]}`, with each finding represented by `[entity, field, previous, current, change_ref]` and sorted by its Python string representation. Keep labels independent of operator corrections. The evaluator excludes corrected input hashes and dataset refs, runs showing applied reuse, repeat labelled inputs, and cases without a recorded typed decision. When a label file is configured, an input with a labelled hash does not receive learned priorities. Without independently supplied labels, precision and abstention rates remain unknown.

## PostgreSQL demonstration

The reproducible demo uses Corrected Scenario A, Akib's real correlator, the fixture query adapters, and the real API and audit store. Its test composition supplies the existing `CorrelateFn` seam while Sakib's default-profile wiring in `bb53180` awaits integration. The test restores the original priority at the end and drops its own temporary database. Use a local PostgreSQL test role with permission to create databases.

From the repository root in PowerShell, point the test at a running disposable PostgreSQL instance. To start an isolated demo database with Docker, run the following once. The port and container name match this worktree's demo setup.

```powershell
$r14Data = Join-Path $env:TEMP 'cha-bagan-r14-db'
New-Item -ItemType Directory -Path $r14Data -Force | Out-Null
$r14PasswordFile = Join-Path $r14Data 'password'
$r14Bytes = New-Object byte[] 32
$r14Random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$r14Random.GetBytes($r14Bytes)
[System.IO.File]::WriteAllText($r14PasswordFile, [Convert]::ToBase64String($r14Bytes))
docker run --detach --name cha-bagan-r14-postgres --publish 127.0.0.1:15442:5432 --mount "type=bind,source=$r14PasswordFile,target=/run/secrets/db_password,readonly" --env POSTGRES_PASSWORD_FILE=/run/secrets/db_password --env POSTGRES_USER=cha_bagan_platform --env POSTGRES_DB=cha_bagan_validation postgres:16-alpine
docker exec cha-bagan-r14-postgres pg_isready -U cha_bagan_platform
```

If the named demo container already exists, use `docker start cha-bagan-r14-postgres` and keep its existing password file. Create and install a virtual environment with `python -m venv .venv` and `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"` if the clone has no environment.

```powershell
$env:CHA_BAGAN_PG_HOST = '127.0.0.1'
$env:CHA_BAGAN_PG_PORT = '15442'
$env:CHA_BAGAN_PG_USER = 'cha_bagan_platform'
$env:CHA_BAGAN_PG_DATABASE = 'cha_bagan_validation'
$env:CHA_BAGAN_PG_PASSWORD_FILE = Join-Path $env:TEMP 'cha-bagan-r14-db/password'
.\.venv\Scripts\python.exe -B -m pytest -q -s tests/integration/platform/test_learning_r14.py
```

1. The first API process replays Scenario A. Inspect the baseline `SPAN_TIMING_UNMEASURED` review option and the source evidence for `TRACE_NOT_FOUND`.
2. The authenticated test reviewer submits an evidence-linked correction. The test checks unauthorized, stale, foreign-evidence, and conflicting requests, and verifies that exact retries append no duplicate.
3. The test starts a second API process with the same PostgreSQL database. It reads the original correction in the PIR, replays A under a new run ID, and shows `TRACE_NOT_FOUND` in the new investigation. History links the reuse to the earlier correction, with evidence references from the new run.
4. The test explicitly supersedes the correction and replays again. The baseline question returns. The kill switch stays active throughout.

## Merge coordination

Integrate Sakib's reviewed `bb53180` correlation slice through `playground` before publishing the default-profile demo. The platform branch supplies per-run query construction and correlation provenance. Reconcile the overlapping `PipelineOrchestrator` call and event payload once, retaining both the platform provenance and the R14 review fields. Akib's attributor can later supply typed decisions and its own evidence-validated ranking rules. R14's review-question reuse and PIR demo already work through the injected correlator.
