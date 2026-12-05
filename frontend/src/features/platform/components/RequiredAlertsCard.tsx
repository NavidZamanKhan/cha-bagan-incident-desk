import type { AlertView, ArchitectureStatus } from "@/features/architecture/lib/platformStatus.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { formatCount } from "@/features/command-desk/lib/format.ts";
import { cn } from "@/lib/utils";

/** The three alarms the challenge requires (section 14B). "Firing" is read from the live active alerts. */
const REQUIRED = [
  { id: "burn", name: "Customer error budget burning", when: "The indicator crosses the page burn threshold.", match: (a: AlertView) => /BURN|PAGE/i.test(a.code) },
  { id: "worker", name: "Worker stalled or queue too old", when: "No worker heartbeat, or an action waits too long.", match: (a: AlertView) => /WORKER|OUTBOX|QUEUE/i.test(a.code) },
  { id: "selfheal", name: "Our fix was reverted", when: "A self-healing controller undid a platform action.", match: (a: AlertView) => /SELF.?HEAL|REVERT/i.test(a.code) },
] as const;

/** Each required alarm with its trigger and whether it is firing right now. */
export function RequiredAlertsCard({ status }: { status: ArchitectureStatus }) {
  const { alerts, alertSummary } = status;
  return (
    <SectionCard
      title="Our three alarms"
      description="Each alarm fires on a condition and clears on its own when the condition goes away."
    >
      <ul className="flex flex-col gap-2">
        {REQUIRED.map((r) => {
          const firing = alerts.filter(r.match);
          return (
            <li
              key={r.id}
              className={cn("flex flex-wrap items-start justify-between gap-3 rounded-xl p-4", firing.length ? "bg-danger-soft ring-1 ring-danger/40" : "bg-muted")}
            >
              <div className="min-w-0">
                <div className="font-semibold">{r.name}</div>
                <div className="text-[13px] text-muted-foreground">{r.when}</div>
                {firing.map((a) => (
                  <div key={a.code} className="mt-1 font-mono text-[12px] text-danger">{a.code}: {a.detail}</div>
                ))}
              </div>
              <span className={cn("text-sm font-bold", firing.length ? "text-danger" : "text-primary")}>
                {firing.length ? "Firing now" : "Not firing"}
              </span>
            </li>
          );
        })}
      </ul>
      <p className="mt-3 text-[13px] text-muted-foreground">
        Active: {formatCount(alertSummary.active ?? alerts.length)}. Cleared so far: {formatCount(alertSummary.cleared)}.
        Failed notifications: {formatCount(alertSummary.notificationsFailed)}.
      </p>
    </SectionCard>
  );
}
