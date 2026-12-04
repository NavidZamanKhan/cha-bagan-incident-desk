import type { StepTone, StoryStep } from "../../lib/story.ts";
import { cn } from "@/lib/utils";

const TONE: Record<StepTone, string> = {
  done: "bg-primary text-primary-foreground",
  hold: "bg-hold text-hold-foreground ring-2 ring-hold-border",
  failed: "bg-danger-soft text-danger ring-2 ring-danger/50",
  todo: "bg-card text-muted-foreground ring-1 ring-border",
};

/** The 5 questions as a progress bar. Each step jumps to its section. */
export function StoryProgress({ steps }: { steps: StoryStep[] }) {
  return (
    <nav aria-label="Incident progress">
      <ol className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5">
        {steps.map((step, i) => (
          <li key={step.id}>
            <a
              href={`#step-${step.id}`}
              className={cn("block h-full rounded-xl px-3.5 py-3 text-sm no-underline focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none", TONE[step.tone])}
            >
              <span className={cn("block font-bold", step.tone === "todo" && "text-foreground")}>
                {i + 1}. {step.question}
              </span>
              <span className="mt-0.5 block opacity-90">{step.status}</span>
            </a>
          </li>
        ))}
      </ol>
    </nav>
  );
}
