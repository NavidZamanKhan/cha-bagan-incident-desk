import type { IncidentView } from "@/api/index.ts";
import { exclusionLabel, formatBurn, formatCount, formatPercent } from "../../lib/format.ts";
import { SectionCard } from "../shared/SectionCard.tsx";
import { Stat } from "../shared/Stat.tsx";

/** Step 1: real customer failures vs the promise. Every number comes from sli_summary / budget. */
export function BrokenSection({ incident }: { incident: IncidentView }) {
  const sli = incident.sli_summary ?? null;
  const budget = incident.budget ?? sli?.budget ?? null;
  const allowed = sli?.total != null ? sli.total * (1 - sli.objective) : null;
  const budgetUsed = budget?.spent != null && budget.allowance ? budget.spent / budget.allowance : null;
  const promise = sli ? formatPercent(sli.objective, sli.objective >= 0.999 ? 1 : 0) : null;

  return (
    <SectionCard
      id="step-broken"
      title="1. Is it really broken?"
      description={`We count only failures real customers saw, then compare with our ${promise ?? "SLO"} promise.`}
    >
      {!sli ? (
        <p className="rounded-lg bg-muted p-3 text-muted-foreground">The backend has not sent an SLI for this incident yet.</p>
      ) : (
        <div className="flex flex-col gap-5">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Stat label="Customer requests" value={formatCount(sli.total)} hint="in this window" />
            <Stat label="Failed" value={formatCount(sli.bad)} hint={`allowed: ${formatCount(allowed)}`} danger />
            <Stat label="Error budget used" value={formatPercent(budgetUsed, 2)} hint={budget ? `basis: ${budget.basis}` : "not reported"} />
          </div>

          <div>
            <h3 className="mb-2 text-sm font-semibold">Requests we did not count, and why</h3>
            {sli.exclusions.length === 0 ? (
              <p className="text-muted-foreground">No exclusion rules were reported for this incident.</p>
            ) : (
              <ul className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                {sli.exclusions.map((ex) => (
                  <li key={ex.rule} className="flex justify-between gap-3 rounded-lg border border-dashed border-input px-3 py-2.5">
                    <span>{exclusionLabel(ex.rule)}</span>
                    <b className="tabular-nums">{formatCount(ex.removed_total)}</b>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div>
            <h3 className="mb-2 text-sm font-semibold">Should we wake someone up?</h3>
            <div className="overflow-x-auto rounded-lg border border-border">
              <table className="w-full text-left text-sm">
                <thead className="bg-muted text-muted-foreground">
                  <tr>
                    <th className="px-3 py-2 font-medium">Rule</th>
                    <th className="px-3 py-2 font-medium">Short window</th>
                    <th className="px-3 py-2 font-medium">Long window</th>
                    <th className="px-3 py-2 font-medium">Page at</th>
                    <th className="px-3 py-2 font-medium">Result</th>
                  </tr>
                </thead>
                <tbody>
                  {sli.tiers.map((t) => (
                    <tr key={t.tier_name} className="border-t border-border">
                      <td className="px-3 py-2">{t.tier_name}</td>
                      <td className="px-3 py-2 tabular-nums">{formatBurn(t.burn_short)}</td>
                      <td className="px-3 py-2 tabular-nums">{t.burn_long == null ? "not enough data" : formatBurn(t.burn_long)}</td>
                      <td className="px-3 py-2 tabular-nums">{formatBurn(t.threshold)}</td>
                      <td className="px-3 py-2 font-semibold">
                        {t.page_decision == null ? "Unknown" : t.page_decision ? "Page" : "No page"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="mt-2 text-[13px] text-muted-foreground">
              We page only when a long and a short window both burn too fast. "Unknown" means the replay is too short to judge the long window.
            </p>
          </div>
        </div>
      )}
    </SectionCard>
  );
}
