import type { ProbeDiagnostic, ProbeVisualStatus } from "@/state/reviewHealthStore.ts";
import type { Health } from "@/features/architecture/lib/platformStatus.ts";
import { HealthDot } from "@/features/architecture/components/HealthDot.tsx";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { formatBstTime } from "@/features/command-desk/lib/format.ts";

const TO_HEALTH: Record<ProbeVisualStatus, Health> = { healthy: "ok", degraded: "warn", blocked: "bad", unknown: "unknown" };

const PLAIN: Record<string, string> = {
  livez: "Is the API process running?",
  readyz: "Can the API reach its database?",
  health: "Overall platform report",
  killSwitch: "Can we read the kill switch?",
};

/** The four basic checks, each with the endpoint, result and how long it took. */
export function ProbesCard({ probes }: { probes: ProbeDiagnostic[] }) {
  return (
    <SectionCard title="Basic checks" description="Four quick calls to the backend. A slow or failed call shows here first.">
      <ul className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {probes.map((p) => (
          <li key={p.key} className="flex flex-col gap-1 rounded-xl bg-muted p-4">
            <div className="flex items-start justify-between gap-2">
              <span className="font-semibold">{PLAIN[p.key] ?? p.label}</span>
              <HealthDot health={TO_HEALTH[p.status]} />
            </div>
            <code className="font-mono text-[12px] text-muted-foreground">{p.endpointPath}</code>
            <span className="text-[13px]">
              {p.statusText}
              {p.latencyMs != null ? `, ${Math.round(p.latencyMs)} ms` : ""}
              {p.checkedAt ? `, at ${formatBstTime(p.checkedAt)}` : ""}
            </span>
            {p.error ? <span className="text-[13px] text-danger">{p.error.message}</span> : null}
          </li>
        ))}
      </ul>
    </SectionCard>
  );
}
