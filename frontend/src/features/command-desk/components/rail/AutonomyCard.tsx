import type { KillSwitchState } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";
import { SectionCard } from "../shared/SectionCard.tsx";

const LEVELS = [
  { id: "L0", text: "Look and explain only" },
  { id: "L1", text: "Suggest, a human confirms" },
  { id: "L2", text: "Act after a named human approves" },
  { id: "L3", text: "Act alone on small, undoable steps" },
] as const;

interface AutonomyCardProps {
  killSwitch: KillSwitchState | null;
  onManage: () => void;
}

/** Explains the 4 levels. L0 is highlighted only when the backend says the kill switch is on. */
export function AutonomyCard({ killSwitch, onManage }: AutonomyCardProps) {
  const killed = killSwitch?.kill_enabled;
  return (
    <SectionCard title="How much the AI may do">
      {killed === undefined ? (
        <p className="mb-2 text-muted-foreground">Kill switch state unknown: the backend did not answer.</p>
      ) : null}
      <ul className="flex flex-col gap-1.5">
        {LEVELS.map((l) => {
          const active = l.id === "L0" && killed === true;
          return (
            <li
              key={l.id}
              className={cn(
                "rounded-lg px-3 py-2.5",
                active ? "bg-hold text-hold-foreground ring-1 ring-hold-border" : "text-muted-foreground ring-1 ring-secondary",
              )}
            >
              <b className={active ? undefined : "text-foreground"}>{l.id}</b> {l.text}
              {active ? <span className="block text-[13px]">On now: the kill switch is active.</span> : null}
            </li>
          );
        })}
      </ul>
      <Button variant="outline" className="mt-3 h-11 w-full font-semibold" onClick={onManage}>
        Manage autonomy and kill switch
      </Button>
    </SectionCard>
  );
}
