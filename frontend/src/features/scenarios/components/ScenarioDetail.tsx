import { Play } from "lucide-react";
import type { ScenarioSummary } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { guideFor } from "../lib/scenarioGuide.ts";

interface ScenarioDetailProps {
  scenario: ScenarioSummary;
  launching: boolean;
  onRun: () => void;
}

/** What the selected scenario is, what a correct desk should do, and the Run button. */
export function ScenarioDetail({ scenario, launching, onRun }: ScenarioDetailProps) {
  const guide = guideFor(scenario.id);
  return (
    <SectionCard title={`Scenario ${scenario.id}: ${guide?.title ?? scenario.title}`}>
      <p className="mb-4 text-[15px] leading-relaxed text-muted-foreground">{guide?.story ?? scenario.title}</p>
      {guide ? (
        <>
          <h3 className="mb-1.5 text-sm font-semibold">What a correct desk does</h3>
          <ul className="mb-5 list-disc pl-5 leading-relaxed text-muted-foreground">
            {guide.correctDesk.map((line) => <li key={line}>{line}</li>)}
          </ul>
        </>
      ) : null}
      <div className="flex flex-wrap items-center gap-3">
        <Button className="h-12 px-6 text-[15px] font-bold" onClick={onRun} disabled={launching}>
          <Play aria-hidden /> {launching ? "Starting…" : `Run scenario ${scenario.id}`}
        </Button>
        <span className="font-mono text-[12px] text-muted-foreground break-all">{scenario.dataset_ref}</span>
      </div>
    </SectionCard>
  );
}
