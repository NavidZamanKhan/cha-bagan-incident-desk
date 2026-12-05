import type { ArchitectureStatus } from "../lib/platformStatus.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";

/** Which adapter each port uses. Only what the API reports is shown as known. */
export function AdapterModesCard({ adapters }: { adapters: ArchitectureStatus["adapters"] }) {
  return (
    <SectionCard
      title="Adapter modes"
      description="Each port can switch adapters by config. The API reports some of them; the rest are listed in the implementation map."
    >
      <ul className="flex flex-col divide-y divide-border">
        {adapters.map((a) => (
          <li key={a.name} className="flex justify-between gap-3 py-2.5">
            <span>{a.name}</span>
            <span className={a.known ? "font-mono text-[13px] font-semibold" : "font-mono text-[13px] text-muted-foreground"}>{a.value}</span>
          </li>
        ))}
      </ul>
      <p className="mt-3 text-[13px] text-muted-foreground">
        Not reported by the API: pipeline profile, AI reasoning adapter and remediation adapter. They show UNKNOWN here on purpose.
      </p>
    </SectionCard>
  );
}
