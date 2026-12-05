import type { DataSourceMode } from "@/api/index.ts";
import { cn } from "@/lib/utils";

const OPTIONS: readonly { id: DataSourceMode; label: string }[] = [
  { id: "mock", label: "Mock" },
  { id: "live", label: "Live API" },
];

interface DataSourceSwitchProps {
  mode: DataSourceMode;
  onChange: (mode: DataSourceMode) => void;
}

/** Mock fixtures vs the real backend. Always visible, so judges know what they are looking at. */
export function DataSourceSwitch({ mode, onChange }: DataSourceSwitchProps) {
  return (
    <div className="rounded-xl bg-card p-3 ring-1 ring-sidebar-border">
      <div className="mb-2 text-[13px] font-semibold">Data source</div>
      <div role="group" aria-label="Data source" className="grid grid-cols-2 gap-1 rounded-lg bg-muted p-1">
        {OPTIONS.map((o) => (
          <button
            key={o.id}
            type="button"
            aria-pressed={o.id === mode}
            onClick={() => onChange(o.id)}
            className={cn(
              "min-h-9 rounded-md text-[13px] font-semibold focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none",
              o.id === mode ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground",
            )}
          >
            {o.label}
          </button>
        ))}
      </div>
      <p className="mt-2 text-[12px] text-muted-foreground">
        {mode === "mock" ? "Recorded fixture data, no backend needed." : "Real data from the backend."}
      </p>
    </div>
  );
}
