import { Bot, Play, RefreshCw } from "lucide-react";
import type { IncidentView } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";

interface IncidentToolbarProps {
  incidents: IncidentView[];
  selectedId: string | null;
  refreshing: boolean;
  onSelect: (incidentId: string) => void;
  onRefresh: () => void;
  onRunScenario: () => void;
  onInvestigate: () => void;
}

/** Pick an incident, refresh, go run a scenario, or ask the AI to investigate. */
export function IncidentToolbar(props: IncidentToolbarProps) {
  const { incidents, selectedId } = props;
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2.5">
        <label htmlFor="incident-picker" className="text-sm text-muted-foreground">Incident</label>
        <select
          id="incident-picker"
          value={selectedId ?? ""}
          onChange={(e) => props.onSelect(e.target.value)}
          className="h-11 min-w-0 max-w-full flex-1 rounded-lg border border-input bg-card px-3 text-[15px] focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none sm:max-w-md"
        >
          {selectedId == null ? <option value="" disabled>Choose an incident</option> : null}
          {incidents.map((inc) => (
            <option key={inc.incident_id} value={inc.incident_id}>
              {inc.incident_id}, {inc.severity}, {inc.scope.service ?? inc.scope.environment}
            </option>
          ))}
        </select>
        <Button variant="ghost" size="icon-lg" className="size-11" aria-label="Refresh incident" onClick={props.onRefresh} disabled={props.refreshing}>
          <RefreshCw className={props.refreshing ? "animate-spin motion-reduce:animate-none" : undefined} aria-hidden />
        </Button>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" className="h-11 px-4 text-sm font-semibold" onClick={props.onRunScenario}>
          <Play aria-hidden /> Run a scenario
        </Button>
        <Button className="h-11 px-4 text-sm font-semibold" onClick={props.onInvestigate} disabled={!selectedId}>
          <Bot aria-hidden /> Ask the AI to investigate
        </Button>
      </div>
    </div>
  );
}
