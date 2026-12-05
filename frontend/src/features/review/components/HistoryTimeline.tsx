import type { EventEnvelope, ErrorBody } from "@/api/index.ts";
import { describeAuditEvent, type AuditEventTone } from "@/state/reviewHealthStore.ts";
import { cn } from "@/lib/utils";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { formatBstTime } from "@/features/command-desk/lib/format.ts";

const DOT: Record<AuditEventTone, string> = {
  success: "bg-primary",
  failure: "bg-danger",
  waiting: "bg-hold-border",
  blocked: "bg-hold-border",
  unknown: "border-2 border-muted-foreground bg-card",
};

interface HistoryTimelineProps {
  events: EventEnvelope[];
  loading: boolean;
  error: ErrorBody | null;
}

/** Every recorded decision, oldest first: what, who, when. Nothing is edited or hidden. */
export function HistoryTimeline({ events, loading, error }: HistoryTimelineProps) {
  return (
    <SectionCard title="Full history" description="Every decision is recorded with who made it and when. Records are never rewritten.">
      {loading ? <StateMessage kind="loading" title="Loading history…" /> : null}
      {error ? (
        <StateMessage kind="error" title="History unavailable" description={`${error.message} In live mode, history needs you to be signed in.`} />
      ) : null}
      {!loading && !error && events.length === 0 ? <StateMessage kind="empty" title="No events recorded" /> : null}

      <ol className="relative flex flex-col gap-4 border-l-2 border-border pl-5">
        {events.map((e) => {
          const d = describeAuditEvent(e);
          return (
            <li key={e.event_id} className="relative">
              <span aria-hidden className={cn("absolute top-1.5 -left-[27px] size-3 rounded-full", DOT[d.tone])} />
              <div className="font-semibold">{d.title}</div>
              {d.summary ? <div className="text-muted-foreground">{d.summary}</div> : null}
              <div className="text-[13px] text-muted-foreground">
                {formatBstTime(e.occurred_at)}, by {d.actorLabel} <span className="sr-only">({d.toneLabel})</span>
              </div>
            </li>
          );
        })}
      </ol>
    </SectionCard>
  );
}
