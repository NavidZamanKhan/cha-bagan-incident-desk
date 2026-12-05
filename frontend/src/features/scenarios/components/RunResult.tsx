import { RefreshCw } from "lucide-react";
import type { RunResponse, SuppressedObservation } from "@/api/index.ts";
import type { ScenarioLauncherState } from "@/state/f3Contracts.ts";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { formatCount, formatPercent, humanize } from "@/features/command-desk/lib/format.ts";
import { runStages, type StageTone } from "../lib/runStages.ts";

const TONE: Record<StageTone, string> = {
  done: "bg-primary text-primary-foreground",
  stopped: "bg-danger-soft text-danger ring-1 ring-danger/40",
  blocked: "bg-hold text-hold-foreground ring-1 ring-hold-border",
  waiting: "bg-muted text-muted-foreground",
};

function Stages({ run }: { run: RunResponse }) {
  const parsed = runStages(run.pipeline);
  if (!parsed) {
    return <p className="text-muted-foreground">The backend did not record stage details for this run (mock runs have none).</p>;
  }
  return (
    <>
      <ol aria-label="Run stages" className="grid grid-cols-2 gap-1.5 sm:grid-cols-4">
        {parsed.stages.map((s) => (
          <li key={s.key} className={cn("rounded-lg px-2.5 py-2 text-[13px]", TONE[s.tone])} title={s.reason ?? undefined}>
            <span className="block font-semibold">{s.label}</span>
            <span className="block opacity-90">{humanize(s.statusText)}</span>
          </li>
        ))}
      </ol>
      {parsed.termination ? (
        <p className="mt-2 text-[13px] text-muted-foreground">
          Stopped at: <code className="font-mono">{parsed.termination}</code>
          {parsed.remediationEnabled === false ? ". Real remediation is turned off." : "."}
        </p>
      ) : null}
    </>
  );
}

function Suppressed({ obs }: { obs: SuppressedObservation }) {
  const rate = obs.sli.total ? (obs.sli.bad ?? 0) / obs.sli.total : null;
  return (
    <div className="rounded-xl bg-secondary p-4">
      <p className="font-semibold">No incident: the desk decided not to page ({obs.decision}).</p>
      <p className="mt-1 text-muted-foreground">
        Real customer failures: {formatCount(obs.sli.bad)} of {formatCount(obs.sli.total)} ({formatPercent(rate, 2)}).
      </p>
      {obs.sli.exclusions.length > 0 ? (
        <ul className="mt-2 flex flex-wrap gap-2 text-[13px]">
          {obs.sli.exclusions.map((e) => (
            <li key={e.rule} className="rounded-md bg-card px-2 py-1 ring-1 ring-border">
              Left out: {humanize(e.rule)} ({formatCount(e.removed_total)})
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

interface RunResultProps {
  state: ScenarioLauncherState;
  onOpenIncident: (incidentId: string) => void;
  onRefresh: () => void;
  onRetryLaunch: () => void;
}

/** The latest run: its stages, then one clear outcome with the next step. */
export function RunResult({ state, onOpenIncident, onRefresh, onRetryLaunch }: RunResultProps) {
  const run = state.activeRun;

  return (
    <SectionCard title="Last run" description={run ? `Run ${run.id}, status: ${humanize(run.status)}` : "Nothing has run yet in this session."}>
      {state.launchError ? (
        <StateMessage kind="error" title={state.launchError.message} description={state.launchError.detail} onRetry={onRetryLaunch} className="mb-3" />
      ) : null}
      {state.runError ? (
        <StateMessage kind="error" title={state.runError.message} description={state.runError.detail} onRetry={onRefresh} className="mb-3" />
      ) : null}

      {!run ? (
        <p className="text-muted-foreground">Pick a scenario and press Run. Its progress shows here.</p>
      ) : (
        <div className="flex flex-col gap-4">
          <Stages run={run} />

          {state.activeRunOutcome === "processing" ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-muted p-4">
              <span>Still running{state.pollingRun ? ", checking every few seconds" : ""}.</span>
              <Button variant="outline" className="h-10" onClick={onRefresh}><RefreshCw aria-hidden /> Check now</Button>
            </div>
          ) : null}

          {state.activeRunOutcome === "incident_created" && run.incident_id ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl bg-secondary p-4">
              <span><b>Incident created.</b> {run.provisional ? "It is still provisional." : ""}</span>
              <Button className="h-11 px-5 font-semibold" onClick={() => onOpenIncident(run.incident_id as string)}>
                Open in command desk
              </Button>
            </div>
          ) : null}

          {state.activeRunOutcome === "suppressed" ? (
            state.suppressedObservation ? <Suppressed obs={state.suppressedObservation} /> : <p>No incident was opened for this run.</p>
          ) : null}

          {state.activeRunOutcome === "failed" ? (
            <StateMessage kind="error" title="The run failed" description={run.detail ?? "The backend did not say why."} onRetry={onRetryLaunch} />
          ) : null}

          {run.replayed ? <p className="text-[13px] text-muted-foreground">This was a repeat of an earlier identical request, so the same run was returned.</p> : null}
        </div>
      )}
    </SectionCard>
  );
}
