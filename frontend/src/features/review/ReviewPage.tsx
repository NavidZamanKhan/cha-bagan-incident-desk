import { useMemo, useState } from "react";
import { Copy } from "lucide-react";
import type { ReviewLearningPageProps } from "@/state/f78Contracts.ts";
import { formatPirAsMarkdown } from "@/state/reviewHealthStore.ts";
import { Button } from "@/components/shadcn/button";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { SeverityBadge } from "@/features/command-desk/components/shared/SeverityBadge.tsx";
import { useAuditEvents, useReviewLearning } from "./hooks/useReview.ts";
import { ReportSummary } from "./components/ReportSummary.tsx";
import { CauseAndActions } from "./components/CauseAndActions.tsx";
import { HistoryTimeline } from "./components/HistoryTimeline.tsx";
import { CalibrationCard } from "./components/CalibrationCard.tsx";
import { LearningCorrectionsCard } from "./components/LearningCorrectionsCard.tsx";

/** After an incident: the report, the full history, and how trustworthy the AI has been. */
export function ReviewPage({ client, mode, incidents, selectedIncidentId, onSelectIncident }: ReviewLearningPageProps) {
  const incidentId = useMemo(
    () => (incidents.some((i) => i.incident_id === selectedIncidentId) ? selectedIncidentId : incidents[0]?.incident_id ?? null),
    [incidents, selectedIncidentId],
  );
  const incident = incidents.find((i) => i.incident_id === incidentId) ?? null;

  const review = useReviewLearning(client, mode, incidentId);
  const history = useAuditEvents(client, incidentId);
  const [copied, setCopied] = useState<string | null>(null);

  const copyReport = async () => {
    if (!review.review) return;
    try {
      await navigator.clipboard.writeText(formatPirAsMarkdown(review.review, { incident, events: history.events }));
      setCopied("Report copied as Markdown.");
    } catch {
      setCopied("Could not copy. Your browser blocked the clipboard.");
    }
  };

  return (
    <div className="mx-auto flex w-full max-w-[1220px] flex-col gap-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="max-w-[64ch]">
          <h1 className="text-3xl font-extrabold tracking-tight">Review and learning</h1>
          <p className="mt-2 text-base leading-relaxed text-muted-foreground">
            After an incident: what it cost, what was done, the full history, and how often the AI has been right.
          </p>
        </div>
        {incidents.length > 0 ? (
          <div className="flex flex-wrap items-center gap-2.5">
            <label htmlFor="review-incident" className="text-sm text-muted-foreground">Incident</label>
            <select
              id="review-incident"
              value={incidentId ?? ""}
              onChange={(e) => { setCopied(null); onSelectIncident(e.target.value); }}
              className="h-11 rounded-lg border border-input bg-card px-3 text-[15px] focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
            >
              {incidents.map((i) => (
                <option key={i.incident_id} value={i.incident_id}>{i.incident_id}, {i.severity}, {i.scope.service ?? i.scope.environment}</option>
              ))}
            </select>
            {incident ? <SeverityBadge severity={incident.severity} /> : null}
          </div>
        ) : null}
      </header>

      {incidents.length === 0 ? (
        <StateMessage kind="empty" title="No incidents to review yet" description="Run a scenario first. Its report appears here." />
      ) : (
        <div className="flex flex-wrap items-start gap-6">
          <div className="flex min-w-0 flex-[999_1_560px] flex-col gap-6">
            {review.loadingReview ? <StateMessage kind="loading" title="Loading the report…" /> : null}
            {review.reviewUnavailableReason ? (
              <StateMessage kind="empty" title="Report not available yet" description={review.reviewUnavailableReason} />
            ) : null}
            {review.reviewError && !review.reviewUnavailableReason ? (
              <StateMessage kind="error" title={review.reviewError.message} description={review.reviewError.detail} />
            ) : null}
            {review.review ? (
              <>
                <div className="flex flex-wrap items-center gap-3">
                  <Button variant="outline" className="h-11 px-4 font-semibold" onClick={() => void copyReport()}>
                    <Copy aria-hidden /> Copy report as Markdown
                  </Button>
                  {copied ? <span role="status" className="text-sm text-muted-foreground">{copied}</span> : null}
                </div>
                <ReportSummary review={review.review} />
                <CauseAndActions review={review.review} />
              </>
            ) : null}
            <HistoryTimeline events={history.events} loading={history.loading} error={history.error} />
          </div>

          <div className="flex min-w-0 flex-[1_1_320px] flex-col gap-6 lg:max-w-[400px]">
            <CalibrationCard
              evaluation={review.evaluation}
              loading={review.loadingEvaluation}
              error={review.evaluationError}
              unavailableReason={review.evaluationUnavailableReason}
            />
            {incident ? (
              <LearningCorrectionsCard
                client={client}
                incidentId={incident.incident_id}
                incidentVersion={incident.version}
              />
            ) : null}
          </div>
        </div>
      )}
    </div>
  );
}
