import { CheckCircle2, CircleDashed, XCircle } from "lucide-react";
import type { IncidentView } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { canCloseIncident } from "@/state/recoveryStore.ts";
import { SectionCard } from "../shared/SectionCard.tsx";

function Check({ label, value, waiting }: { label: string; value: boolean | null | undefined; waiting: string }) {
  const Icon = value === true ? CheckCircle2 : value === false ? XCircle : CircleDashed;
  const text = value === true ? "Yes" : value === false ? "No" : waiting;
  return (
    <div className="flex gap-3 rounded-xl border border-dashed border-input p-4">
      <Icon className={value === true ? "text-primary" : value === false ? "text-danger" : "text-muted-foreground"} aria-hidden />
      <div>
        <div className="font-semibold">{label}</div>
        <div className="mt-0.5 text-muted-foreground">{text}</div>
      </div>
    </div>
  );
}

interface VerifySectionProps {
  incident: IncidentView;
  onOpenVerification: () => void;
}

/** Step 4: two separate checks. Closing is only allowed when the backend says both passed. */
export function VerifySection({ incident, onOpenVerification }: VerifySectionProps) {
  const v = incident.verification;
  const closure = canCloseIncident(incident);

  return (
    <SectionCard
      id="step-worked"
      title="4. Did it work?"
      description="A fix that ran is not a recovery. We close only when the cause is gone and customers are fine again."
    >
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Check label="Cause removed?" value={v?.cause_removed} waiting="Waiting for the fix and the config sync" />
        <Check label="Customers recovered?" value={v?.symptom_resolved} waiting="Waiting: error rate must stay low for the hold period" />
      </div>
      {v?.remaining_gap ? <p className="mt-3 rounded-lg bg-hold px-3 py-2 text-hold-foreground">{v.remaining_gap}</p> : null}
      <div className="mt-4 flex flex-wrap items-center gap-2.5">
        <Button variant={closure.allowed ? "default" : "outline"} className="h-11 px-5 font-semibold" onClick={onOpenVerification}>
          {closure.allowed ? "Close incident" : "Verify recovery"}
        </Button>
        <span className="text-[13px] text-muted-foreground">{closure.reason}</span>
      </div>
    </SectionCard>
  );
}
