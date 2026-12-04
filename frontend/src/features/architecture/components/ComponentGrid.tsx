import type { ComponentStatus } from "../lib/platformStatus.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { HealthDot } from "./HealthDot.tsx";

/** One tile per component, straight from the live platform response. */
export function ComponentGrid({ components }: { components: ComponentStatus[] }) {
  return (
    <SectionCard
      title="Component health, right now"
      description="Read live from the backend every 10 seconds. UNKNOWN means the backend does not report it, not that it is fine."
    >
      <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {components.map((c) => (
          <li key={c.id} className="flex flex-col gap-1.5 rounded-xl bg-muted p-4">
            <div className="flex items-start justify-between gap-2">
              <span className="font-semibold">{c.name}</span>
              <HealthDot health={c.health} />
            </div>
            <span className="font-mono text-[13px] break-words">{c.value}</span>
            <span className="text-[13px] text-muted-foreground">{c.note}</span>
          </li>
        ))}
      </ul>
    </SectionCard>
  );
}
