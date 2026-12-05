# G1 synthetic controller inventory review request

@NavidZamanKhan: please review the source contract below for the G1 generator. This is a handoff request, not an approved change to shared contracts or a claim that a controller exists.

The generated telemetry currently has `context.services` but no `context.controllers`. After a real human approves the exact canonical plan action, the platform reconstructs the generated telemetry from persisted parameters and its source hash. The authoritative safety snapshot then cannot identify a controller for the changed `config_revisions[].repository`, so `/actions` refuses with `SAFETY_HOLD / CONTROLLER_STATE_UNKNOWN`. The focused PostgreSQL test proves no outbox effect is created.

The existing platform parser accepts only an explicit `context.controllers` list:

- `[]` means the source positively attests that no controller exists. Missing `controllers` is unknown; please do not use an empty list merely to clear the hold.
- For a configured controller, exactly one row must have `path` equal to the selected revision's `repository` (currently `infra/mesh` for the generated connection-pool incident).
- That row must have `name: "argocd"`, boolean `self_heal` and `auto_sync`, with at least one true. Optional `sync_window` may be `allow` or `deny`; `deny` preserves a safety hold.
- The selected revision remains bound by `object_kind`, `object_name`, exact `commit_sha`, and `committed_at`. The inventory must belong to the same deterministic generated run and its validated source hash; platform admission will reject unverified or cross-run inventory.

Please identify the authoritative source for this *simulated* inventory and the value it should produce for each G1 mechanism. The record must be explicitly labelled simulated and must never assert that a real Argo CD controller synchronized or applied the revision. I can bind the reviewed source through the existing platform snapshot path without changing `evaluate_guards` or the shared DTOs.

Separate downstream platform work remains: after an actually admitted simulated action and durable worker receipt, independent post-fix samples and a simulated sync observation must be bound to that action, target, revision, receipt, and observation window. Existing live telemetry and trusted-sync gates must not mistake these for production evidence. Until those sources exist, verification stays `unknown` and closure stays blocked.

## Platform post-fix source boundary

The `ACTION_EXECUTED` worker event now persists the provider-returned `receipt` after checking its effect key and target against the admitted command. It also records `target`, `requested_target`, `requested_target_revision`, `provider_ref`, `applied_at`, `simulated: true`, and `external_execution: false`. The revision is explicitly **requested**, not attested as applied. A synthetic verifier must bind observations to this exact event and receipt; a client-supplied `VerificationRequest` is not a trusted telemetry or sync source.

The current server-side `PostFixEvidence` accepts only `telemetry` or `fixture-replay`. The former requires external execution and real Prometheus/Loki evidence; the latter requires the corrected fixture profile, so neither authorizes a generated simulated result. A platform-owned synthetic source needs its own explicitly simulated provenance, the same run/incident and action event, the receipt digest, effect key, provider reference, target/revision, source digest, and an observation time after the executed effect. It must derive observations independently of the pre-action incident telemetry and report failure or uncertainty as measured; it cannot be a canned success response.

The existing verifier requires at least three contiguous one-minute post-action windows, measured SLI with at least ten requests per usable interval, the configured objective, a minimum 180-second hold, and at least 0.95 coverage. It computes `cause_removed` from an applied receipt plus sync observation and `symptom_resolved` from post-effect SLI separately. A simulated sync observation must be explicitly labelled simulated, tied to the exact target and desired revision, and based on the simulated provider's observed state after the effect. It must never satisfy the live trusted-controller gate or be described as actual Argo CD synchronization. Absent or mismatched source data yields `unknown`/`HOLD`, preventing closure and PIR success.
