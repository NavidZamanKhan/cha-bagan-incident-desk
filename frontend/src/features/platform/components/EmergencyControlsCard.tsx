import { forwardRef } from "react";
import type { KillSwitchState } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";

interface EmergencyControlsCardProps {
  killSwitch: KillSwitchState | null;
  deadman: string;
  onOpenControls: () => void;
}

/** Kill switch state at a glance, with the button that opens the real controls. */
export const EmergencyControlsCard = forwardRef<HTMLButtonElement, EmergencyControlsCardProps>(function EmergencyControlsCard(
  { killSwitch, deadman, onOpenControls },
  buttonRef,
) {
  const on = killSwitch?.kill_enabled;
  return (
    <section
      aria-labelledby="emergency-heading"
      className={cn(
        "flex flex-wrap items-center justify-between gap-4 rounded-2xl p-6",
        on ? "bg-hold ring-2 ring-hold-border" : "bg-card ring-1 ring-border",
      )}
    >
      <div className="min-w-0 max-w-[60ch]">
        <h2 id="emergency-heading" className={cn("text-xl font-bold", on && "text-hold-foreground")}>
          {on === undefined ? "Kill switch: unknown" : on ? "Kill switch is on" : "Kill switch is off"}
        </h2>
        <p className={cn("mt-1", on ? "text-hold-foreground" : "text-muted-foreground")}>
          {on === undefined
            ? "The backend did not report the kill switch."
            : on
              ? "Every incident is at L0: the AI can look and explain, but cannot act. This is the safe demo setting."
              : "The AI may act within each incident's autonomy level and the safety checks."}
        </p>
        <p className="mt-1 text-[13px] text-muted-foreground">
          Version {killSwitch?.version ?? "unknown"}. Dead-man switch: {deadman}.
        </p>
      </div>
      <Button ref={buttonRef} className="h-11 px-5 font-semibold" onClick={onOpenControls}>
        Open kill switch controls
      </Button>
    </section>
  );
});
