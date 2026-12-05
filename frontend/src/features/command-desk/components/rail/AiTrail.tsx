import type { DeskApiClient } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";
import { humanize } from "../../lib/format.ts";
import { useTrajectory } from "../../hooks/useIncidentExtras.ts";
import { SectionCard } from "../shared/SectionCard.tsx";
import { StateMessage } from "../shared/StateMessage.tsx";

interface AiTrailProps {
  client: DeskApiClient;
  incidentId: string;
  version: number;
  onOpenTrajectory: () => void;
}

/** What the AI did, step by step, from the recorded trajectory. */
export function AiTrail({ client, incidentId, version, onOpenTrajectory }: AiTrailProps) {
  const { data: steps, loading, error } = useTrajectory(client, incidentId, version);

  return (
    <SectionCard title="What the AI did" description="It can only use fixed tools. It never touches the cluster.">
      {loading && steps.length === 0 ? <StateMessage kind="loading" title="Loading AI steps…" /> : null}
      {error ? <StateMessage kind="error" title="AI steps unavailable" description={error.message} /> : null}
      {!loading && !error && steps.length === 0 ? (
        <StateMessage kind="empty" title="The AI has not investigated yet" description="Press “Ask the AI to investigate” at the top." />
      ) : null}

      <ol className="flex flex-col gap-3">
        {steps.map((s, i) => {
          const stopped = Boolean(s.error) || s.guard_trace?.effective_decision === "refuse" || s.guard_trace?.effective_decision === "hold";
          return (
            <li key={s.step_id} className="flex gap-2.5">
              <span
                aria-hidden
                className={cn(
                  "grid size-6 flex-none place-items-center rounded-full text-xs font-bold",
                  stopped ? "bg-hold text-hold-foreground" : "bg-secondary text-secondary-foreground",
                )}
              >
                {i + 1}
              </span>
              <div className="min-w-0">
                <div className="font-semibold">{s.tool_name ? humanize(s.tool_name) : "Reasoning step"}</div>
                <div className={cn("break-words", stopped ? "text-hold-foreground" : "text-muted-foreground")}>
                  {s.error ?? s.reasoning_summary}
                </div>
              </div>
            </li>
          );
        })}
      </ol>
      {steps.length > 0 ? (
        <p className="mt-3 text-[13px] text-muted-foreground">
          {steps.length} step(s) recorded. Last stop reason:{" "}
          {steps[steps.length - 1].stop_reason ? humanize(steps[steps.length - 1].stop_reason as string) : "none"}.
          {(() => {
            const ms = steps.reduce((acc, s) => (typeof s.duration_ms === "number" ? acc + s.duration_ms : acc), 0);
            const hasMs = steps.some((s) => typeof s.duration_ms === "number");
            return hasMs ? ` Total duration: ${Math.round(ms)} ms.` : "";
          })()}
        </p>
      ) : null}
      <Button variant="outline" className="mt-3 h-11 w-full font-semibold" onClick={onOpenTrajectory}>
        Open full AI trail
      </Button>
    </SectionCard>
  );
}
