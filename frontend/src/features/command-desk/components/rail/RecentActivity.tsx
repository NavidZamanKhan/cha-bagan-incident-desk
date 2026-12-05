import type { DeskApiClient } from "@/api/index.ts";
import { formatBstTime, humanize } from "../../lib/format.ts";
import { useIncidentHistory } from "../../hooks/useIncidentExtras.ts";
import { SectionCard } from "../shared/SectionCard.tsx";
import { StateMessage } from "../shared/StateMessage.tsx";

interface RecentActivityProps {
  client: DeskApiClient;
  incidentId: string;
  version: number;
  onOpenHistory?: () => void;
}

/** Latest audit events: what happened, when (BST) and who did it. */
export function RecentActivity({ client, incidentId, version, onOpenHistory }: RecentActivityProps) {
  const { data: events, loading, error } = useIncidentHistory(client, incidentId, version);

  return (
    <SectionCard title="Recent activity">
      {loading && events.length === 0 ? <StateMessage kind="loading" title="Loading history…" /> : null}
      {error ? <StateMessage kind="error" title="History unavailable" description={error.message} /> : null}
      {!loading && !error && events.length === 0 ? <StateMessage kind="empty" title="No events yet" /> : null}
      <ol className="flex flex-col gap-2.5">
        {events.map((e) => (
          <li key={e.event_id}>
            <div>{humanize(e.event_type)}</div>
            <div className="text-[13px] text-muted-foreground">
              {formatBstTime(e.occurred_at)}, {humanize(e.actor.role)}
            </div>
          </li>
        ))}
      </ol>
      {onOpenHistory ? (
        <button type="button" onClick={onOpenHistory} className="mt-3 text-sm font-semibold text-primary underline-offset-4 hover:underline">
          Open full history
        </button>
      ) : null}
    </SectionCard>
  );
}
