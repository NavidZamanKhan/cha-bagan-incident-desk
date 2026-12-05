import { useEffect, useRef, useState } from "react";
import type { RunReading } from "@/api/index.ts";
import { useScenarioLauncher } from "@/hooks/useDeskData.ts";
import type { ScenariosPageProps } from "@/state/f3Contracts.ts";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { ScenarioList } from "./components/ScenarioList.tsx";
import { ScenarioDetail } from "./components/ScenarioDetail.tsx";
import { RunResult } from "./components/RunResult.tsx";
import { SyntheticGeneratorCard } from "./components/SyntheticGeneratorCard.tsx";

/** Pick a scenario, run it, watch the result. Launch and polling use the existing tested launcher. */
export function RunScenarioPage({ client, mode, onOpenIncident }: ScenariosPageProps) {
  const { state, reloadCatalog, launchScenario, retryLastLaunch, refreshActiveRun } = useScenarioLauncher(client, mode);
  const scenarios = state.catalog?.scenarios ?? [];
  const [selectedRef, setSelectedRef] = useState<string | null>(null);
  const resultRef = useRef<HTMLDivElement>(null);

  // Select the first scenario once the catalog arrives.
  useEffect(() => {
    if (!selectedRef && scenarios.length > 0) setSelectedRef(scenarios[0].dataset_ref);
  }, [scenarios, selectedRef]);

  const selected = scenarios.find((s) => s.dataset_ref === selectedRef) ?? null;

  const run = () => {
    if (!selected || state.launching) return;
    void launchScenario({
      dataset_ref: selected.dataset_ref,
      reading: (state.catalog?.reading ?? "corrected") as RunReading,
      seed: null,
    });
    resultRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  return (
    <div className="mx-auto flex w-full max-w-[1220px] flex-col gap-6">
      <header className="max-w-[64ch]">
        <h1 className="text-3xl font-extrabold tracking-tight">Run a scenario</h1>
        <p className="mt-2 text-base leading-relaxed text-muted-foreground">
          Each scenario replays 5 minutes of recorded payment traffic with one fault inside. Pick one, press Run, and watch the desk decide what is real, what broke and what is safe to do.
        </p>
      </header>

      {state.catalogError ? (
        <StateMessage kind="error" title="Could not load scenarios" description={state.catalogError.message} onRetry={() => void reloadCatalog()} />
      ) : null}
      {state.loadingCatalog && scenarios.length === 0 ? <StateMessage kind="loading" title="Loading scenarios…" /> : null}

      {scenarios.length > 0 ? (
        <div className="flex flex-wrap items-start gap-6">
          <div className="min-w-0 flex-[1_1_420px]">
            <ScenarioList scenarios={scenarios} selectedRef={selectedRef} onSelect={setSelectedRef} />
          </div>
          <div className="flex min-w-0 flex-[1_1_440px] flex-col gap-6">
            {selected ? <ScenarioDetail scenario={selected} launching={state.launching} onRun={run} /> : null}
            <div ref={resultRef} className="scroll-mt-6">
              <RunResult
                state={state}
                onOpenIncident={onOpenIncident}
                onRefresh={() => void refreshActiveRun()}
                onRetryLaunch={() => void retryLastLaunch()}
              />
            </div>
            <SyntheticGeneratorCard client={client} mode={mode} onOpenIncident={onOpenIncident} />
          </div>
        </div>
      ) : null}
    </div>
  );
}
