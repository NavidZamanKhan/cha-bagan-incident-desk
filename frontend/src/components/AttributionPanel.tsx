import { useMemo } from "react";
import type { AttributionDecision, CauseCandidate } from "../api/index.ts";
import {
  RELATIVE_RANKING_SCORE_LABEL,
  collectConfigDiffs,
  formatRelativeRankingScore,
  getAttributionActionAvailability,
} from "../state/evidenceViewModel.ts";
import type { AttributionPanelProps } from "../state/f456Contracts.ts";
import { formatNullableText } from "./IncidentBadges.tsx";
import { EmptyState, StatusBadge, type BadgeTone } from "./StatusStates.tsx";
import "../styles/f5_evidence.css";

function resolveAttributionDecisionTone(decision: AttributionDecision): BadgeTone {
  switch (decision) {
    case "confirmed":
      return "success";
    case "proposed":
      return "info";
    case "abstained":
      return "warning";
    default:
      return "neutral";
  }
}

function formatMissingEvidenceItem(item: Record<string, unknown>): string {
  const entries = Object.entries(item);
  if (entries.length === 0) {
    return "Unspecified missing evidence";
  }
  return entries
    .map(([key, value]) => {
      if (value === null || value === undefined) {
        return `${key}: Unknown`;
      }
      if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
        return `${key}: ${String(value)}`;
      }
      try {
        return `${key}: ${JSON.stringify(value)}`;
      } catch {
        return `${key}: ${String(value)}`;
      }
    })
    .join(" | ");
}

function CandidateCard({
  candidate,
  rank,
  rankingBasis,
  rankingVersion,
  onInspectEvidenceRef,
}: {
  candidate: CauseCandidate;
  rank: number;
  rankingBasis: string;
  rankingVersion: string;
  onInspectEvidenceRef?: (ref: string) => void;
}) {
  const formattedScore = formatRelativeRankingScore(candidate.score);
  const hasAgainst = candidate.against.length > 0;
  const hasMissing = candidate.missing.length > 0;

  return (
    <article className="f5-candidate-card" aria-label={`Cause candidate #${rank}`}>
      <div className="f5-candidate-header">
        <div className="f5-candidate-identity">
          <div className="f5-header-badges">
            <StatusBadge label={`#${rank}`} tone="info" />
            <span className="f5-candidate-entity mono">{candidate.entity}</span>
          </div>
          <div className="f5-candidate-submeta">
            <span className="f5-mechanism-chip mono">{candidate.mechanism}</span>
            <span className="f5-candidate-id mono">{candidate.id}</span>
          </div>
        </div>

        <div className="f5-score-box" aria-label={RELATIVE_RANKING_SCORE_LABEL}>
          <div className="f5-score-value mono tabular-nums">{formattedScore}</div>
          <div className="f5-score-caption">{RELATIVE_RANKING_SCORE_LABEL}</div>
          <div className="f5-score-basis mono">
            {formatNullableText(rankingBasis)} ({formatNullableText(rankingVersion)})
          </div>
        </div>
      </div>

      {candidate.field ? (
        <div className="f5-candidate-field-line">
          <span className="f5-candidate-field-label">Primary field:</span>
          <span className="mono">{candidate.field}</span>
          <span className="f5-diff-chip f5-diff-chip--previous mono">
            Was: {formatNullableText(candidate.previous)}
          </span>
          <span className="f5-diff-arrow" aria-hidden="true">
            -&gt;
          </span>
          <span className="f5-diff-chip f5-diff-chip--current mono">
            Now: {formatNullableText(candidate.current)}
          </span>
          {candidate.change_ref ? (
            <span className="f5-change-ref mono">ref {candidate.change_ref}</span>
          ) : null}
        </div>
      ) : null}

      <div className="f5-candidate-evidence-grid">
        <div className="f5-evidence-bucket f5-evidence-bucket--support">
          <div className="f5-bucket-header">
            <span className="f5-bucket-title">Supporting Evidence</span>
            <span className="f5-bucket-count mono tabular-nums">{candidate.support.length}</span>
          </div>
          {candidate.support.length > 0 ? (
            <div className="f5-chip-row">
              {candidate.support.map((ref, idx) =>
                onInspectEvidenceRef ? (
                  <button
                    key={`${candidate.id}-sup-${idx}-${ref}`}
                    type="button"
                    className="f5-ref-chip f9-clickable-ref mono"
                    title={`Inspect evidence ${ref}`}
                    onClick={() => onInspectEvidenceRef(ref)}
                  >
                    {ref}
                  </button>
                ) : (
                  <span key={`${candidate.id}-sup-${idx}-${ref}`} className="f5-ref-chip mono">
                    {ref}
                  </span>
                ),
              )}
            </div>
          ) : (
            <p className="f5-bucket-empty">None recorded.</p>
          )}
        </div>

        <div
          className={`f5-evidence-bucket ${
            hasAgainst ? "f5-evidence-bucket--against-active" : "f5-evidence-bucket--neutral"
          }`}
        >
          <div className="f5-bucket-header">
            <span className="f5-bucket-title">Contradicting Evidence</span>
            <StatusBadge
              label={hasAgainst ? `${candidate.against.length} contradiction${candidate.against.length === 1 ? "" : "s"}` : "0"}
              tone={hasAgainst ? "critical" : "neutral"}
            />
          </div>
          {hasAgainst ? (
            <div className="f5-chip-row">
              {candidate.against.map((ref, idx) =>
                onInspectEvidenceRef ? (
                  <button
                    key={`${candidate.id}-ag-${idx}-${ref}`}
                    type="button"
                    className="f5-ref-chip f5-ref-chip--against f9-clickable-ref mono"
                    title={`Inspect contradicting evidence ${ref}`}
                    onClick={() => onInspectEvidenceRef(ref)}
                  >
                    {ref}
                  </button>
                ) : (
                  <span
                    key={`${candidate.id}-ag-${idx}-${ref}`}
                    className="f5-ref-chip f5-ref-chip--against mono"
                  >
                    {ref}
                  </span>
                ),
              )}
            </div>
          ) : (
            <p className="f5-bucket-empty">No contradicting evidence refs recorded.</p>
          )}
        </div>

        <div
          className={`f5-evidence-bucket ${
            hasMissing ? "f5-evidence-bucket--missing-active" : "f5-evidence-bucket--neutral"
          }`}
        >
          <div className="f5-bucket-header">
            <span className="f5-bucket-title">Missing Evidence</span>
            <StatusBadge
              label={hasMissing ? `${candidate.missing.length} gap${candidate.missing.length === 1 ? "" : "s"}` : "0"}
              tone={hasMissing ? "warning" : "neutral"}
            />
          </div>
          {hasMissing ? (
            <ul className="f5-missing-list">
              {candidate.missing.map((item, idx) => (
                <li key={`${candidate.id}-miss-${idx}`} className="mono">
                  {formatMissingEvidenceItem(item)}
                </li>
              ))}
            </ul>
          ) : (
            <p className="f5-bucket-empty">No missing evidence items reported.</p>
          )}
        </div>
      </div>
    </article>
  );
}

export function AttributionPanel({
  attribution,
  incidentId,
  version,
  mode,
  onInspectEvidenceRef,
}: AttributionPanelProps & { onInspectEvidenceRef?: (ref: string) => void }) {
  const configDiffs = useMemo(() => collectConfigDiffs(attribution), [attribution]);
  const actionAvailability = useMemo(() => getAttributionActionAvailability(mode), [mode]);

  return (
    <section className="panel f5-panel" aria-label="Root-Cause Attribution and Configuration Diff">
      <div className="section-header-row">
        <div>
          <h3 className="section-title">Root-Cause Attribution &amp; Configuration Diff</h3>
          <p className="section-subtitle">
            Incident <span className="mono">{incidentId}</span> (v{version})
            {attribution ? (
              <>
                {" "}
                — Attribution <span className="mono">{attribution.id}</span>
              </>
            ) : null}
          </p>
        </div>

        {attribution ? (
          <div className="f5-header-badges">
            <StatusBadge
              label={attribution.decision}
              prefix="Decision"
              tone={resolveAttributionDecisionTone(attribution.decision)}
            />
          </div>
        ) : (
          <StatusBadge label="Unattributed" tone="neutral" />
        )}
      </div>

      {attribution === null ? (
        <EmptyState
          title="No root-cause attribution recorded yet"
          description={`Backend has not published an attribution object for incident ${incidentId} (v${version}). Cause candidates and configuration diffs are never fabricated locally.`}
        />
      ) : (
        <div className="f5-attribution-body">
          <div className="f5-attribution-summary">
            <p className="f5-attribution-reason">{formatNullableText(attribution.reason)}</p>

            <dl className="detail-meta-grid f5-meta-grid">
              <div className="meta-item">
                <dt>Decision</dt>
                <dd className="mono">{attribution.decision}</dd>
              </div>
              <div className="meta-item">
                <dt>Reviewer</dt>
                <dd className="mono">{formatNullableText(attribution.reviewer)}</dd>
              </div>
              <div className="meta-item">
                <dt>Ranking Version</dt>
                <dd className="mono">
                  {formatNullableText(attribution.ranked_candidates.ranking_version)}
                </dd>
              </div>
              <div className="meta-item">
                <dt>Ranking Basis</dt>
                <dd className="mono">
                  {formatNullableText(attribution.ranked_candidates.ranking_basis)}
                </dd>
              </div>
              {attribution.alternative ? (
                <div className="meta-item f5-meta-item--wide">
                  <dt>Alternative Explanation</dt>
                  <dd>{attribution.alternative}</dd>
                </div>
              ) : null}
              {attribution.correction_ref ? (
                <div className="meta-item">
                  <dt>Correction Ref</dt>
                  <dd className="mono">{attribution.correction_ref}</dd>
                </div>
              ) : null}
            </dl>
          </div>

          <div className="f5-ranking-notice" role="note">
            <strong>{RELATIVE_RANKING_SCORE_LABEL}:</strong> Candidate scores order hypotheses
            deterministically under{" "}
            <span className="mono">
              {formatNullableText(attribution.ranked_candidates.ranking_basis)}
            </span>{" "}
            (<span className="mono">
              {formatNullableText(attribution.ranked_candidates.ranking_version)}
            </span>
            ). They are relative ranking scores, not calibrated probabilities.
          </div>

          <div className="f5-subsection">
            <div className="f5-subsection-header">
              <h4 className="detail-section-title">Four-Source Configuration Diff</h4>
              <span className="f5-subsection-count mono tabular-nums">
                {configDiffs.length} change{configDiffs.length === 1 ? "" : "s"}
              </span>
            </div>

            {configDiffs.length === 0 ? (
              <p className="state-description">
                No configuration field diffs recorded in backend attribution findings.
              </p>
            ) : (
              <div className="f5-table-scroll">
                <table className="f5-diff-table">
                  <thead>
                    <tr>
                      <th scope="col">Entity</th>
                      <th scope="col">Field</th>
                      <th scope="col">Previous</th>
                      <th scope="col">Current</th>
                      <th scope="col">Change Ref</th>
                      <th scope="col">Evidence Refs</th>
                    </tr>
                  </thead>
                  <tbody>
                    {configDiffs.map((diff, index) => (
                      <tr
                        key={`${diff.entity}-${diff.field}-${diff.change_ref}-${index}`}
                      >
                        <td className="mono">{diff.entity}</td>
                        <td className="mono">{diff.field}</td>
                        <td>
                          <span
                            className={`f5-diff-chip mono ${
                              diff.previous === null
                                ? "f5-diff-chip--unknown"
                                : "f5-diff-chip--previous"
                            }`}
                          >
                            {formatNullableText(diff.previous)}
                          </span>
                        </td>
                        <td>
                          <span
                            className={`f5-diff-chip mono ${
                              diff.current === null
                                ? "f5-diff-chip--unknown"
                                : "f5-diff-chip--current"
                            }`}
                          >
                            {formatNullableText(diff.current)}
                          </span>
                        </td>
                        <td className="mono">{formatNullableText(diff.change_ref)}</td>
                        <td>
                          {diff.evidence_refs.length > 0 ? (
                            <div className="f5-chip-row">
                              {diff.evidence_refs.map((ref, refIndex) =>
                                onInspectEvidenceRef ? (
                                  <button
                                    key={`${diff.change_ref}-ev-${refIndex}-${ref}`}
                                    type="button"
                                    className="f5-ref-chip f9-clickable-ref mono"
                                    title={`Inspect evidence ${ref}`}
                                    onClick={() => onInspectEvidenceRef(ref)}
                                  >
                                    {ref}
                                  </button>
                                ) : (
                                  <span
                                    key={`${diff.change_ref}-ev-${refIndex}-${ref}`}
                                    className="f5-ref-chip mono"
                                  >
                                    {ref}
                                  </span>
                                ),
                              )}
                            </div>
                          ) : (
                            <span className="f5-muted-text">None</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="f5-subsection">
            <div className="f5-subsection-header">
              <h4 className="detail-section-title">Ranked Cause Candidates</h4>
              <span className="f5-subsection-count mono tabular-nums">
                {attribution.ranked_candidates.candidates.length} candidate
                {attribution.ranked_candidates.candidates.length === 1 ? "" : "s"}
              </span>
            </div>

            {attribution.ranked_candidates.candidates.length === 0 ? (
              <p className="state-description">
                No ranked cause candidates reported by the backend.
              </p>
            ) : (
              <div className="f5-candidate-list">
                {attribution.ranked_candidates.candidates.map((candidate, index) => (
                  <CandidateCard
                    key={`${candidate.id}-${index}`}
                    candidate={candidate}
                    rank={index + 1}
                    rankingBasis={attribution.ranked_candidates.ranking_basis}
                    rankingVersion={attribution.ranked_candidates.ranking_version}
                    onInspectEvidenceRef={onInspectEvidenceRef}
                  />
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      <div className="f5-review-box" aria-label="Operator Attribution Review Controls">
        <div className="f5-review-header">
          <div>
            <h4 className="detail-section-title">Operator Attribution Review</h4>
            <p className="section-subtitle">
              Confirming, correcting, or declining attribution requires the live attribution command
              route.
            </p>
          </div>
          <StatusBadge
            label={actionAvailability.available ? "Available" : "Read-only"}
            tone={actionAvailability.available ? "success" : "warning"}
          />
        </div>

        {!actionAvailability.available ? (
          <div className="f5-unavailable-banner" role="status">
            Review the evidence and ranked causes above. The current backend cannot record attribution decisions.
          </div>
        ) : null}

        <div className="f5-review-actions">
          <button
            type="button"
            className="btn-primary"
            disabled={!actionAvailability.available}
            aria-disabled={!actionAvailability.available}
            title={actionAvailability.reason}
          >
            Confirm Attribution
          </button>
          <button
            type="button"
            className="btn-secondary"
            disabled={!actionAvailability.available}
            aria-disabled={!actionAvailability.available}
            title={actionAvailability.reason}
          >
            Correct Attribution
          </button>
          <button
            type="button"
            className="btn-secondary"
            disabled={!actionAvailability.available}
            aria-disabled={!actionAvailability.available}
            title={actionAvailability.reason}
          >
            Decline Attribution
          </button>
        </div>
      </div>
    </section>
  );
}
