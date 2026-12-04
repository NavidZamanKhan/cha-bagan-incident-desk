import type { PostIncidentReview } from "@/api/index.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { Stat } from "@/features/command-desk/components/shared/Stat.tsx";
import { formatCount, formatPercent, humanize } from "@/features/command-desk/lib/format.ts";

const yesNo = (v: boolean | null | undefined) => (v === true ? "Yes" : v === false ? "No" : "Unknown");

/** How bad it was, and whether the fix really worked. */
export function ReportSummary({ review }: { review: PostIncidentReview }) {
  const impact = review.impact;
  const budget = review.budget;
  const used = budget?.spent != null && budget.allowance ? budget.spent / budget.allowance : null;
  const v = review.verification;

  return (
    <SectionCard title="How bad was it?" description={impact?.observed ?? "The backend did not describe the impact."}>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label="Customer requests failed" value={formatCount(impact?.users_failed_requests)} danger />
        <Stat label="Attempts, with retries" value={formatCount(impact?.attempts)} hint={impact?.amplification != null ? `${impact.amplification.toFixed(1)}× amplification` : undefined} />
        <Stat label="Error budget used" value={formatPercent(used, 2)} hint={budget ? `basis: ${budget.basis}` : "not reported"} />
        <Stat label="Merchants affected" value={formatCount(impact?.merchant_count)} />
      </div>

      <h3 className="mt-5 mb-2 text-sm font-semibold">Did the fix work?</h3>
      {!v ? (
        <p className="text-muted-foreground">No verification was recorded, so recovery is not proven.</p>
      ) : (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <div className="rounded-lg bg-muted px-3 py-2.5">Cause removed: <b>{yesNo(v.cause_removed)}</b></div>
          <div className="rounded-lg bg-muted px-3 py-2.5">Customers recovered: <b>{yesNo(v.symptom_resolved)}</b></div>
          <div className="rounded-lg bg-muted px-3 py-2.5">Verdict: <b>{humanize(v.disposition)}</b></div>
        </div>
      )}
    </SectionCard>
  );
}
