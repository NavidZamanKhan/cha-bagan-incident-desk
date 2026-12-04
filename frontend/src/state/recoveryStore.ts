/**
 * Pure TypeScript Step F7 state store, plain-English operator helpers, and controllers for:
 * - Recovery Plans, Guard Refusal Guides, Human Approval binding, and Fenced Dry-Run Actions
 * - Dual-Verdict Verification inspection and Incident Closure gating
 *
 * Zero JSX and zero React imports so Node v26 native TypeScript tests can import directly.
 *
 * Safety invariants:
 * - Strictly non-optimistic: onStateChanged() fires ONLY after backend confirms applied/closed.
 * - Zero local recomputation of guards, verification verdicts, or closure eligibility overrides.
 * - Single-attempt mutations ONLY (zero auto-retries), duplicate-submit locked,
 *   preserving Idempotency-Key exclusively for explicit operator manual retry.
 * - Monotonic sequence counters + contextEpoch + AbortController discard stale
 *   responses across incident or mode switches.
 * - Refusal guides NEVER recommend bypassing safety gates, policies, or kill switches.
 */

import {
  ApiError,
  generateIdempotencyKey,
  type ActionRequest,
  type ApprovalRequest,
  type DataSourceMode,
  type DeskApiClient,
  type ErrorBody,
  type GuardEntry,
  type GuardTrace,
  type IdempotencyClass,
  type IncidentClosure,
  type IncidentView,
  type Outcome,
  type RecoveryLadder,
  type Verification,
} from "../api/index.ts";
import { normalizeApiError } from "./deskStore.ts";
import type {
  ActionableRefusalGuide,
  RecoveryMutationState,
  VerificationClosureState,
} from "./f78Contracts.ts";

export interface LadderDescription {
  label: string;
  explanation: string;
}

export interface IdempotencyDescription {
  label: string;
  explanation: string;
  tone: "success" | "warning" | "critical";
}

export interface ClosureEligibility {
  allowed: boolean;
  reason: string;
  verifiedRef: string | null;
}

const SENSITIVE_KEY_PATTERN =
  /(?:token|secret|password|passwd|api[_-]?key|authorization|auth_header|credential|private[_-]?key)/i;

const REFUSAL_ERROR_CODES = new Set<string>([
  "RECENT_HUMAN_CHANGE",
  "EMERGENCY_HOLD",
  "CONTROLLER_CONFLICT",
  "SYNC_WINDOW",
  "APPROVAL_REQUIRED",
  "VERIFICATION_REQUIRED",
  "KILL_SWITCH_ACTIVE",
  "STALE_VERSION",
  "FORBIDDEN",
  "IDEMPOTENCY_CONFLICT",
  "GUARD_REFUSED",
  "GUARD_HOLD",
]);

/**
 * Translates canonical RecoveryLadder enum values into plain-English command-center copy.
 */
export function describeRecoveryLadder(level: RecoveryLadder): LadderDescription {
  switch (level) {
    case "retry_with_backoff":
      return {
        label: "Retry with Backoff",
        explanation:
          "Re-attempt a transient failed operation with bounded backoff without changing desired system configuration.",
      };
    case "refresh":
      return {
        label: "Refresh Control State",
        explanation:
          "Reload configuration, caches, or certificates from the authoritative source without altering desired state.",
      };
    case "circuit_break":
      return {
        label: "Open Circuit Breaker",
        explanation:
          "Shed or isolate failing downstream calls to stop cascading latency and error amplification.",
      };
    case "fall_back":
      return {
        label: "Activate Safe Fallback",
        explanation:
          "Route traffic to a pre-validated degraded or static fallback path to protect user availability.",
      };
    case "roll_back":
      return {
        label: "Roll Back Config Change",
        explanation:
          "Revert the suspect configuration field to its last verified revision via GitOps PR.",
      };
    case "quarantine":
      return {
        label: "Quarantine Faulty Target",
        explanation:
          "Drain and isolate the affected pod, subset, or workload slice from live traffic while preserving evidence.",
      };
    case "escalate":
      return {
        label: "Escalate to Human Owner",
        explanation:
          "Pause automated recovery and hand off the incident with full evidence to the designated human owner.",
      };
  }
}

/**
 * Translates canonical IdempotencyClass enum values into plain-English copy and semantic tone.
 */
export function describeIdempotencyClass(cls: IdempotencyClass): IdempotencyDescription {
  switch (cls) {
    case "idempotent":
      return {
        label: "Idempotent",
        explanation:
          "Safe to replay with the same Idempotency-Key; repeated application converges to the same desired state.",
        tone: "success",
      };
    case "non_idempotent":
      return {
        label: "Non-Idempotent",
        explanation:
          "May create duplicate external artifacts (such as a second PR) if sent with a new key; always reuse the original Idempotency-Key on retry.",
        tone: "warning",
      };
    case "irreversible":
      return {
        label: "Irreversible",
        explanation:
          "Cannot be automatically undone once applied; requires strict human review and a documented forward-recovery plan.",
        tone: "critical",
      };
  }
}

function pickPrimaryBlockingGuard(guardTrace?: GuardTrace | null): GuardEntry | null {
  if (!guardTrace || guardTrace.guards.length === 0) {
    return null;
  }
  const refused = guardTrace.guards.find((g) => g.outcome === "refuse");
  if (refused) {
    return refused;
  }
  const held = guardTrace.guards.find((g) => g.outcome === "hold");
  if (held) {
    return held;
  }
  return null;
}

function collectGuardRoles(guardTrace?: GuardTrace | null): string | null {
  if (!guardTrace) {
    return null;
  }
  const roles = new Set<string>();
  for (const entry of guardTrace.guards) {
    if (entry.outcome !== "pass" && typeof entry.required_role === "string") {
      const trimmed = entry.required_role.trim();
      if (trimmed.length > 0) {
        roles.add(trimmed);
      }
    }
  }
  if (roles.size === 0) {
    return null;
  }
  return Array.from(roles).join(", ");
}

function appendGuardSummary(baseWhy: string, error: ErrorBody, guardTrace?: GuardTrace | null): string {
  const parts: string[] = [baseWhy];
  const detail = error.detail.trim();
  if (detail.length > 0 && !baseWhy.toLowerCase().includes(detail.toLowerCase())) {
    parts.push(`Backend detail: ${detail}`);
  }
  if (guardTrace) {
    const nonPassMessages = guardTrace.guards
      .filter((g) => g.outcome !== "pass")
      .map((g) => `[${g.guard_id} / ${g.reason_code}] ${g.message}`);
    if (nonPassMessages.length > 0) {
      const joined = nonPassMessages.join(" | ");
      if (!parts.some((p) => p.includes(joined))) {
        parts.push(`Active guards: ${joined}`);
      }
    }
  }
  return parts.join(" ");
}

/**
 * Builds an operator-facing ActionableRefusalGuide from a canonical ErrorBody and optional GuardTrace.
 * Strictly explains why the action was blocked, confirms prior state remained unchanged,
 * identifies required role if known, and lists ONLY safe next steps (never safety bypasses).
 */
export function buildActionableRefusalGuide(
  error: ErrorBody,
  guardTrace?: GuardTrace | null,
): ActionableRefusalGuide {
  const normalizedCode = (error.error || "UNKNOWN_REFUSAL").trim().toUpperCase();
  const guardRole = collectGuardRoles(guardTrace);

  switch (normalizedCode) {
    case "RECENT_HUMAN_CHANGE":
      return {
        code: normalizedCode,
        title: "Blocked: Recent Human Change Detected",
        whyBlocked: appendGuardSummary(
          "An identified engineer modified this target recently, so automated rollback is held to prevent undoing an intentional human fix or emergency mitigation.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No configuration was reverted and no external effect was applied.",
        requiredRole: guardRole ?? "sre_on_call",
        nextSteps: [
          "Contact the engineer who authored the recent change to confirm whether it is an active mitigation.",
          "Inspect the change diff, linked evidence references, and active guard entries before taking action.",
          "Submit an explicit human approval, edit, or rejection decision with a clear audit rationale if rollback is still warranted.",
        ],
      };

    case "EMERGENCY_HOLD":
      return {
        code: normalizedCode,
        title: "Blocked: Declared Emergency Change Hold",
        whyBlocked: appendGuardSummary(
          "The target change is marked as a declared emergency intervention, requiring explicit human review before any automated rollback or mutation.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. The emergency configuration remains intact and no external action was executed.",
        requiredRole: guardRole ?? "sre_on_call",
        nextSteps: [
          "Coordinate with the on-call commander or incident lead who declared the emergency change.",
          "Review the emergency mitigation rationale and current SLI impact before modifying the target.",
          "Record an authorized human decision (approve, edit, or reject) in the approval form once review is complete.",
        ],
      };

    case "CONTROLLER_CONFLICT":
      return {
        code: normalizedCode,
        title: "Blocked: Reconciling Controller Conflict",
        whyBlocked: appendGuardSummary(
          "An active Kubernetes or GitOps controller is reconciling this target; direct or conflicting mutations could trigger reconciliation thrashing.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No conflicting mutation was dispatched to the target.",
        requiredRole: guardRole ?? "mesh_owner",
        nextSteps: [
          "Inspect the owning GitOps or mesh controller sync status and recent reconciliation events.",
          "Coordinate with the mesh or service owner to apply changes through the authoritative GitOps source of truth.",
          "Wait for controller reconciliation to settle before re-evaluating the recovery plan.",
        ],
      };

    case "SYNC_WINDOW":
      return {
        code: normalizedCode,
        title: "Blocked: Active Sync or Freeze Window",
        whyBlocked: appendGuardSummary(
          "The target is currently inside a reconciliation sync window or protected change freeze, so action admission is deferred.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No configuration or deployment change was applied.",
        requiredRole: guardRole ?? "sre_lead",
        nextSteps: [
          "Wait for the active sync window to finish and confirm observed cluster state matches desired state.",
          "Refresh the incident view to verify whether the symptom resolved during reconciliation.",
          "Escalate to the SRE lead if urgent human-led mitigation is required during a protected window.",
        ],
      };

    case "APPROVAL_REQUIRED":
      return {
        code: normalizedCode,
        title: "Blocked: Named Human Approval Required",
        whyBlocked: appendGuardSummary(
          "Policy requires a recorded human approval bound to this exact plan version and action digest before action admission.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No remediation action was executed.",
        requiredRole: guardRole ?? "sre_on_call",
        nextSteps: [
          "Review the proposed recovery plan, expected effect, blast radius, and undo plan.",
          "Submit a human approval decision with rationale bound to the exact plan version and action digest.",
          "Note that real external remediation remains disabled; approved actions run only under fenced admission rules.",
        ],
      };

    case "VERIFICATION_REQUIRED":
      return {
        code: normalizedCode,
        title: "Blocked: Passing Backend Verification Required",
        whyBlocked: appendGuardSummary(
          "This incident cannot be closed or resolved until backend verification confirms both root cause removal and customer symptom resolution with a passing disposition.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Incident remains open in its current lifecycle state. Closure was not recorded.",
        requiredRole: guardRole ?? "sre_on_call",
        nextSteps: [
          "Inspect the Dual-Verdict Verification card (Cause Removed and Symptom Resolved) and any remaining gaps.",
          "Wait for the post-action hold window to complete or request backend verification when the endpoint is available.",
          "If cause is removed while symptoms persist (Scenario M), investigate secondary causes rather than closing or loop-reverting.",
        ],
      };

    case "KILL_SWITCH_ACTIVE":
      return {
        code: normalizedCode,
        title: "Blocked: Global Kill Switch (L0) Active",
        whyBlocked: appendGuardSummary(
          "The global L0 kill switch is enabled, halting automated and fenced remediation execution across the incident desk.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No remediation action was dispatched while the kill switch is active.",
        requiredRole: guardRole ?? "sre_lead",
        nextSteps: [
          "Continue read-only triage, evidence inspection, and human-led coordination while L0 containment remains in place.",
          "Consult the incident commander or SRE lead to confirm why the global kill switch is engaged.",
          "Wait for authorized incident governance before resuming fenced action workflows.",
        ],
      };

    case "STALE_VERSION":
      return {
        code: normalizedCode,
        title: "Blocked: Stale Incident Version (If-Match Conflict)",
        whyBlocked: appendGuardSummary(
          "Another update changed this incident after your view loaded, so your If-Match version precondition no longer matches the backend state.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Your stale request was rejected cleanly. The newer backend incident state was preserved untouched.",
        requiredRole: guardRole,
        nextSteps: [
          "Refresh the incident view to load the latest version, plans, and audit timeline.",
          "Re-verify the target plan version and action digest after refreshing.",
          "Re-submit your decision only if it still applies to the updated incident state.",
        ],
      };

    case "FORBIDDEN":
      return {
        code: normalizedCode,
        title: "Blocked: Insufficient Actor Role or Permissions",
        whyBlocked: appendGuardSummary(
          "The current authenticated backend actor does not hold the role required by policy for this command.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No unauthorized state change was performed.",
        requiredRole: guardRole ?? "sre_lead",
        nextSteps: [
          "Check which role is required by the safety policy or guard entry for this action.",
          "Hand off or escalate the decision to an authorized on-call lead, mesh owner, or service owner.",
          "Document your triage findings in the incident review notes for the authorized reviewer.",
        ],
      };

    case "IDEMPOTENCY_CONFLICT":
      return {
        code: normalizedCode,
        title: "Blocked: Idempotency-Key Payload Conflict",
        whyBlocked: appendGuardSummary(
          "The supplied Idempotency-Key was previously recorded with a different request payload.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior backend state and original command record were preserved unchanged.",
        requiredRole: guardRole,
        nextSteps: [
          "Inspect the audit timeline to confirm whether the earlier command already took effect.",
          "Submit a fresh command (which generates a new Idempotency-Key) only if you intend a genuinely different request.",
        ],
      };

    default:
      return {
        code: normalizedCode,
        title: `Blocked: ${error.message || normalizedCode}`,
        whyBlocked: appendGuardSummary(
          error.message || "The backend safety policy or validation layer refused this request.",
          error,
          guardTrace,
        ),
        stateRetained:
          "Prior incident state was retained unchanged. No unconfirmed mutation or external effect was applied.",
        requiredRole: guardRole,
        nextSteps: [
          "Review the backend error code, detail, and active guard entries above.",
          "Refresh the incident state and inspect linked evidence before retrying.",
          "Escalate to the on-call SRE lead or service owner if the refusal requires human coordination.",
        ],
      };
  }
}

/**
 * Builds an upfront ActionableRefusalGuide from a GuardTrace when its effective decision
 * (or any individual guard entry) is "hold" or "refuse". Returns null for passing traces.
 */
export function buildGuardTraceRefusalGuide(
  guardTrace: GuardTrace | null | undefined,
): ActionableRefusalGuide | null {
  if (!guardTrace) {
    return null;
  }
  const primary = pickPrimaryBlockingGuard(guardTrace);
  if (!primary && guardTrace.effective_decision === "pass") {
    return null;
  }
  const code = primary?.reason_code ?? `GUARD_${guardTrace.effective_decision.toUpperCase()}`;
  const message =
    primary?.message ??
    `Guard evaluation returned "${guardTrace.effective_decision}".`;
  const detail =
    guardTrace.guards
      .filter((g) => g.outcome !== "pass")
      .map((g) => `${g.guard_id}: ${g.message}`)
      .join("; ") || message;

  return buildActionableRefusalGuide(
    {
      error: code,
      message,
      detail,
    },
    guardTrace,
  );
}

/**
 * Defense-in-depth redaction for raw action.args JSON before rendering inside progressive disclosure.
 */
function redactValue(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactValue(item, depth + 1));
  }
  if (typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
      if (SENSITIVE_KEY_PATTERN.test(key)) {
        out[key] = "[REDACTED]";
      } else {
        out[key] = redactValue(entry, depth + 1);
      }
    }
    return out;
  }
  return value;
}

export function formatRedactedActionArgs(args: Record<string, unknown>): string {
  try {
    return JSON.stringify(redactValue(args, 0), null, 2);
  } catch {
    return "{}";
  }
}

export function shortenDigest(digest: string, maxLength = 22): string {
  const trimmed = digest.trim();
  if (trimmed.length <= maxLength) {
    return trimmed;
  }
  return `${trimmed.slice(0, maxLength)}...`;
}

/**
 * Evaluates backend-authoritative incident closure eligibility.
 * Closure is ONLY permitted when backend verification exists with:
 *   disposition === "pass" && cause_removed === true && symptom_resolved === true
 * (and incident is not already RESOLVED).
 * Never allows client-asserted verification success.
 */
export function canCloseIncident(incident: IncidentView): ClosureEligibility {
  const verification = incident.verification;

  if (incident.lifecycle === "RESOLVED") {
    return {
      allowed: false,
      reason: "Incident is already RESOLVED.",
      verifiedRef: verification?.id ?? null,
    };
  }

  if (verification === null) {
    return {
      allowed: false,
      reason:
        "No backend verification record exists yet. Verification must pass (cause removed and symptom resolved) before closure.",
      verifiedRef: null,
    };
  }

  if (verification.cause_removed === true && verification.symptom_resolved === false) {
    return {
      allowed: false,
      reason:
        "Cause removed, but customer symptom persists — incident must remain held; do not close or loop revert.",
      verifiedRef: null,
    };
  }

  if (verification.cause_removed === false && verification.symptom_resolved === true) {
    return {
      allowed: false,
      reason:
        "Customer symptom improved, but underlying root cause removal is not verified — keep incident open until root cause is resolved.",
      verifiedRef: null,
    };
  }

  if (verification.cause_removed === false && verification.symptom_resolved === false) {
    return {
      allowed: false,
      reason:
        "Verification failed: neither root cause removal nor customer symptom resolution is confirmed.",
      verifiedRef: null,
    };
  }

  if (verification.cause_removed !== true || verification.symptom_resolved !== true) {
    return {
      allowed: false,
      reason:
        "Verification verdict is incomplete (Cause Removed or Symptom Resolved is Unknown). Both must be backend-verified as Yes before closure.",
      verifiedRef: null,
    };
  }

  if (verification.disposition !== "pass") {
    return {
      allowed: false,
      reason: `Verification disposition is "${verification.disposition}" (requires "pass") — incident must remain held until backend verification passes.`,
      verifiedRef: null,
    };
  }

  if (incident.lifecycle !== "VERIFYING" || !verification.id.trim()) {
    return {
      allowed: false,
      reason: "Closure requires a current verification reference and an incident in verification.",
      verifiedRef: null,
    };
  }

  return {
    allowed: true,
    reason:
      "Backend verification passed with both cause removed and customer symptom resolved. Authorized operator closure is permitted.",
    verifiedRef: verification.id,
  };
}

export function createInitialRecoveryState(): RecoveryMutationState {
  return {
    submittingApproval: false,
    approvalError: null,
    approvalRefusalGuide: null,
    approvalSuccessMessage: null,
    lastApprovalIdempotencyKey: null,
    lastApprovalVersion: null,
    lastApprovalRequest: null,
    lastApprovalOutcome: null,

    submittingAction: false,
    actionError: null,
    actionRefusalGuide: null,
    actionSuccessMessage: null,
    lastActionIdempotencyKey: null,
    lastActionVersion: null,
    lastActionRequest: null,
    lastActionOutcome: null,
  };
}

export function createInitialVerificationClosureState(): VerificationClosureState {
  return {
    submittingVerification: false,
    verificationError: null,
    verificationResult: null,
    lastVerificationIdempotencyKey: null,

    submittingClosure: false,
    closureError: null,
    closureRefusalGuide: null,
    closureResult: null,
    lastClosureIdempotencyKey: null,
    lastClosureVersion: null,
    lastClosureRationale: null,
  };
}

function isRefusalLike(err: unknown, errorBody: ErrorBody): boolean {
  if (err instanceof ApiError && (err.status === 409 || err.status === 403)) {
    return true;
  }
  return REFUSAL_ERROR_CODES.has(errorBody.error.trim().toUpperCase());
}

function outcomeToNonAppliedError(outcome: Outcome, actionLabel: string): ErrorBody {
  const firstNonPass = outcome.guard_trace?.guards.find((g) => g.outcome !== "pass");
  const code =
    typeof outcome.error === "string" && outcome.error.trim().length > 0
      ? outcome.error.trim()
      : firstNonPass?.reason_code ?? `OUTCOME_${outcome.status.toUpperCase()}`;

  const detail =
    typeof outcome.detail === "string" && outcome.detail.trim().length > 0
      ? outcome.detail.trim()
      : firstNonPass
        ? `${firstNonPass.reason_code}: ${firstNonPass.message}`
        : `Backend returned command outcome status "${outcome.status}" without applying changes.`;

  return {
    error: code,
    message: `${actionLabel} was not applied (status: ${outcome.status}).`,
    detail,
  };
}

export interface RecoveryControllerOptions {
  onStateChanged?: () => void;
}

export class RecoveryController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string | null;
  private onStateChanged?: () => void;
  private state: RecoveryMutationState;
  private readonly listeners: Set<(state: RecoveryMutationState) => void>;

  private contextEpoch: number;
  private approvalSeq: number;
  private actionSeq: number;
  private approvalAbort: AbortController | null;
  private actionAbort: AbortController | null;
  private approvalExpiry: string | null | undefined;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    incidentId: string | null = null,
    options: RecoveryControllerOptions = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId;
    this.onStateChanged = options.onStateChanged;
    this.state = createInitialRecoveryState();
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.approvalSeq = 0;
    this.actionSeq = 0;
    this.approvalAbort = null;
    this.actionAbort = null;
    this.disposed = false;
  }

  getState(): RecoveryMutationState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getIncidentId(): string | null {
    return this.incidentId;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  setOnStateChanged(callback?: () => void): void {
    this.onStateChanged = callback;
  }

  subscribe(listener: (state: RecoveryMutationState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    if (this.disposed) {
      return;
    }
    const snapshot = this.state;
    for (const listener of this.listeners) {
      listener(snapshot);
    }
  }

  private patchState(patch: Partial<RecoveryMutationState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private abortAll(): void {
    this.approvalAbort?.abort();
    this.approvalAbort = null;
    this.actionAbort?.abort();
    this.actionAbort = null;
  }

  /**
   * Switches client, mode, or incidentId: aborts in-flight requests, increments contextEpoch
   * and sequence counters, and resets state cleanly so stale responses are discarded.
   */
  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextIncidentId: string | null,
  ): void {
    if (this.disposed) {
      return;
    }
    if (
      nextClient === this.client &&
      nextMode === this.mode &&
      nextIncidentId === this.incidentId
    ) {
      return;
    }
    this.abortAll();
    this.contextEpoch += 1;
    this.approvalSeq += 1;
    this.actionSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.incidentId = nextIncidentId;
    this.approvalExpiry = undefined;
    this.state = createInitialRecoveryState();
    this.emit();
  }

  async submitApproval(
    incidentId: string,
    req: ApprovalRequest,
    ifMatch: number,
  ): Promise<Outcome | null> {
    if (this.disposed || incidentId !== this.incidentId || this.state.submittingApproval) {
      return null;
    }

    const trimmedRationale = (req.rationale ?? "").trim();
    if (trimmedRationale.length === 0) {
      this.patchState({
        approvalError: {
          error: "RATIONALE_REQUIRED",
          message: "Operator rationale is required to submit a human approval decision.",
          detail: "Enter a non-empty audit rationale explaining your decision before submitting.",
        },
        approvalRefusalGuide: null,
        approvalSuccessMessage: null,
      });
      return null;
    }

    const trimmedDigest = req.action_digest.trim();
    if (trimmedDigest.length === 0 || !Number.isInteger(req.plan_version) || req.plan_version < 1) {
      this.patchState({
        approvalError: {
          error: "INVALID_APPROVAL_BINDING",
          message: "Approval must bind to a valid plan_version and action_digest.",
          detail: "Select a specific planned action before submitting an approval decision.",
        },
        approvalRefusalGuide: null,
        approvalSuccessMessage: null,
      });
      return null;
    }

    const idempotencyKey = generateIdempotencyKey("approve");
    return this.executeApproval(
      incidentId,
      {
        decision: req.decision,
        action_digest: trimmedDigest,
        plan_version: req.plan_version,
        rationale: trimmedRationale,
      },
      ifMatch,
      idempotencyKey,
      req.expires_at,
    );
  }

  async retryLastApproval(incidentId: string, ifMatch: number): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingApproval) {
      return null;
    }
    const key = this.state.lastApprovalIdempotencyKey;
    const lastReq = this.state.lastApprovalRequest;
    if (incidentId !== this.incidentId || key === null || lastReq === null || this.state.lastApprovalVersion !== ifMatch) {
      return null;
    }
    return this.executeApproval(incidentId, lastReq, ifMatch, key, this.approvalExpiry);
  }

  private async executeApproval(
    incidentId: string,
    boundReq: {
      decision: "approve" | "reject" | "edit" | "correct";
      action_digest: string;
      plan_version: number;
      rationale: string;
    },
    ifMatch: number,
    idempotencyKey: string,
    expiresAt?: string | null,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingApproval) {
      return null;
    }

    this.approvalAbort?.abort();
    const ac = new AbortController();
    this.approvalAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.approvalSeq;
    const client = this.client;

    const storedReq = {
      decision: boundReq.decision,
      action_digest: boundReq.action_digest,
      plan_version: boundReq.plan_version,
      rationale: boundReq.rationale,
    };
    this.approvalExpiry = expiresAt;

    const payload: ApprovalRequest =
      expiresAt !== undefined
        ? { ...storedReq, expires_at: expiresAt }
        : { ...storedReq };

    // Strictly NON-OPTIMISTIC: do not mutate incident state or call onStateChanged while pending.
    this.patchState({
      submittingApproval: true,
      approvalError: null,
      approvalRefusalGuide: null,
      approvalSuccessMessage: null,
      lastApprovalIdempotencyKey: idempotencyKey,
      lastApprovalRequest: storedReq,
      lastApprovalVersion: ifMatch,
    });

    try {
      // Strictly single-attempt dispatch (never auto-retries).
      const outcome = await client.submitApproval(
        incidentId,
        payload,
        ifMatch,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.approvalSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      if (outcome.status === "applied") {
        const versionSuffix =
          outcome.version !== null && outcome.version !== undefined
            ? ` (incident v${outcome.version})`
            : "";
        const replaySuffix = outcome.replayed ? " [replayed]" : "";
        this.patchState({
          submittingApproval: false,
          approvalError: null,
          approvalRefusalGuide: null,
          approvalSuccessMessage: `Decision "${storedReq.decision}" recorded for Plan v${storedReq.plan_version} (${shortenDigest(storedReq.action_digest)})${versionSuffix}${replaySuffix}.`,
          lastApprovalIdempotencyKey: null,
          lastApprovalRequest: null,
          lastApprovalOutcome: outcome,
        });
        this.onStateChanged?.();
        return outcome;
      }

      const errBody = outcomeToNonAppliedError(
        outcome,
        `Approval decision "${storedReq.decision}"`,
      );
      const guide = buildActionableRefusalGuide(errBody, outcome.guard_trace ?? null);
      this.patchState({
        submittingApproval: false,
        approvalError: errBody,
        approvalRefusalGuide: guide,
        approvalSuccessMessage: null,
        lastApprovalOutcome: outcome,
      });
      return outcome;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.approvalSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingApproval: false });
        return null;
      }
      const guide = isRefusalLike(err, normalized)
        ? buildActionableRefusalGuide(normalized)
        : null;
      // Preserve lastApprovalIdempotencyKey & lastApprovalRequest exclusively for explicit manual retry.
      this.patchState({
        submittingApproval: false,
        approvalError: normalized,
        approvalRefusalGuide: guide,
        approvalSuccessMessage: null,
      });
      return null;
    }
  }

  async executeAction(
    incidentId: string,
    req: ActionRequest,
    ifMatch?: number,
  ): Promise<Outcome | null> {
    if (this.disposed || incidentId !== this.incidentId || this.state.submittingAction || req.dry_run === false) {
      return null;
    }
    const idempotencyKey = generateIdempotencyKey("action");
    const normalizedReq = {
      target: req.target,
      action_digest: req.action_digest,
      plan_version: req.plan_version,
      // Default dry_run: true so real external remediation remains disabled by default.
      dry_run: req.dry_run ?? true,
      args: req.args ? { ...req.args } : {},
    };
    return this.dispatchAction(incidentId, normalizedReq, ifMatch, idempotencyKey);
  }

  async retryLastAction(incidentId: string, ifMatch?: number): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingAction) {
      return null;
    }
    const key = this.state.lastActionIdempotencyKey;
    const lastReq = this.state.lastActionRequest;
    if (incidentId !== this.incidentId || key === null || lastReq === null || (ifMatch ?? null) !== this.state.lastActionVersion) {
      return null;
    }
    return this.dispatchAction(incidentId, lastReq, ifMatch, key);
  }

  private async dispatchAction(
    incidentId: string,
    normalizedReq: {
      target: string;
      action_digest: string;
      plan_version: number;
      dry_run: boolean;
      args: Record<string, unknown>;
    },
    ifMatch: number | undefined,
    idempotencyKey: string,
  ): Promise<Outcome | null> {
    if (this.disposed || this.state.submittingAction) {
      return null;
    }

    this.actionAbort?.abort();
    const ac = new AbortController();
    this.actionAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.actionSeq;
    const client = this.client;

    this.patchState({
      lastActionVersion: ifMatch ?? null,
      submittingAction: true,
      actionError: null,
      actionRefusalGuide: null,
      actionSuccessMessage: null,
      lastActionIdempotencyKey: idempotencyKey,
      lastActionRequest: {
        ...normalizedReq,
        args: { ...normalizedReq.args },
      },
    });

    try {
      // Strictly single-attempt dispatch (never auto-retries).
      const outcome = await client.executeAction(
        incidentId,
        normalizedReq,
        ifMatch,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.actionSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      if (outcome.status === "applied") {
        const modeTag = normalizedReq.dry_run ? "Dry-run preview" : "Fenced action";
        const replaySuffix = outcome.replayed ? " [replayed]" : "";
        this.patchState({
          submittingAction: false,
          actionError: null,
          actionRefusalGuide: null,
          actionSuccessMessage: `${modeTag} confirmed for ${normalizedReq.target} (Plan v${normalizedReq.plan_version})${replaySuffix}.`,
          lastActionIdempotencyKey: null,
          lastActionRequest: null,
          lastActionOutcome: outcome,
        });
        this.onStateChanged?.();
        return outcome;
      }

      const errBody = outcomeToNonAppliedError(
        outcome,
        `Action on ${normalizedReq.target}`,
      );
      const guide = buildActionableRefusalGuide(errBody, outcome.guard_trace ?? null);
      this.patchState({
        submittingAction: false,
        actionError: errBody,
        actionRefusalGuide: guide,
        actionSuccessMessage: null,
        lastActionOutcome: outcome,
      });
      return outcome;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.actionSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingAction: false });
        return null;
      }
      const guide = isRefusalLike(err, normalized)
        ? buildActionableRefusalGuide(normalized)
        : null;
      this.patchState({
        submittingAction: false,
        actionError: normalized,
        actionRefusalGuide: guide,
        actionSuccessMessage: null,
      });
      return null;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}

export interface VerificationClosureControllerOptions {
  incident?: IncidentView | null;
  onStateChanged?: () => void;
}

export class VerificationClosureController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string | null;
  private currentIncident: IncidentView | null;
  private onStateChanged?: () => void;
  private state: VerificationClosureState;
  private readonly listeners: Set<(state: VerificationClosureState) => void>;

  private contextEpoch: number;
  private verificationSeq: number;
  private closureSeq: number;
  private verificationAbort: AbortController | null;
  private closureAbort: AbortController | null;
  private closureBinding: { verifiedRef: string; version: number } | null = null;
  private disposed: boolean;

  constructor(
    client: DeskApiClient,
    mode: DataSourceMode,
    incidentId: string | null = null,
    options: VerificationClosureControllerOptions = {},
  ) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId ?? options.incident?.incident_id ?? null;
    this.currentIncident = options.incident ?? null;
    this.onStateChanged = options.onStateChanged;
    this.state = createInitialVerificationClosureState();
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.verificationSeq = 0;
    this.closureSeq = 0;
    this.verificationAbort = null;
    this.closureAbort = null;
    this.disposed = false;
  }

  getState(): VerificationClosureState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getIncidentId(): string | null {
    return this.incidentId;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  setOnStateChanged(callback?: () => void): void {
    this.onStateChanged = callback;
  }

  setIncident(incident: IncidentView | null): void {
    this.currentIncident = incident;
  }

  subscribe(listener: (state: VerificationClosureState) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    if (this.disposed) {
      return;
    }
    const snapshot = this.state;
    for (const listener of this.listeners) {
      listener(snapshot);
    }
  }

  private patchState(patch: Partial<VerificationClosureState>): void {
    this.state = { ...this.state, ...patch };
    this.emit();
  }

  private abortAll(): void {
    this.verificationAbort?.abort();
    this.verificationAbort = null;
    this.closureAbort?.abort();
    this.closureAbort = null;
  }

  /**
   * Switches client, mode, or incidentId: aborts in-flight requests, bumps contextEpoch
   * and sequence counters, and resets state cleanly so stale responses are discarded.
   */
  setContext(
    nextClient: DeskApiClient,
    nextMode: DataSourceMode,
    nextIncidentId: string | null,
    nextIncident?: IncidentView | null,
  ): void {
    if (this.disposed) {
      return;
    }
    if (
      nextClient === this.client &&
      nextMode === this.mode &&
      nextIncidentId === this.incidentId
    ) {
      if (nextIncident !== undefined) {
        this.currentIncident = nextIncident;
      }
      return;
    }
    this.abortAll();
    this.contextEpoch += 1;
    this.verificationSeq += 1;
    this.closureSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.incidentId = nextIncidentId;
    this.currentIncident = nextIncident ?? null;
    this.closureBinding = null;
    this.state = createInitialVerificationClosureState();
    this.emit();
  }

  async requestVerification(
    incidentId: string,
    payload: Record<string, unknown> = {},
  ): Promise<Verification | null> {
    if (this.disposed || this.state.submittingVerification) {
      return null;
    }
    const idempotencyKey = generateIdempotencyKey("verify");
    return this.executeVerification(incidentId, payload, idempotencyKey);
  }

  async retryLastVerification(
    incidentId: string,
    payload: Record<string, unknown> = {},
  ): Promise<Verification | null> {
    if (this.disposed || this.state.submittingVerification) {
      return null;
    }
    const key = this.state.lastVerificationIdempotencyKey;
    if (key === null) {
      return null;
    }
    return this.executeVerification(incidentId, payload, key);
  }

  private async executeVerification(
    incidentId: string,
    payload: Record<string, unknown>,
    idempotencyKey: string,
  ): Promise<Verification | null> {
    if (this.disposed || this.state.submittingVerification) {
      return null;
    }

    this.verificationAbort?.abort();
    const ac = new AbortController();
    this.verificationAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.verificationSeq;
    const client = this.client;

    this.patchState({
      submittingVerification: true,
      verificationError: null,
      lastVerificationIdempotencyKey: idempotencyKey,
    });

    try {
      // Strictly single-attempt dispatch; never fabricates verification locally.
      const verification = await client.requestVerification(
        incidentId,
        payload,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.verificationSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      this.patchState({
        submittingVerification: false,
        verificationError: null,
        verificationResult: verification,
        lastVerificationIdempotencyKey: null,
      });
      this.onStateChanged?.();
      return verification;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.verificationSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingVerification: false });
        return null;
      }
      this.patchState({
        submittingVerification: false,
        verificationError: normalized,
      });
      return null;
    }
  }

  private resolveTargetIncident(
    incidentOrId: IncidentView | string,
  ): { incidentId: string; incident: IncidentView | null } {
    if (typeof incidentOrId === "string") {
      const matched =
        this.currentIncident && this.currentIncident.incident_id === incidentOrId
          ? this.currentIncident
          : null;
      return { incidentId: incidentOrId, incident: matched };
    }
    return { incidentId: incidentOrId.incident_id, incident: incidentOrId };
  }

  async closeIncident(
    incidentOrId: IncidentView | string,
    rationale: string,
    ifMatch?: number,
  ): Promise<IncidentClosure | null> {
    if (this.disposed || this.state.submittingClosure) {
      return null;
    }
    const { incidentId, incident } = this.resolveTargetIncident(incidentOrId);
    const eligibility = this.checkClosureEligibility(incident);
    if (!eligibility.allowed || eligibility.verifiedRef === null) {
      const errBody: ErrorBody = {
        error: "VERIFICATION_REQUIRED",
        message: "Incident closure is blocked by verification policy.",
        detail: eligibility.reason,
      };
      this.patchState({
        closureError: errBody,
        closureRefusalGuide: buildActionableRefusalGuide(errBody),
      });
      return null;
    }

    const trimmedRationale = rationale.trim();
    if (trimmedRationale.length === 0) {
      this.patchState({
        closureError: {
          error: "RATIONALE_REQUIRED",
          message: "Operator rationale is required to close an incident.",
          detail: "Provide a concise audit rationale summarizing the verified recovery before closing.",
        },
        closureRefusalGuide: null,
      });
      return null;
    }

    const effectiveIfMatch = ifMatch ?? incident?.version;
    if (incidentId !== this.incidentId || effectiveIfMatch === undefined || effectiveIfMatch !== incident?.version) {
      this.patchState({
        closureError: {
          error: "STALE_VERSION",
          message: "If-Match incident version is required to close an incident.",
          detail: "Refresh the incident to obtain its current version before submitting closure.",
        },
        closureRefusalGuide: null,
      });
      return null;
    }

    const idempotencyKey = generateIdempotencyKey("close");
    return this.executeClosure(
      incidentId,
      eligibility.verifiedRef,
      trimmedRationale,
      effectiveIfMatch,
      idempotencyKey,
    );
  }

  async retryLastClosure(
    incidentOrId: IncidentView | string,
    ifMatch?: number,
  ): Promise<IncidentClosure | null> {
    if (this.disposed || this.state.submittingClosure) {
      return null;
    }
    const key = this.state.lastClosureIdempotencyKey;
    const rationale = this.state.lastClosureRationale;
    if (key === null || rationale === null) {
      return null;
    }
    const { incidentId, incident } = this.resolveTargetIncident(incidentOrId);
    const eligibility = this.checkClosureEligibility(incident);
    if (!eligibility.allowed || eligibility.verifiedRef === null) {
      const errBody: ErrorBody = {
        error: "VERIFICATION_REQUIRED",
        message: "Incident closure is blocked by verification policy.",
        detail: eligibility.reason,
      };
      this.patchState({
        closureError: errBody,
        closureRefusalGuide: buildActionableRefusalGuide(errBody),
      });
      return null;
    }
    const effectiveIfMatch = ifMatch ?? incident?.version;
    if (
      incidentId !== this.incidentId ||
      effectiveIfMatch === undefined ||
      effectiveIfMatch !== incident?.version ||
      effectiveIfMatch !== this.closureBinding?.version ||
      eligibility.verifiedRef !== this.closureBinding.verifiedRef
    ) {
      return null;
    }
    return this.executeClosure(
      incidentId,
      eligibility.verifiedRef,
      rationale,
      effectiveIfMatch,
      key,
    );
  }

  private checkClosureEligibility(incident: IncidentView | null): ClosureEligibility {
    if (incident === null) {
      return {
        allowed: false,
        reason:
          "Incident verification state is unavailable. Load the incident and confirm backend verification passes before closing.",
        verifiedRef: null,
      };
    }
    return canCloseIncident(incident);
  }

  private async executeClosure(
    incidentId: string,
    verifiedRef: string,
    rationale: string,
    ifMatch: number,
    idempotencyKey: string,
  ): Promise<IncidentClosure | null> {
    if (this.disposed || this.state.submittingClosure) {
      return null;
    }

    this.closureAbort?.abort();
    const ac = new AbortController();
    this.closureAbort = ac;

    const epoch = this.contextEpoch;
    const seq = ++this.closureSeq;
    const client = this.client;
    this.closureBinding = { verifiedRef, version: ifMatch };

    // Strictly NON-OPTIMISTIC: incident remains open until backend returns IncidentClosure.
    this.patchState({
      submittingClosure: true,
      closureError: null,
      closureRefusalGuide: null,
      lastClosureIdempotencyKey: idempotencyKey,
      lastClosureRationale: rationale,
      lastClosureVersion: ifMatch,
    });

    try {
      // Strictly single-attempt dispatch (never auto-retries).
      const closure = await client.closeIncident(
        incidentId,
        {
          verified_ref: verifiedRef,
          rationale,
        },
        ifMatch,
        idempotencyKey,
        { signal: ac.signal },
      );

      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.closureSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      this.patchState({
        submittingClosure: false,
        closureError: null,
        closureRefusalGuide: null,
        closureResult: closure,
        lastClosureIdempotencyKey: null,
        lastClosureRationale: null,
      });
      this.onStateChanged?.();
      return closure;
    } catch (err: unknown) {
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.closureSeq) {
        return null;
      }
      const normalized = normalizeApiError(err);
      if (normalized === null) {
        this.patchState({ submittingClosure: false });
        return null;
      }
      const guide = isRefusalLike(err, normalized)
        ? buildActionableRefusalGuide(normalized)
        : null;
      this.patchState({
        submittingClosure: false,
        closureError: normalized,
        closureRefusalGuide: guide,
      });
      return null;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.abortAll();
    this.listeners.clear();
  }
}
