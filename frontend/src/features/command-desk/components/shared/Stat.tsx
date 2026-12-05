import { cn } from "@/lib/utils";

interface StatProps {
  label: string;
  value: string;
  hint?: string;
  danger?: boolean;
}

/** Small number tile: label, big value, one-line hint. */
export function Stat({ label, value, hint, danger }: StatProps) {
  return (
    <div className="rounded-xl bg-muted p-4">
      <div className="text-[13px] text-muted-foreground">{label}</div>
      <div className={cn("mt-1 text-2xl font-bold tabular-nums", danger && "text-danger")}>{value}</div>
      {hint ? <div className="text-[13px] text-muted-foreground">{hint}</div> : null}
    </div>
  );
}
