/**
 * Pure TypeScript Step F5 view-model helpers and race-safe EvidenceLookupController.
 * Zero JSX and zero React imports so Node v26 native TypeScript tests can import directly.
 *
 * Guarantees:
 * - Zero fabricated evidence ref IDs or local causal recomputation.
 * - CauseCandidate.score is always formatted as a plain relative ranking score (NEVER "%").
 * - Pending backend attribution review actions are explicitly reported unavailable with catalog reason.
 * - Race-safe GET /api/v1/evidence/{ref} lookups via per-ref AbortController, monotonic requestSeq,
 *   and contextEpoch resets whenever incident_id, mode, or client changes.
 * - Strict mode isolation: live errors are preserved as canonical ErrorBody and NEVER fall back to mock.
 */

import {
  API_ENDPOINT_CATALOG,
  type Attribution,
  type DataSourceMode,
  type DeskApiClient,
  type EndpointImplementationStatus,
  type EvidenceRef,
  type FieldFinding,
  type IncidentView,
} from "../api/index.ts";
import { normalizeApiError } from "./deskStore.ts";
import type { EvidenceLookupEntry } from "./f456Contracts.ts";

export const RELATIVE_RANKING_SCORE_LABEL =
  "Relative Ranking Score (not a calibrated probability)";

export interface AttributionActionAvailability {
  available: boolean;
  reason: string;
  method: string;
  path: string;
  status: EndpointImplementationStatus;
}

export interface EvidenceLookupState {
  incidentId: string;
  mode: DataSourceMode;
  selectedRef: string | null;
  entries: Readonly<Record<string, EvidenceLookupEntry>>;
}

function pushUniqueRef(target: string[], seen: Set<string>, rawRef: unknown): void {
  if (typeof rawRef !== "string") {
    return;
  }
  const trimmed = rawRef.trim();
  if (trimmed.length === 0 || seen.has(trimmed)) {
    return;
  }
  seen.add(trimmed);
  target.push(trimmed);
}

/**
 * Collects unique, ordered backend-referenced evidence IDs from an IncidentView:
 * - incident.sli_refs
 * - incident.attribution.findings[].evidence_refs
 * - incident.attribution.ranked_candidates.candidates[].{support, against, fields[].evidence_refs}
 * - incident.plans[].actions[].{evidence_refs, guards.guards[].evidence_refs}
 * Never fabricates or synthesizes ref IDs.
 */
export function collectIncidentEvidenceRefs(incident: IncidentView): string[] {
  const ordered: string[] = [];
  const seen = new Set<string>();

  for (const ref of incident.sli_refs) {
    pushUniqueRef(ordered, seen, ref);
  }

  if (incident.attribution !== null) {
    for (const finding of incident.attribution.findings) {
      for (const ref of finding.evidence_refs) {
        pushUniqueRef(ordered, seen, ref);
      }
    }

    for (const candidate of incident.attribution.ranked_candidates.candidates) {
      for (const ref of candidate.support) {
        pushUniqueRef(ordered, seen, ref);
      }
      for (const ref of candidate.against) {
        pushUniqueRef(ordered, seen, ref);
      }
      for (const fieldFinding of candidate.fields) {
        for (const ref of fieldFinding.evidence_refs) {
          pushUniqueRef(ordered, seen, ref);
        }
      }
    }
  }

  for (const plan of incident.plans) {
    for (const action of plan.actions) {
      for (const ref of action.evidence_refs) {
        pushUniqueRef(ordered, seen, ref);
      }
      if (action.guards) {
        for (const guard of action.guards.guards) {
          for (const ref of guard.evidence_refs) {
            pushUniqueRef(ordered, seen, ref);
          }
        }
      }
    }
  }

  return ordered;
}

/**
 * Pure client-side substring filter for evidence ref IDs without altering backend data.
 */
export function filterEvidenceRefs(refs: readonly string[], query: string): string[] {
  const normalized = query.trim().toLowerCase();
  if (normalized.length === 0) {
    return [...refs];
  }
  return refs.filter((ref) => ref.toLowerCase().includes(normalized));
}

function buildDiffKey(finding: FieldFinding): string {
  const prev = finding.previous === null ? "__NULL__" : `V:${finding.previous}`;
  const curr = finding.current === null ? "__NULL__" : `V:${finding.current}`;
  return `${finding.entity}\u0000${finding.field}\u0000${prev}\u0000${curr}\u0000${finding.change_ref}`;
}

/**
 * Extracts unique FieldFinding configuration diffs verbatim from attribution.findings
 * and attribution.ranked_candidates.candidates[].fields, preserving nulls and order.
 */
export function collectConfigDiffs(attribution: Attribution | null): FieldFinding[] {
  if (attribution === null) {
    return [];
  }

  const ordered: FieldFinding[] = [];
  const byKey = new Map<string, FieldFinding>();

  const ingest = (finding: FieldFinding) => {
    const key = buildDiffKey(finding);
    const existing = byKey.get(key);
    if (!existing) {
      const uniqueRefs: string[] = [];
      const seenRefs = new Set<string>();
      for (const ref of finding.evidence_refs) {
        pushUniqueRef(uniqueRefs, seenRefs, ref);
      }
      const copy: FieldFinding = {
        entity: finding.entity,
        field: finding.field,
        previous: finding.previous,
        current: finding.current,
        change_ref: finding.change_ref,
        evidence_refs: uniqueRefs,
      };
      byKey.set(key, copy);
      ordered.push(copy);
      return;
    }

    const seenRefs = new Set<string>(existing.evidence_refs);
    for (const ref of finding.evidence_refs) {
      pushUniqueRef(existing.evidence_refs, seenRefs, ref);
    }
  };

  for (const finding of attribution.findings) {
    ingest(finding);
  }

  for (const candidate of attribution.ranked_candidates.candidates) {
    for (const fieldFinding of candidate.fields) {
      ingest(fieldFinding);
    }
  }

  return ordered;
}

/**
 * Formats CauseCandidate.score as a plain relative ranking score (e.g., "0.96").
 * NEVER renders "%" or converts to a probability/confidence percentage.
 * Preserves null/undefined/non-finite values explicitly as "Unknown".
 */
export function formatRelativeRankingScore(score: number | null | undefined): string {
  if (score === null || score === undefined || !Number.isFinite(score)) {
    return "Unknown";
  }
  return score.toFixed(2);
}

/**
 * Evaluates whether operator attribution review controls (Confirm / Correct / Decline)
 * are available based on API_ENDPOINT_CATALOG.attribution.
 * Never fabricates mutations when the backend route is marked pending_backend.
 */
export function getAttributionActionAvailability(
  mode: DataSourceMode,
): AttributionActionAvailability {
  const meta = API_ENDPOINT_CATALOG.attribution;
  const method = meta?.method ?? "POST";
  const path = meta?.path ?? "/api/v1/incidents/{id}/attribution";
  const status: EndpointImplementationStatus = meta?.status ?? "pending_backend";
  const note = meta?.note ?? "OpenAPI contract route; pending backend wiring";

  if (status !== "implemented") {
    const baseReason = `${method} ${path} — ${note}`;
    const reason =
      mode === "mock"
        ? `${baseReason} (disabled in mock mode as well; pending routes are never fabricated).`
        : baseReason;
    return {
      available: false,
      reason,
      method,
      path,
      status,
    };
  }

  return {
    available: true,
    reason: `${method} ${path} — ${note}`,
    method,
    path,
    status,
  };
}

export function createInitialEvidenceLookupState(
  incidentId: string,
  mode: DataSourceMode,
): EvidenceLookupState {
  return {
    incidentId,
    mode,
    selectedRef: null,
    entries: {},
  };
}

/**
 * Race-safe evidence drill-down controller for GET /api/v1/evidence/{ref}.
 * Maintains per-ref AbortControllers, a monotonic requestSeq, and a contextEpoch
 * that aborts all in-flight fetches and resets state on incident_id, mode, or client change.
 */
export class EvidenceLookupController {
  private client: DeskApiClient;
  private mode: DataSourceMode;
  private incidentId: string;
  private state: EvidenceLookupState;
  private readonly listeners: Set<(state: EvidenceLookupState) => void>;

  private contextEpoch: number;
  private requestSeq: number;
  private readonly inFlightAborts: Map<string, AbortController>;
  private disposed: boolean;

  constructor(client: DeskApiClient, mode: DataSourceMode, incidentId: string) {
    this.client = client;
    this.mode = mode;
    this.incidentId = incidentId;
    this.state = createInitialEvidenceLookupState(incidentId, mode);
    this.listeners = new Set();

    this.contextEpoch = 0;
    this.requestSeq = 0;
    this.inFlightAborts = new Map();
    this.disposed = false;
  }

  getState(): EvidenceLookupState {
    return this.state;
  }

  getMode(): DataSourceMode {
    return this.mode;
  }

  getIncidentId(): string {
    return this.incidentId;
  }

  getEntry(ref: string): EvidenceLookupEntry | null {
    return this.state.entries[ref] ?? null;
  }

  getActiveEntry(): EvidenceLookupEntry | null {
    const selected = this.state.selectedRef;
    if (selected === null) {
      return null;
    }
    return this.state.entries[selected] ?? null;
  }

  isDisposed(): boolean {
    return this.disposed;
  }

  subscribe(listener: (state: EvidenceLookupState) => void): () => void {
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

  private abortAllInFlight(): void {
    for (const ac of this.inFlightAborts.values()) {
      ac.abort();
    }
    this.inFlightAborts.clear();
  }

  private dropLoadingEntries(): Record<string, EvidenceLookupEntry> {
    const nextEntries: Record<string, EvidenceLookupEntry> = {};
    for (const [key, entry] of Object.entries(this.state.entries)) {
      if (!entry.loading) {
        nextEntries[key] = entry;
      }
    }
    return nextEntries;
  }

  /**
   * Resets and aborts all in-flight fetches whenever client, mode, or incidentId changes.
   * No-ops if all three are unchanged so background incident polling preserves selection.
   */
  setContext(nextClient: DeskApiClient, nextMode: DataSourceMode, nextIncidentId: string): void {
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

    this.abortAllInFlight();
    this.contextEpoch += 1;
    this.requestSeq += 1;
    this.client = nextClient;
    this.mode = nextMode;
    this.incidentId = nextIncidentId;
    this.state = createInitialEvidenceLookupState(nextIncidentId, nextMode);
    this.emit();
  }

  clearSelection(): void {
    if (this.disposed) {
      return;
    }
    this.abortAllInFlight();
    this.requestSeq += 1;
    this.state = {
      ...this.state,
      selectedRef: null,
      entries: this.dropLoadingEntries(),
    };
    this.emit();
  }

  /**
   * Selects an evidence ref and fetches GET /api/v1/evidence/{ref} unless already loaded
   * (or force === true). Aborts superseded in-flight lookups and discards any stale responses
   * whose contextEpoch or monotonic requestSeq no longer matches.
   */
  async inspectRef(
    ref: string,
    options: { force?: boolean } = {},
  ): Promise<EvidenceRef | null> {
    if (this.disposed) {
      return null;
    }
    const normalizedRef = ref.trim();
    if (normalizedRef.length === 0) {
      return null;
    }

    const existing = this.state.entries[normalizedRef];
    if (!options.force && existing && !existing.loading && existing.data !== null) {
      this.abortAllInFlight();
      this.requestSeq += 1;
      this.state = {
        ...this.state,
        selectedRef: normalizedRef,
        entries: this.dropLoadingEntries(),
      };
      this.emit();
      return existing.data;
    }

    // Abort any superseded in-flight ref fetches and register a fresh per-ref AbortController.
    this.abortAllInFlight();
    const ac = new AbortController();
    this.inFlightAborts.set(normalizedRef, ac);

    const epoch = this.contextEpoch;
    const seq = ++this.requestSeq;
    const client = this.client;

    const cleanedEntries = this.dropLoadingEntries();
    cleanedEntries[normalizedRef] = {
      ref: normalizedRef,
      loading: true,
      data: options.force ? (existing?.data ?? null) : null,
      error: null,
    };

    this.state = {
      ...this.state,
      selectedRef: normalizedRef,
      entries: cleanedEntries,
    };
    this.emit();

    try {
      const evidence = await client.getEvidence(normalizedRef, { signal: ac.signal });
      if (
        this.disposed ||
        epoch !== this.contextEpoch ||
        seq !== this.requestSeq ||
        ac.signal.aborted
      ) {
        return null;
      }

      if (this.inFlightAborts.get(normalizedRef) === ac) {
        this.inFlightAborts.delete(normalizedRef);
      }

      this.state = {
        ...this.state,
        selectedRef: normalizedRef,
        entries: {
          ...this.state.entries,
          [normalizedRef]: {
            ref: normalizedRef,
            loading: false,
            data: evidence,
            error: null,
          },
        },
      };
      this.emit();
      return evidence;
    } catch (err: unknown) {
      if (this.inFlightAborts.get(normalizedRef) === ac) {
        this.inFlightAborts.delete(normalizedRef);
      }
      if (this.disposed || epoch !== this.contextEpoch || seq !== this.requestSeq) {
        return null;
      }

      const normalizedError = normalizeApiError(err);
      if (normalizedError === null) {
        // Request was intentionally aborted.
        return null;
      }

      // Strictly preserve live/mock error verbatim; NEVER fall back from live to mock.
      this.state = {
        ...this.state,
        selectedRef: normalizedRef,
        entries: {
          ...this.state.entries,
          [normalizedRef]: {
            ref: normalizedRef,
            loading: false,
            data: null,
            error: normalizedError,
          },
        },
      };
      this.emit();
      return null;
    }
  }

  async retryActive(): Promise<EvidenceRef | null> {
    if (this.disposed || this.state.selectedRef === null) {
      return null;
    }
    return this.inspectRef(this.state.selectedRef, { force: true });
  }

  dispose(): void {
    this.disposed = true;
    this.abortAllInFlight();
    this.listeners.clear();
  }
}
