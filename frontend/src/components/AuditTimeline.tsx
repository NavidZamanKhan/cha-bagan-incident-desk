import { useEffect, useMemo, useRef, useState } from "react";
import type { EventEnvelope } from "../api/index.ts";
import type { AuditTimelineProps, AuditTimelineState } from "../state/f78Contracts.ts";
import {
  AuditTimelineController,
  DEFAULT_AUDIT_FILTERS,
  createInitialAuditTimelineState,
  describeAuditEvent,
  filterAuditEvents,
  getAuditFilterOptions,
  redactAuditPayload,
  type AuditEventTone,
  type AuditTimelineFilters,
} from "../state/reviewHealthStore.ts";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  StatusBadge,
  type BadgeTone,
} from "./StatusStates.tsx";
import "../styles/f8_review_health.css";

export type { AuditTimelineProps };

export interface AuditTimelineComponentProps extends AuditTimelineProps {
  onEventsLoaded?: (events: EventEnvelope[]) => void;
}

function mapAuditToneToBadgeTone(tone: AuditEventTone): BadgeTone {
  switch (tone) {
    case "success":
      return "success";
    case "failure":
    case "blocked":
      return "critical";
    case "waiting":
      return "warning";
    case "unknown":
    default:
      return "neutral";
  }
}

function formatPayloadJson(payload: Record<string, unknown>): string {
  try {
    return JSON.stringify(redactAuditPayload(payload), null, 2);
  } catch {
    return "{}";
  }
}

export function AuditTimeline({
  client,
  mode,
  entityId,
  onEventsLoaded,
}: AuditTimelineComponentProps) {
  const controllerRef = useRef<AuditTimelineController | null>(null);
  const onEventsLoadedRef = useRef(onEventsLoaded);
  onEventsLoadedRef.current = onEventsLoaded;

  const [state, setState] = useState<AuditTimelineState>(() =>
    createInitialAuditTimelineState(),
  );
  const [filters, setFilters] = useState<AuditTimelineFilters>(() => ({
    ...DEFAULT_AUDIT_FILTERS,
  }));

  useEffect(() => {
    const controller = new AuditTimelineController(client, mode, entityId);
    controllerRef.current = controller;

    const unsubscribe = controller.subscribe((next) => {
      setState(next);
    });
    setState(controller.getState());
    setFilters({ ...DEFAULT_AUDIT_FILTERS });

    if (entityId) {
      void controller.loadHistory(entityId).then((loaded) => {
        if (loaded && !controller.isDisposed()) {
          onEventsLoadedRef.current?.(loaded);
        }
      });
    } else {
      onEventsLoadedRef.current?.([]);
    }

    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [client, mode, entityId]);

  const filterOptions = useMemo(() => getAuditFilterOptions(state.events), [state.events]);
  const filteredEvents = useMemo(
    () => filterAuditEvents(state.events, filters),
    [state.events, filters],
  );

  const hasActiveFilter = filters.eventType !== "ALL" || filters.actor !== "ALL";

  const handleReload = () => {
    const controller = controllerRef.current;
    if (!controller || !entityId) {
      return;
    }
    void controller.loadHistory(entityId).then((loaded) => {
      if (loaded && !controller.isDisposed()) {
        onEventsLoadedRef.current?.(loaded);
      }
    });
  };

  return (
    <section className="panel f8-panel" aria-labelledby="f8-audit-timeline-heading">
      <div className="section-header-row">
        <div>
          <h2 id="f8-audit-timeline-heading" className="section-title">
            Audit Timeline
          </h2>
          <p className="section-subtitle">
            Ordered append-only history from{" "}
            <code className="mono">GET /api/v1/history/&#123;entity_id&#125;</code>
            {entityId ? (
              <>
                {" "}
                &middot; Entity: <code className="mono">{entityId}</code>
              </>
            ) : null}
          </p>
        </div>

        <div className="f8-header-actions">
          <StatusBadge
            label={mode === "mock" ? "MOCK MODE" : "LIVE API"}
            tone={mode === "mock" ? "warning" : "info"}
          />
          {entityId ? (
            <button
              type="button"
              className="btn-secondary"
              disabled={state.loading}
              onClick={handleReload}
            >
              {state.loading ? "Refreshing..." : "Refresh Timeline"}
            </button>
          ) : null}
        </div>
      </div>

      {!entityId ? (
        <EmptyState
          title="No incident selected"
          description="Select an incident to inspect its immutable backend audit trail."
        />
      ) : null}

      {entityId && state.loading && state.events.length === 0 ? (
        <LoadingState label={`Loading audit timeline for ${entityId}...`} />
      ) : null}

      {entityId && state.error ? (
        <ErrorBanner
          error={state.error.error}
          message={state.error.message}
          detail={state.error.detail}
          onRetry={handleReload}
        />
      ) : null}

      {entityId && !state.loading && !state.error && state.events.length === 0 ? (
        <EmptyState
          title="No audit events recorded"
          description={`The backend returned an empty event stream for ${entityId}.`}
        />
      ) : null}

      {entityId && state.events.length > 0 ? (
        <>
          <div className="f8-filter-bar" role="region" aria-label="Filter audit events">
            <div className="form-field f8-filter-field">
              <label htmlFor="f8-filter-event-type" className="form-label">
                Event Type
              </label>
              <select
                id="f8-filter-event-type"
                className="form-select"
                value={filters.eventType}
                onChange={(e) =>
                  setFilters((prev) => ({ ...prev, eventType: e.target.value }))
                }
              >
                <option value="ALL">All event types ({state.events.length})</option>
                {filterOptions.eventTypes.map((type) => (
                  <option key={type} value={type}>
                    {type}
                  </option>
                ))}
              </select>
            </div>

            <div className="form-field f8-filter-field">
              <label htmlFor="f8-filter-actor" className="form-label">
                Actor
              </label>
              <select
                id="f8-filter-actor"
                className="form-select"
                value={filters.actor}
                onChange={(e) => setFilters((prev) => ({ ...prev, actor: e.target.value }))}
              >
                <option value="ALL">All actors</option>
                {filterOptions.actors.map((actor) => (
                  <option key={actor} value={actor}>
                    {actor}
                  </option>
                ))}
              </select>
            </div>

            <div className="f8-filter-meta">
              <span className="f8-muted-inline tabular-nums">
                Showing {filteredEvents.length} of {state.events.length} event
                {state.events.length === 1 ? "" : "s"}
              </span>
              {hasActiveFilter ? (
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => setFilters({ ...DEFAULT_AUDIT_FILTERS })}
                >
                  Clear Filters
                </button>
              ) : null}
            </div>
          </div>

          {filteredEvents.length === 0 ? (
            <EmptyState
              title="No events match the active filters"
              description="Clear or widen the event type and actor filters to view all recorded events."
              action={
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => setFilters({ ...DEFAULT_AUDIT_FILTERS })}
                >
                  Clear Filters
                </button>
              }
            />
          ) : (
            <ol className="f8-timeline" aria-label="Incident audit events">
              {filteredEvents.map((event) => {
                const desc = describeAuditEvent(event);
                const badgeTone = mapAuditToneToBadgeTone(desc.tone);

                return (
                  <li
                    key={`${event.event_id}-${event.stream_version}`}
                    className={`f8-timeline-item f8-timeline-item--${desc.tone}`}
                  >
                    <div className="f8-timeline-rail" aria-hidden="true">
                      <span className={`f8-timeline-dot f8-timeline-dot--${desc.tone}`} />
                    </div>

                    <article className="f8-timeline-card">
                      <header className="f8-timeline-head">
                        <div className="f8-timeline-title-group">
                          <h3 className="f8-timeline-title">{desc.title}</h3>
                          <StatusBadge label={desc.toneLabel} tone={badgeTone} />
                          <span className="f8-version-chip mono tabular-nums">
                            v{event.stream_version}
                          </span>
                        </div>
                        <time
                          className="f8-timeline-time mono tabular-nums"
                          dateTime={event.occurred_at}
                        >
                          {event.occurred_at}
                        </time>
                      </header>

                      <p className="f8-timeline-summary">{desc.summary}</p>

                      <div className="f8-timeline-meta">
                        <span>
                          <strong>Actor:</strong> {desc.actorLabel}
                        </span>
                        <span>
                          <strong>Event Type:</strong>{" "}
                          <code className="mono">{event.event_type}</code>
                        </span>
                        {event.evidence_refs.length > 0 ? (
                          <span className="f8-ref-list">
                            <strong>Evidence:</strong>
                            {event.evidence_refs.map((ref, idx) => (
                              <code key={`${ref}-${idx}`} className="f8-ref-chip mono">
                                {ref}
                              </code>
                            ))}
                          </span>
                        ) : null}
                      </div>

                      <details className="f8-details">
                        <summary className="f8-details-summary">
                          Technical envelope &amp; raw payload
                        </summary>
                        <div className="f8-details-body">
                          <dl className="f8-envelope-meta">
                            <div>
                              <dt>Event ID</dt>
                              <dd className="mono">{event.event_id}</dd>
                            </div>
                            <div>
                              <dt>Stream ID</dt>
                              <dd className="mono">{event.stream_id}</dd>
                            </div>
                            <div>
                              <dt>Entity ID</dt>
                              <dd className="mono">{event.entity_id}</dd>
                            </div>
                            <div>
                              <dt>Recorded At</dt>
                              <dd className="mono tabular-nums">{event.recorded_at}</dd>
                            </div>
                            <div>
                              <dt>Correlation ID</dt>
                              <dd className="mono">{event.correlation_id}</dd>
                            </div>
                            {event.causation_id ? (
                              <div>
                                <dt>Causation ID</dt>
                                <dd className="mono">{event.causation_id}</dd>
                              </div>
                            ) : null}
                          </dl>

                          <div className="f8-payload-wrap">
                            <span className="f8-sub-label">Payload (sensitive keys redacted)</span>
                            <pre className="f8-json-block mono">
                              {formatPayloadJson(event.payload)}
                            </pre>
                          </div>
                        </div>
                      </details>
                    </article>
                  </li>
                );
              })}
            </ol>
          )}
        </>
      ) : null}
    </section>
  );
}
