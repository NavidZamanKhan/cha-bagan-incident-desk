import type { CalibrationSummary, ErrorBody } from "@/api/index.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { formatCount, humanize } from "@/features/command-desk/lib/format.ts";

/** Plain meaning of the metrics the backend may send. Unknown keys are shown by name. */
const MEANING: Record<string, string> = {
  brier_score: "How well confidence matched reality. 0 is perfect.",
  accuracy: "How often the top cause was the right one.",
  attribution_precision: "How often a named cause was correct.",
  correct_abstention_rate: "How often the AI rightly said “not enough evidence”.",
  evidence_path_validity: "How often cited evidence really existed and fit.",
  calibration_error: "Gap between stated confidence and real correctness. Lower is better.",
  ece: "Gap between stated confidence and real correctness. Lower is better.",
  precision: "How many pages were real problems.",
  recall: "How many real problems were caught.",
  false_page_rate: "How many pages were false alarms. Lower is better.",
};

function show(value: unknown): string {
  if (typeof value === "number" && Number.isFinite(value)) return value <= 1 && value >= 0 ? value.toFixed(2) : String(value);
  if (value == null) return "Unknown";
  return typeof value === "string" ? value : JSON.stringify(value);
}

interface CalibrationCardProps {
  evaluation: CalibrationSummary | null;
  loading: boolean;
  error: ErrorBody | null;
  unavailableReason: string | null;
}

/** How trustworthy the AI has been across labelled runs. */
export function CalibrationCard({ evaluation, loading, error, unavailableReason }: CalibrationCardProps) {
  const entries = evaluation ? Object.entries(evaluation.metrics) : [];
  return (
    <SectionCard title="Can we trust the AI?" description="Measured on runs where the right answer is known.">
      {loading ? <StateMessage kind="loading" title="Loading scores…" /> : null}
      {unavailableReason ? <StateMessage kind="empty" title="Scores not available yet" description={unavailableReason} /> : null}
      {error && !unavailableReason ? <StateMessage kind="error" title={error.message} description={error.detail} /> : null}
      {evaluation ? (
        <>
          <p className="mb-3 text-muted-foreground">Based on {formatCount(evaluation.labelled_runs)} labelled run(s).</p>
          {entries.length === 0 ? (
            <p className="text-muted-foreground">No scores were reported.</p>
          ) : (
            <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {entries.map(([key, value]) => (
                <li key={key} className="rounded-xl bg-muted p-4">
                  <div className="text-[13px] text-muted-foreground">{humanize(key)}</div>
                  <div className="mt-1 text-2xl font-bold tabular-nums">{show(value)}</div>
                  {MEANING[key.toLowerCase()] ? <div className="text-[13px] text-muted-foreground">{MEANING[key.toLowerCase()]}</div> : null}
                </li>
              ))}
            </ul>
          )}
        </>
      ) : null}
    </SectionCard>
  );
}
