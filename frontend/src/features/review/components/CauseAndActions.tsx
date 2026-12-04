import type { PostIncidentReview } from "@/api/index.ts";
import { cn } from "@/lib/utils";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { formatBstTime, humanize } from "@/features/command-desk/lib/format.ts";

const RECEIPT_STYLE: Record<string, string> = {
  applied: "text-primary",
  compensated: "text-primary",
  refused: "text-danger",
  failed: "text-danger",
  pending: "text-hold-foreground",
};

/** What caused it (the AI's written story with proof count), what was done, and what is still open. */
export function CauseAndActions({ review }: { review: PostIncidentReview }) {
  return (
    <SectionCard title="What happened and what we did">
      <h3 className="mb-1.5 text-sm font-semibold">Root cause, in words</h3>
      <p className="max-w-[72ch] leading-relaxed whitespace-pre-line">{review.causal_narrative || "No narrative was written."}</p>
      <p className="mt-1 text-[13px] text-muted-foreground">Backed by {review.evidence_refs.length} piece(s) of evidence.</p>

      <h3 className="mt-5 mb-2 text-sm font-semibold">Actions taken</h3>
      {review.actions.length === 0 ? (
        <p className="text-muted-foreground">No action was applied.</p>
      ) : (
        <ul className="flex flex-col gap-2">
          {review.actions.map((a) => (
            <li key={a.command_id} className="flex flex-wrap justify-between gap-2 rounded-lg bg-muted px-3 py-2.5">
              <span className="font-mono text-[13px] break-all">{a.target}</span>
              <span>
                <b className={cn(RECEIPT_STYLE[a.status] ?? "text-muted-foreground")}>{humanize(a.status)}</b>
                <span className="text-muted-foreground"> {formatBstTime(a.applied_at)}</span>
              </span>
            </li>
          ))}
        </ul>
      )}

      <h3 className="mt-5 mb-2 text-sm font-semibold">Still open (follow-ups)</h3>
      {review.gaps.length === 0 ? (
        <p className="text-muted-foreground">Nothing left open.</p>
      ) : (
        <ul className="flex flex-col gap-1.5">
          {review.gaps.map((g) => (
            <li key={g} className="rounded-lg bg-hold px-3 py-2 text-hold-foreground">{g}</li>
          ))}
        </ul>
      )}
    </SectionCard>
  );
}
