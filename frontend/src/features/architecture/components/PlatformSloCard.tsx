import type { AlertView, ArchitectureStatus } from "../lib/platformStatus.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { Stat } from "@/features/command-desk/components/shared/Stat.tsx";
import { formatBurn, formatCount, formatPercent, humanize } from "@/features/command-desk/lib/format.ts";
import { cn } from "@/lib/utils";

function AlertRow({ alert }: { alert: AlertView }) {
  const critical = alert.severity.toLowerCase().includes("crit") || alert.severity === "SEV-1";
  return (
    <li className={cn("rounded-lg px-3 py-2.5", critical ? "bg-danger-soft text-danger" : "bg-hold text-hold-foreground")}>
      <b className="font-mono text-[13px]">{alert.code}</b> <span className="text-[13px]">({alert.severity})</span>
      {alert.detail ? <span className="block text-[13px]">{alert.detail}</span> : null}
    </li>
  );
}

/** The platform's own SLO (API requests only) and its active alerts. */
export function PlatformSloCard({ status }: { status: ArchitectureStatus }) {
  const { slo, alerts, alertSummary } = status;
  return (
    <SectionCard title="Our own reliability" description="The desk watches itself too. This SLO covers the platform API's own requests.">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Stat label="Availability" value={formatPercent(slo.availability, 2)} hint={`target ${formatPercent(slo.objective, 1)}`} />
        <Stat label="Burn rate" value={formatBurn(slo.burnRate)} hint={`page at ${formatBurn(slo.pageThreshold)}`} danger={(slo.burnRate ?? 0) >= (slo.pageThreshold ?? Infinity)} />
        <Stat label="Budget left" value={formatPercent(slo.budgetRemaining, 0)} />
        <Stat label="Requests" value={formatCount(slo.totalRequests)} hint={slo.status ? humanize(slo.status) : "status unknown"} />
      </div>
      <h3 className="mt-5 mb-2 text-sm font-semibold">
        Active alerts: {formatCount(alertSummary.active ?? alerts.length)}
        <span className="font-normal text-muted-foreground"> (cleared so far: {formatCount(alertSummary.cleared)})</span>
      </h3>
      {alerts.length === 0 ? (
        <p className="text-muted-foreground">No active alerts.</p>
      ) : (
        <ul className="flex flex-col gap-2">{alerts.map((a) => <AlertRow key={`${a.code}:${a.detail}`} alert={a} />)}</ul>
      )}
    </SectionCard>
  );
}
