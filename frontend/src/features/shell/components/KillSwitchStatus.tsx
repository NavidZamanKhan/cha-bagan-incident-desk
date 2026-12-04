import type { KillSwitchState } from "@/api/index.ts";
import { cn } from "@/lib/utils";

/** Shows the real kill switch state. Clicking opens Platform health; it never toggles the switch. */
export function KillSwitchStatus({ killSwitch, onOpen }: { killSwitch: KillSwitchState | null; onOpen: () => void }) {
  const on = killSwitch?.kill_enabled;
  const title = on === undefined ? "Kill switch: unknown" : on ? "Kill switch is on" : "Kill switch is off";
  const body = on === undefined
    ? "The backend did not report it."
    : on
      ? "The AI can look and explain only (L0)."
      : "The AI acts within its autonomy level.";

  return (
    <button
      type="button"
      onClick={onOpen}
      className={cn(
        "w-full rounded-xl p-3 text-left text-[13px] focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
        on ? "bg-hold text-hold-foreground ring-1 ring-hold-border" : "bg-card ring-1 ring-sidebar-border",
      )}
    >
      <span className="mb-1 block font-semibold">{title}</span>
      <span className="block">{body}</span>
    </button>
  );
}
