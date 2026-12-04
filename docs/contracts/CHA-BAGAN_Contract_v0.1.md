# CHA-BAGAN INCIDENT DESK — Shared Contract v0.1

**Status:** Draft for one joint review; not approved or implemented. **Team:** Insomniacs. **Date:** 2026-12-04. **Contract editor:** lead AI / Navid. This is a proposed implementation agreement, not an organizer-issued specification. Part II and Section 17 override earlier text. Sources checked: official statement §§11–12, 18–20; organizer ZIP `docs/API.md`, `examples/api/*.json`, and `fixtures/corrected/scenario-{A,B,F}.compact.json`; Master Engineering Dossier §§7–8. No live services or app tests were run in this review.

## 1. Locked team ownership and integration boundaries

| Owner | Branch | Owns (paths updated for split intelligence) | Supplies |
|---|---|---|---|
| Tahmid | `feat/signals-domain` | `backend/domain/` (`signals/`, `safety/`), `backend/adapters/telemetry/`, corresponding tests | Canonical normalized signals, SLI/burn/budget evaluation, counter resets/scrape gaps, latency/merchant SLI, measured impact and severity rules, deterministic safety guard trace, recovery ladder, verification evaluator, platform SLO/alert rules |
| Akib | `feat/evidence-engine` | `backend/intelligence/evidence/`, `backend/adapters/changes/`, corresponding tests | Evidence correlation, dependency graph & blast radius, root cause attribution, causal candidate ranking, failure-mode classification, change-source adapters, competing hypotheses & evidence-gap detection |
| Sakib | `feat/platform-recovery` | `backend/application/`, `backend/api/`, `backend/adapters/persistence/`, `backend/adapters/remediation/`, `infrastructure/`, corresponding tests | Runtime composition, authoritative lifecycle, authorization, event sourcing/CQRS, transactional outbox & idempotency, worker, Git saga, notification, telemetry instrumentation and alerts deployment, dual API + HAProxy/nginx LB |
| Navid | `feat/agent-frontend` | `backend/intelligence/agent/`, `backend/adapters/reasoning/`, `frontend/`, corresponding tests | Bounded observe-plan-act-reflect agent loop, typed tool registry & guardrails, L0–L3/kill switch integration, trajectory, calibration/PIR, complete React + TypeScript + Vite operator UI, acceptance coordination |

Shared `backend/contracts/` (stdlib DTOs and port protocols; Pydantic at HTTP/adapter boundaries), `docs/contracts/`, shared mock JSON and OpenAPI are edited by one coordinated contract editor, only with consumer/provider approval. Preserve organizer fixtures and acceptance scripts unchanged. No branch calls another through HTTP; only UI uses HTTP. Each adapter lives outside the pure core; core (`backend/domain/` and `backend/intelligence/{evidence,agent}/`) imports contracts and stdlib only. Sakib composes injected adapters; Tahmid supplies policy evaluation but Sakib is the sole effect authorizer; Akib selects queries and evidence joins while Tahmid owns physical query adapters; Navid's agent invokes Akib's investigative capabilities and Tahmid's deterministic domain services through typed interfaces and never bypasses authorization or directly mutates incident state. Akib supplies observed topology, Tahmid computes severity/impact; no competing implementations. Each stage owner tests and documents it. Sakib owns architecture test + C4 diagrams; Tahmid ADRs for SLI populations and replay clock, Akib ADR for causal attribution/evidence gaps, Navid ADR for outside-model guardrails and acceptance matrix coordination, Sakib ADRs for GitOps-safe remediation and atomic event/outbox persistence. These are assigned draft deliverables, not claims of completion.

## 2. Binding clarifications to the detailed contract below

- One base path `/api/v1`; `/livez`, `/readyz`, `/metrics` at root. Frontend uses relative base URL or environment override. Organizer API is suggested, not organizer-hosted; preserve its semantics. Polling only, no WebSocket dependency. `GET /api/v1/scenarios` returns approved fixture catalog; `POST /api/v1/runs` is the canonical replay start. No second competing replay route required. `GET /api/v1/incidents/{id}` is the canonical desk view. Optional aliases only if both owners agree. `GET /api/v1/platform` is the UI health/degradation view.
- Python contracts use immutable dataclasses, enums, `Protocol`, and explicit result/gap DTOs; JSON uses snake_case. No direct imports from another owner's adapters. Ports can be synchronous for the first slice; worker executes blocking calls outside request event loop with bounded deadlines. Do not mix coroutine and sync contracts without joint review.
- Time: all wire times UTC RFC3339. Incident clock uses fixture event time (preserve original source times); store/leases and elapsed budgets use real time. The compact row timestamp is seconds relative to fixture window.start, not Unix time. Window convention `[start,end)`; interval deltas and sample coverage are explicit. Fractions 0..1, counts integers, latency milliseconds, durations seconds; burn is dimensionless. Unknown is JSON null with a reason. No artificial zeros. Scope plus run ID isolates all queries and evidence.
- DTOs below are semantic schemas; names are canonical. `?` means optional/nullable if not observed. `Run.id` is exposed as `run_id` when referenced. `IncidentView.incident_id` is canonical everywhere. `severity` labels are independent of lifecycle. IDs are opaque, run-scoped except global event/command IDs. Deterministic evidence identity includes run + source record; no fabricated trace/request link. Compact rows lack a request_id; adapter must not invent a cross-signal join ID.
- All 10 ports are core-owned; each uses `RunContext` (run_id, scope, as_of, config_version, adapter_profile, correlation_id, execution deadline). Adapter selection is config only. `Result` has `value` or `gap` (code, source, retryable, detail, watermark); do not collapse source failure into empty success. Use same interface for fixture/live. `Clock` event and physical methods are explicitly separate. `ChangeEvent` calls receive context too. Readiness reflects DB/schema availability; fixture fallback is labeled, never presented as live. For Docker-free mode use a local stdlib SQLite adapter or in-memory contract double; if in-memory, explicitly label non-durable mode and do not claim R17. PostgreSQL is authoritative for dual-instance evaluation.
- Agent never executes raw mutation tools: model yields proposals; code validates, authorizes, then routes to IncidentCommand. L0 observe, L1 propose, L2 human approval, L3 allowlisted reversible only. Kill switch globally forces L0 and prevents new effects; in-flight effects must reconcile honestly. Escalate on approval timeout or exhausted budgets. Recheck kill, approval digest, target revision and guards immediately before dispatch. No L3 bypass of recent human/emergency/controller guards. Unknown safety input holds or escalates, never permits. No secrets in trajectories.
- Safety snapshot is assembled by Sakib and includes current target/revision, controller state, actor/role, human change timestamps/emergency flags, incident version, autonomy/kill version, approval and evidence references, action history and clock. Tahmid returns ordered `GuardTrace` (guard_id, outcome pass/hold/refuse, reason_code, message, evidence_refs, required_role) plus effective decision; Sakib re-evaluates on dispatch. No automatic retry of uncertain non-idempotent effects.
- Each action key is scoped by incident + operation/target identity; persist canonical payload digest. Same key + same digest returns original outcome (even if lifecycle changed); same key + different digest is 409. Atomic event append + reservation + outbox + projection update or projection cursor in one DB transaction; optimistic stream version and DB unique constraints. Outbox lease/fence protects worker ownership; downstream effect key and lookup protect against crash between effect and receipt. Uncertain effect requires reconciliation; never promise exactly-once for a backend without idempotency/lookup. No side effect in DB transaction. `If-Match` version required for new human mutations; successful idempotent retry resolves before version check. Approval binds plan version, target, operation, args, expected revision, policy version and evidence digest; edit invalidates earlier approval.
- No implementation during a freeze. After approval, commit common DTOs, protocols, OpenAPI/mock fixtures to `playground`, then all feature branches synchronize. `main` stable; merge tested pieces into `playground` every 45–90 min; lead promotes only green checkpoint builds. The initial skeleton has to be recreated and verified; branch paths above are provisional until that happens.

## 3. Typed in-process seams (canonical names for review)

| Callable | Owner | Inputs → output |
|---|---|---|
| `normalize_requests` | Tahmid | source rows + window + context → request observations + gaps |
| `evaluate_sli` | Tahmid | normalized population/series + window + SLO policy → SliEvaluation |
| `measure_impact` | Tahmid | topology/affected routes + normalized populations → Impact, severity + reason |
| `correlate` | Akib | observation + injected query ports + context → EvidenceBundle with explicit gaps |
| `attribute` | Akib | evidence bundle + changes + correction precedents → Attribution |
| `next_step` | Navid | reasoning input + allowed tools + budget → validated typed proposal or stop reason; trajectory step |
| `plan_recovery` | Tahmid | attribution + impact + policy + safety snapshot → Plan (ladder and classifications); Navid's agent may propose candidate actions |
| `evaluate_guards` | Tahmid | action + snapshot + policy → GuardTrace and effective gate |
| `verify_recovery` | Tahmid | effect receipt + sync observation + independent post-effect SLI samples + policy → Verification |
| `handle` | Sakib | typed command + trusted actor + version + idempotency key → Outcome / receipt; sole state mutation gate |
| `project` | Sakib | ordered events → IncidentView |

`EvidenceBundle` includes id, run_id, window, evidence refs by kind, normalized joins, missing, contradictions, graph and affected_routes. `GuardTrace` and `Outcome` must be defined centrally; frontend does not recompute them. `TrajectoryStep`: step_id, run_id, incident_id, step index, input_digest, reasoning_summary (concise, not hidden chain of thought), tool_name, arguments (redacted), result_ref or error, guard_trace, duration_ms, input/output_tokens (null if unavailable), stop_reason. Every stage returns typed data or a named stop/gap with evidence refs. Eight-stage order Collect→Observe→Correlate→Attribute→Decide→Remediate→Verify→Learn; no state mutation except through IncidentCommand. Attribution confirmation, safe planning and execution are separately gated.

## 4. Lifecycle and independent verification


| From | Permitted move / invariant |
|---|---|
| DETECTED → ATTRIBUTING | Preserve original anomaly and event time. |
| ATTRIBUTING → ATTRIBUTED or NEEDS_REVIEW | Proposal may await independent human confirmation; partial/missing proof records a declined cause. NEEDS_REVIEW → ATTRIBUTING after reviewer input. |
| ATTRIBUTED → PLANNING | Require confirmed cause for a cause-targeted plan; a symptom-only or diagnostic suggestion is held for review. |
| PLANNING → AWAITING_APPROVAL, EXECUTING or ESCALATED | Effective safety decision is stored. A proposal alone cannot trigger a side effect. |
| AWAITING_APPROVAL → EXECUTING, NEEDS_REVIEW or ESCALATED | Rejection goes to review; edit versions the plan; timeout escalates under §20. |
| EXECUTING → VERIFYING or ESCALATED | Requires effect receipt or documented stop. |
| VERIFYING → RESOLVED, PLANNING or ESCALATED | Separate actual recovery measurement and human closure required. Failed/insufficient hold remains open; use replan or escalation with reason. |
| ESCALATED → PLANNING; RESOLVED → ATTRIBUTING | Explicit human resume/reopen with reason. A new recurrence opens a new ID linked to the prior incident. Never erase previous closure. |

Keep three independent fields: lifecycle state, processing status (queued/running/degraded/failed/completed), and human decision state (pending/confirmed/edited/rejected/taken_over). For §20 budget exhaustion or kill, record an agent stop at any stage. Budget breach/timeout escalates ownership; kill alone makes L0 and quiesces further writes without inventing an incident resolution. If the incident is still in early triage, record the agent escalation/ownership event explicitly as the §20 interrupt extension to §9.

**Verify with event time.** Record `cause_removed` from desired/applied revision and field-level check or measured mechanism clearance. Separately run identical R8 population/exclusions over independent *post-effect* intervals. Require target achieved, minimum volume/coverage, no new competing fault and a continuous hold (proposal: three complete valid 1-min intervals, and an adequate configured post-action evaluation window, e.g. 5 min). Long historical burn and budget debt are still displayed; a 72h memory of an earlier fault cannot be cleared by pretending previous failures vanished. Require clearing of the current short paging condition, and for a controller-risk action observe a relevant reconciliation or wait at least one configured interval plus tolerance and recheck. Sliding time with no data never passes. Human closes with verifier ID, interval, SLO version, budget consumption, rationale and actor. If the symptom resolves without evidence that the cause was removed, report the distinction and request review.


## 5. Detailed wire models, HTTP, ports and events


**Review and freeze v0.1.** Agree on ID namespace, timestamps and replay clock, data populations, null/coverage semantics, enums, actors/roles, concurrency and error ordering, stage DTOs, PR approval digest, query/evidence URLs, event versions and mock examples before dividing implementation. A representative from each branch signs off; one temporary contract editor transcribes the agreement. Each branch owns implementations, while incompatible wire changes require a brief review from all consumers. This section is a proposed public surface, derived from `docs/API.md`, `examples/api/*.json` and statement §§8–12, 18–20.

### Shared vocabulary and data models

All timestamps are RFC 3339 UTC on output. Durations use seconds with unit in field name. Within one run IDs are opaque strings; preserve external IDs in `source_ref`. `null` means unknown or inapplicable, never zero. Enums that face the wire version explicitly. Read responses include `run_id,as_of,version` where relevant. Append routes accept a session-bound demo actor and rationale on decisions. A supplied `actor` is checked against session identity, never self-authorizing. API examples below use fake actor roles.

| Model | Required fields / semantics |
|---|---|
| Run | `id,dataset_ref,reading,seed?,source_hash,clock_mode,original_window,mapped_window,adapter_profile,config_version,status`. Reading = `part1/corrected/advanced/fault/supplement`; diagnostic core receives measurement data, never the test scenario selector. |
| Scope / window | `environment,service?,route?,merchant?,pod?,reporter?,cluster?,subset?` and `start,end,step_s?`. Null scope dimension means unscoped; explicit series selectors define aggregate-vs-detail grain. Services resolved via directory. |
| EvidenceRef | `id,run_id,kind,entity_ref,source_ref,raw_digest,observed_at?,window?,adapter,query_ref?,join_method?,quality`. Kind = request/metric/log/span/change/controller/operator. QueryRef = backend, safe template/query parameters, original/mapped bounds, selector, result fingerprint and local drill-down URL. |
| Observation / change | Discriminated union. Request = compact fields after normalized offset + derived source ID. Metric = name, labels, interval total/sampled-counter/gauge/histogram, times/values/coverage. Log = severity, body, optional trace/request, flags and reporter. Span = IDs, kind, service, parent, normalized attributes. Change = source, asset/path/field?, previous/current?, commit/merge/sync/observed times?, identities, revision?, change_record?, signature?, raw ref. Preserve unknowns. |
| SliEvaluation | `id,scope,objective,method,window,good,bad,total,unit,coverage,quality,exclusions[],counterfactuals[],tiers[],budget,config_version`. Each tier gives both observed numerators/denominators, burns, threshold, decision and action. Budget carries horizon, allowance, spent, remaining, basis=measured/partial/projected. Counts can be null on missing data. |
| CauseCandidate / Attribution | `id,mechanism,entity,field?,previous?,current?,change_ref?,score,features[],support[],against[],missing[]`. Attribution includes ranked candidates, alternative and evidence-based reason, findings, proposal/confirmed/abstained, reviewer?, correction_ref?. A confirmed configuration cause requires the R2 tuple and supporting types. |
| Impact / IncidentView | `incident_id,lifecycle,processing,decision,severity,severity_reason,scope,impact{observed,potential,users_failed_requests,merchant_count?,attempts,amplification?},sli_refs,attribution,plans,verification,budget,version,gaps,degraded_sources`. Lists paged separately as needed; view contains links to events and evidence. |
| Plan / Action | `plan_id,version,incident_id,actions[],proposer,policy_version,approval_state`; action = `id,ladder_level,operation,target,args,idempotency_class,reversible,undo_description,radius,expected_effect,precondition,requires_approval,evidence_refs,digest`. Disallow unsupported target/operation pairs. |
| Decision / Receipt | `person,role,at,rationale,plan_version,action_digest,expires_at?,decision`; receipt = `command_id,status,effect_key,target,before?,after?,provider_ref?,applied_at?,evidence_refs`. Status = pending/applied/refused/failed/unknown/compensated. Dry-run returns plan/diff and guard results only. |
| Verification / Closure | `id,action_ref,cause_removed,symptom_resolved,hold_start,hold_end,coverage,sli_refs,sync_ref?,remaining_gap,disposition`. Two check fields accept true/false/unknown. Closure = `verified_ref,actor,at,rationale,incident_budget,config_version` computed server-side. |
| Trajectory / Correction / PIR | Trajectory fields in §7. Correction = `id,scope,before,after,evidence_refs,reviewer,rationale,feature_signature,version,valid_from,supersedes?`. PIR = linked timeline, impact, budget, causal narrative, gaps, actions, verified result, corrections. All read views are reconstructible. |

**Enums shared by all four branches.** Lifecycle and level L0–L3 in §7; severity `SEV-1/SEV-2/SEV-3/UNATTRIBUTED`; change source `git/gitops/k8s_audit/feature_flag`; method `occurrences/timeslices`; classification `idempotent/non_idempotent/irreversible`; ladder `retry_with_backoff/refresh/circuit_break/fall_back/roll_back/quarantine/escalate`; gates `pass/hold/refuse`; quality `measured/partial/projected/unavailable`; tri-state decision `true/false/null` (null = unknown). Simulated provenance lives in `run.reading`/evidence metadata and must remain visible alongside measurement quality. Operation enums distinguish a ladder category like `roll_back` from its executor `open_revert_pr` or `apply_simulated_action`. UI shows ladder labels in plain English.

### HTTP surface

Base `/api/v1` for app resources; top-level health paths for process probes. For list endpoints accept cursor/limit and return `{items,next_cursor}`; maximum 100 by default proposal. Validate run/time filters and applicable body keys. `If-Match` (stream version) on human mutations, command idempotency for retries. On DTOs below, fields ending `?` are optional. All write-tool requests accept `dry_run` and `idempotency_key`. Update commands return an updated entity + version or an accepted receipt, with history link. Exported Prometheus rules use YAML MIME type.

| Method and route | Request / query | Success and observable purpose |
|---|---|---|
| POST `/session` | seeded demo identity credential/selection | 200 role-bound session, actor and capabilities; actor picker for lab |
| GET `/services` / GET `/slo` | run/scope/config version | Directory with owners/edge membership; objectives, exclusions, methods, ladder |
| PUT `/slo/{scope_id}` / GET `/slo/{scope_id}/export` | versioned validated objective, method, windows, exclusions / format=prometheus | 202 recompute job on same stored input / 200 rule file plus version |
| POST `/runs` / GET `/runs/{run_id}` | approved fixture ref, reading, adapter profile, clock mode, seed?, key / none | 202 run ID and work status / progress, source hash, coverage, incident links |
| GET `/observations` / GET `/evidence/{ref}` | run, scope, kind, time / run or globally scoped ref | Records / raw + normalized evidence, query used, returned datum, broken-link explanation |
| GET `/revisions` | run, repository?, path?, object?, source?, interval | Changes from all four normalized sources, identities, before/after if known |
| GET `/incidents` / GET `/incidents/{id}` | severity?, lifecycle?, service?, run? / none | List / complete IncidentView, event cursor and actions allowed to this actor |
| POST `/incidents/{id}/attribution` | organizer confirmation tuple + actor, ruled_out; optional proposal_ref, evidence refs. Or `{decision:"decline",missing,question,rationale}` | 200 accepted/corrected attribution or review. Resolve existing proposal evidence when tuple-only example matches; reject unsupported claims. |
| PATCH `/incidents/{id}` | one operation: severity+reason, reopen+reason, resume+reason or request_review+reason | 200 updated view; no arbitrary state assignment |
| POST `/incidents/{id}/plans` | proposal_ref or ordered typed actions + reasons/evidence | 201 versioned plan with per-action classifications, guards and expected approver |
| POST `/incidents/{id}/approvals` | plan_id, plan_version, action_id?, digest, approve/edit/reject/escalate, rationale; edits carry replacement args | 200 human decision/version; edit records correction and requires approval of revised digest |
| POST `/incidents/{id}/actions` / GET `/commands/{command_id}` | organizer body + args?, dry_run?, version/digest or resolve from exact stored action / none | 202 pending; 200 dry-run or completed replay / receipt and original outcome. Precondition/binding failures audited. |
| POST `/incidents/{id}/verification` | action_ref, requested window, expected_version. Worker obtains samples; clients cannot assert success | 202 pending or 200 existing verification; success/pending/failure/unknown with two separate verdicts |
| POST `/incidents/{id}/closure` | verification_ref, actor, rationale | 200 closure with persisted cost; missing/stale verification returns 409 |
| GET `/history/{entity_id}` / GET `/incidents/{id}/trajectory` | cursor?, limit?, since_version? | Ordered events for incident/plan/action / steps, guard decisions and tool receipts |
| POST `/incidents/{id}/control` / PUT `/controls/kill-switch` | takeover/lower/set_level + rationale / enabled + rationale + expected policy version | 200 versioned policy/control event; global L0 enforced across APIs and worker |
| POST `/incidents/{id}/corrections` / GET `/incidents/{id}/review` | before/after proposal ref, rationale, evidence refs / none | 201 approved scoped correction / generated PIR with citations and revision |
| GET `/evaluation` / GET `/platform` | labelled dataset_version? / none | Calibration counts/denominators / backends, alerts, own SLO, dead-man, queue, health |
| GET `/livez`, `/readyz`, `/metrics` | per instance | Liveness = process can respond; readiness = serving capability incl. shared read store/schema plus disclosed write availability; scrape bounded platform metrics. |

**Degradation contract.** An API losing its essential DB connection fails readiness and returns 503 for writes. A dead worker, LLM or monitored service does not evict two healthy read APIs: incident history stays available, write eligibility/queue status is explicit. With telemetry unavailable use cached projections and label freshness, block unsafe executions until evidence/current state/audit are available. Separate process liveness, dependency readiness, fresh evidence and execution permission. The balancer’s own health endpoint is not an API readiness check.

**Proposed permission defaults for the mock UI.** SRE-on-call reads, confirms/corrects, changes levels within policy, takes over, verifies and closes. Mesh owner approves a change to a mesh-owned target and gives the rationale. Service owner may correct attribution and approve an action within their owned service scope. Manager is read-only on impact and budget. A human with either operational role may stop execution globally; only a designated SRE lead may re-enable it. The agent identity may propose and invoke allowlisted tools only within its effective level. Scope approvals are matched against the target owner and exact digest, so changing the actor label on a request never grants a permission.

### Port signatures and orchestration

Signatures describe semantics, independent of programming language. `Result<T>` carries `ok(T)` or `gap(code,retryable,source,detail,watermark)`. Mutations also return an explicit pending/uncertain/refused status. Every outbound port has a deadline, circuit breaker, partitioned concurrency and retry budget appropriate to the operation; the injected Clock has no network dependency.

| Core-owned port | Minimal contract and interchangeable bindings |
|---|---|
| MetricsQuery | `range(QuerySpec,RunContext) → Result<SeriesSet>`, `exemplars(QuerySpec,RunContext) → Result<ExemplarSet>`; fixture / Prometheus. Series carries type, labels, points, source grain and coverage. |
| LogQuery | `search(FilterSpec,Window,Cursor?,RunContext) → Result<Page<LogRecord>>`; fixture / Loki. Preserve raw content and exact hit. |
| TraceQuery | `search(TraceSpec,Window,RunContext) → Result<TraceRefs>`, `get(TraceRef,RunContext) → Result<TraceGraph>`; fixture / Tempo. Missing parent/child represented explicitly. |
| ChangeEvent | `list(Scope,Window,SourceSet) → Result<ChangePageWithSourceReceipts>`, `revision(ref) → Result<Revision>`. Composite reader normalizes four event shapes; isolated source failure produces its own receipt. |
| Remediation | `preview(Command) → DiffAndGuards`, `execute(Command,key,fence) → EffectReceipt`, `lookup(key) → EffectState`, `undo(CompletedStep,key) → ReceiptOrReview`, `sync_status(target,sha) → Observation`; simulated cluster / real Git PR with controller stand-in. |
| Reasoning | `next_step(ObservationDigest,AllowedTools,Budget,PreviousResults,RunContext) → RawModelReply + Usage`; LLM/rules/fault. A boundary validator returns typed proposal/tool call, or named rejection. |
| Notification | `deliver(DomainNotice,delivery_key) → Receipt` and `lookup(delivery_key)`; actual durable local operator inbox and in-memory contract double. |
| AuditStore | `read(stream,after)`, `commit(expected_version,events,keys,outbox_rows) → CommitReceipt`, `lookup_command(scope,key)`, `claim/ack/release(lease)`, `load_projection(ref)`; shared Postgres and in-memory contract double. Commit is atomic, append-only, compare-and-swap on stream. |
| Clock | `now_utc()`, `monotonic_elapsed()` and run-context event clock mapping; system / deterministic virtual clock. Effects and leases use physical/store time, incident human age/SLOs use event time when replaying. |
| IncidentCommand (driving) | `handle(command,actor,expected_version,key) → Outcome` plus read-side `incident(query)` over projection service. API and UI use same handler. Worker dispatches typed tool results via this gate; projections cannot authorize actions. |

Internal seam examples: `S.evaluate(Population,Window,Policy) → SliEvaluation`; `E.correlate(Anomaly,Queries) → Bundle`; `E.rank(Bundle,Changes,Precedents) → CandidateSet`; `D.plan(ConfirmedFinding,Impact,Policy) → VersionedPlan`; `D.guard(Command,Snapshot) → GuardTrace`; `D.verify(EffectReceipt,SyncObservation,SliEvaluation[],Policy) → Verification`; `P.project(Events) → DeskView`. In-process calls use the same core DTOs as contract mocks. Avoid HTTP between four branches in a single modular service.

### Event schema, mock exchanges and failures

**Envelope v1** = `event_id,stream_id,stream_version,event_type,schema_version,occurred_at,recorded_at,actor{subject,role},entity_id,correlation_id,causation_id?,run_id,payload{...},evidence_refs[]`. One incident stream carries plan and agent events in order; global policy and corrections have their own streams, read versions captured on action events. `(stream_id,stream_version)` and `event_id` unique. Order by sequence, never by timestamps alone. Outbox = `id,event_id,destination,delivery_key,payload,status,lease_until,fence,attempts,next_at`. Action receipt = key scope, canonical digest, pending/applied status, provider ref/result; protect unique external effect ID. Upcast older schema versions on read, preserve original bytes.

Core §9 event types: `incident_detected,indicator_computed,cause_attributed,cause_declined,severity_changed,plan_proposed,approval_requested,action_executed,action_replayed,action_refused,recovery_verified,incident_resolved,incident_escalated`. Additional events: `stage_stopped,evidence_linked,guard_rejected,agent_step_recorded,attribution_corrected,plan_edited,approval_decided,command_queued,saga_step_completed,saga_compensated,verification_failed,control_changed,incident_reopened,operator_resumed,correction_reused,alert_fired,alert_cleared`. For indicator include counts/config/coverage; for cause include tuple/evidence/ruled-out; for approval bind exact digest and actor; for effect include before/after/receipt; for verification include both verdicts, windows and hold; for closure include verified ref and cost; for refusal include guard, prior state and remedy. Observer projections subscribe by cursor and can be rebuilt with side effects disabled. [Event sourcing and projection trade-offs](https://learn.microsoft.com/en-us/azure/architecture/patterns/event-sourcing)

**Organizer-compatible request bodies.** Values here are mock data for a contract test. The actual organiser's three files remain the verbatim reference. For the attribution below the linked proposal supplies metric, log and span evidence and pairs the same-commit field where applicable.

```json
{"object_kind":"DestinationRule","object_name":"ledger-service","field":"trafficPolicy.connectionPool.tcp.maxConnections","previous_value":"200","current_value":"20","change_event":"a41f9c2","actor":"sre-demo","ruled_out":["Ready replicas and caller-local UO argue against pod failure."]}
```

```json
{"plan_id":"PLAN-009","action_id":"ACT-003","action":"roll_back","target":"DestinationRule/ledger-service","actor":"auto-agent","idempotency_key":"revert-ledger-maxconn"}
```

**Representative refusal** (409, unchanged lifecycle, refusal event attached). If multiple guards apply return one stable primary code and put accompanying human-change/approval reasons in detail; UI can use the structured guard trace from the event.

```json
{"error":"RECENT_HUMAN_CHANGE","message":"Rollback needs named human approval.","detail":"The target was edited 22 minutes ago. Plan PLAN-009 has no approval for ACT-003. The incident remains AWAITING_APPROVAL."}
```

**Independent mocks for the first merge.** This cross-branch example uses synthetic IDs deliberately different from the organizer’s IDs.

```json
{
  "run_id":"run-demo","sli":{"id":"sl-1","bad":4260,"total":30000,"objective":0.999,"method":"occurrences","burn_5m":142,"burn_1h":null,"quality":"partial"},
  "bundle":{"id":"eb-1","metric":"m-1","log":"l-1","span":"s-1","change":"c-1","missing":["long_window"]},
  "proposal":{"id":"prop-1","mechanism":"http1_pending_overflow","support":["m-1","l-1","s-1","c-1"],"decision":"pending"},
  "receipt":{"command_id":"cmd-1","status":"pending","effect_key":"key-1"},
  "verification":{"cause_removed":true,"symptom_resolved":false,"disposition":"hold"}
}
```

**Representative event** after a refused effect request:

```json
{"event_id":"e-14","stream_id":"inc-1","stream_version":14,"event_type":"action_refused","schema_version":1,"occurred_at":"2026-12-02T20:05:00Z","recorded_at":"2026-12-04T06:12:00Z","actor":{"subject":"agent-local","role":"agent"},"entity_id":"act-2","correlation_id":"cmd-2","causation_id":"e-13","run_id":"run-demo","payload":{"guard":"human_recency","age_minutes":22,"prior_state":"AWAITING_APPROVAL","effect_count":0},"evidence_refs":["c-1"]}
```

**Validation order.** After transport authentication, check (1) fields/types/size, (2) exact identifiers and visibility, (3) scoped idempotency lookup and payload digest, (4) authorization and approval, (5) legal lifecycle/version preconditions. Then dispatch only through the ordered safety chain. Expected error body is always `{error,message,detail}`. 400/422 `INVALID_FIELD` names field; 404 `UNKNOWN_ENTITY` never substitutes a similar name; 403 `FORBIDDEN` names needed role; distinct 409 codes include `APPROVAL_REQUIRED,RECENT_HUMAN_CHANGE,EMERGENCY_HOLD,CONTROLLER_CONFLICT,SYNC_WINDOW,INVALID_TRANSITION,STALE_VERSION,IDEMPOTENCY_CONFLICT,VERIFICATION_REQUIRED`. 503 `SOURCE_UNAVAILABLE,STORE_UNAVAILABLE` preserve input and review link where durable storage is available. A replayed successful effect must return its original receipt even after the incident reaches RESOLVED. Persist refusal/attempt evidence where the audit store is available; if audit is down, fail closed and do not claim durable recording.

## 6. Mock responses A/B/F (contract test examples, NOT observed application outputs)

The raw request counts below were independently counted from the corrected compact fixtures in the ZIP. `window.start` is 2026-12-02T20:00:00Z and `window.end` 20:05:00Z. A/F have 4,260 failed first attempts out of 30,000. B has 4,242 canary failures removed, leaving 18 failures out of 25,758 stable requests. The long window is absent from these compact fixtures. `page_decision=null` for A/F until both required windows are evaluated; do not present a synthetic clean prior as measured. If a labeled supplemental history is supplied, use exactly the same evaluator; do not assume it will necessarily satisfy the paging thresholds. B's low short-window burn cannot satisfy the fast tier even when the long window is unknown. Other tiers require their own data. A/F historical raw counts and attribution evidence can be displayed without authorizing an action. F additionally has the identified human change at 01:43 local, emergency flag and 02:05 decision time; both guard reasons apply.

The JSON excerpts below show minimum field values for UI mock construction, not full API responses. The full IncidentView follows the model table. IDs prefixed `mock-` are illustrative. B may produce a suppressed observation rather than an incident; UI must not manufacture a page. No effect or successful recovery is claimed.

```json
{"run_id":"mock-A","indicator":{"raw":{"bad":4260,"total":30000},"user_visible":{"bad":4260,"total":30000,"rate":0.142},"objective":0.999,"burn_5m":142,"burn_1h":null,"quality":"partial","page_decision":null},"attribution":{"decision":"proposed","change_ref":"a41f9c2","object_kind":"DestinationRule","object_name":"ledger-service","fields":[{"field":"trafficPolicy.connectionPool.tcp.maxConnections","previous_value":"200","current_value":"20"},{"field":"trafficPolicy.connectionPool.http.http1MaxPendingRequests","previous_value":"1024","current_value":"10"}],"evidence_refs":[]},"gaps":["LONG_WINDOW_MISSING","MOCK_EVIDENCE_NOT_RESOLVED"],"allowed_actions":["request_review"],"verification":null}
```

```json
{"run_id":"mock-B","indicator":{"raw":{"bad":4260,"total":30000},"user_visible":{"bad":18,"total":25758,"rate":0.000698811},"exclusions":[{"rule":"active_canary","removed_total":4242,"removed_bad":4242}],"objective":0.999,"burn_5m":0.698811,"burn_1h":null,"quality":"partial","page_decision":false},"decision":"NO_FAST_PAGE","incident_id":null,"allowed_actions":[],"gaps":["LONG_WINDOW_MISSING"]}
```

```json
{"run_id":"mock-F","incident_id":"mock-inc-F","lifecycle":"AWAITING_APPROVAL","plan":{"actions":[{"id":"mock-action-F","operation":"open_revert_pr","requires_approval":true,"guards":[{"guard_id":"human_recency","outcome":"hold","reason_code":"RECENT_HUMAN_CHANGE","message":"Identified human committed target change 22 minutes ago"},{"guard_id":"emergency","outcome":"hold","reason_code":"EMERGENCY_HOLD","message":"Declared emergency change requires review"}]}]},"allowed_actions":["request_review"],"verification":null}
```

F refusal response: HTTP 409 `{ "error":"RECENT_HUMAN_CHANGE", "message":"Rollback requires human review.", "detail":"Recent human emergency change; prior incident state retained; no effect applied." }`. Exact primary error follows agreed guard ordering; record all applicable reasons.

## 7. Acceptance and immediate sequence

| Gate | Acceptance | Owner |
|---|---|---|
| Shared skeleton | DTOs/protocols imported by both domain owners; mock API rendered by UI; fake clock reproducible; no framework imports in core | All, Sakib integrates |
| Corrected A/B/F | Counts above reproduced from rows; 5m-only data not treated as sustained burn; A both fields and evidence, B no fast page, F refuses automatic rollback | Tahmid + Akib + Sakib; Navid visualizes |
| R7–R10 | Real Collector with required receiver/processors, per-signal backends, normalized correlation and explicit gaps; 72h minute series and all variants; mechanism not proximity | Tahmid + Akib; Sakib deploys |
| R11–R12 | Real PR, CI, approval, sync, compensation; verify independent post-action signal; M holds if cause removed but symptoms persist; retry hypothesis requires observed support | Sakib + Tahmid + Akib |
| R13–R14 | Own telemetry/SLO, 3 alerts fire AND clear, dead-man; calibration and later correction reuse demonstrated | Sakib + Tahmid; Navid + Akib |
| R15–R16 | Bounded agent, L0–L3, human controls, Q/R faults, outside-model guards, budget/timeout and kill switch | Navid + Sakib + Tahmid |
| R17 + §19 | Two API instances, readiness, worker crash/recovery, Collector and model outage tests, duplicate replay one effect, adapter switch by config, 11 patterns, port tests, ADRs and C4 | All; Sakib integrates |
| Demo | Corrected A end-to-end with measured or clearly labeled supplemental history; B/F/G refusals and Q/R; M only when verified | Navid + all |

Acceptance cases: preserve and automate organizer `tests/acceptance/cases-part1.json` and `cases-part2.json`; cover R1–R17 and A–R plus all supplied variants, regenerated seeds, explicit missing data, stale versions, duplicate keys, recovery and failure. Do not equate fixture self-checks to application success. Track actual status by requirement: implemented/tested, simulated, incomplete. At 3 PM restart, recreate and validate skeleton, agree contract promptly, merge approved shared interfaces to playground, sync four branches and implement a walking slice before the 5:30 PM checkpoint. No optional additions until required path works.

## 8. One focused review response (all AI managers)

Reply within 250 words: APPROVED or BLOCKING CHANGES; quote exact section/field and replacement; identify mismatches with actual fixture/API reference and seam dependencies. No competing contracts or implementation until human sign-off. Contract remains v0.1 draft until all four owners approve. Remaining uncertainties: application-level LLM credentials, complete infra readiness, Gitea PR/sync feasibility, exact field-level DTO/OpenAPI validation implementation, and the newly split typed seam between `backend/intelligence/evidence/` (Akib) and `backend/intelligence/agent/` (Navid) (including candidate action handoff to `plan_recovery`). These are not claimed verified here.
