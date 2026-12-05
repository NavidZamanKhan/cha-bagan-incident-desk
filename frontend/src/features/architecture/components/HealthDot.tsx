import type { Health } from "../lib/platformStatus.ts";
import { cn } from "@/lib/utils";

const STYLE: Record<Health, { dot: string; label: string }> = {
  ok: { dot: "bg-primary", label: "Working" },
  warn: { dot: "bg-hold-border", label: "Needs attention" },
  bad: { dot: "bg-danger", label: "Failing" },
  off: { dot: "bg-muted-foreground/50", label: "Turned off" },
  unknown: { dot: "border-2 border-dashed border-muted-foreground bg-transparent", label: "Unknown" },
};

/** Status dot with a text label, so status never depends on colour alone. */
export function HealthDot({ health, className }: { health: Health; className?: string }) {
  const s = STYLE[health];
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-[13px] font-semibold", className)}>
      <span aria-hidden className={cn("size-2.5 rounded-full", s.dot)} />
      {s.label}
    </span>
  );
}
