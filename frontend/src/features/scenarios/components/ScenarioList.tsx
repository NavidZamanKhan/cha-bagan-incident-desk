import type { ScenarioSummary } from "@/api/index.ts";
import { cn } from "@/lib/utils";
import { guideFor, SCENARIO_GUIDE } from "../lib/scenarioGuide.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";

interface ScenarioListProps {
  scenarios: ScenarioSummary[];
  selectedRef: string | null;
  onSelect: (datasetRef: string) => void;
}

/** Runnable scenarios come from the backend catalog. The rest of the challenge list is shown as "not runnable here yet". */
export function ScenarioList({ scenarios, selectedRef, onSelect }: ScenarioListProps) {
  const runnableIds = new Set(scenarios.map((s) => s.id.trim().toUpperCase()));
  const notRunnable = SCENARIO_GUIDE.filter((g) => !runnableIds.has(g.id));

  return (
    <SectionCard title="Scenarios you can run" description={`${scenarios.length} available from the backend in this mode.`}>
      <ul className="flex flex-col gap-1.5">
        {scenarios.map((s) => {
          const guide = guideFor(s.id);
          const selected = s.dataset_ref === selectedRef;
          return (
            <li key={s.dataset_ref}>
              <button
                type="button"
                aria-pressed={selected}
                onClick={() => onSelect(s.dataset_ref)}
                className={cn(
                  "grid w-full grid-cols-[36px_minmax(0,1fr)] items-center gap-3 rounded-xl p-3 text-left focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
                  selected ? "bg-secondary ring-2 ring-primary" : "bg-card ring-1 ring-border hover:bg-muted",
                )}
              >
                <span className="text-lg font-extrabold">{s.id}</span>
                <span className="min-w-0">
                  <span className="block font-semibold">{guide?.title ?? s.title}</span>
                  <span className="block text-muted-foreground">{guide?.story ?? s.title}</span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>

      {notRunnable.length > 0 ? (
        <>
          <h3 className="mt-6 mb-1 text-base font-bold">Not runnable here yet</h3>
          <p className="mb-3 text-muted-foreground">Part of the challenge, but the backend does not offer them in this mode.</p>
          <ul className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
            {notRunnable.map((g) => (
              <li key={g.id} className="rounded-lg border border-dashed border-border px-3 py-2 text-muted-foreground">
                <b className="text-foreground">{g.id}</b> {g.title}
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </SectionCard>
  );
}
