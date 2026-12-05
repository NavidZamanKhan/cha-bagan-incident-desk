import type { Severity } from "@/api/index.ts";
import { Badge } from "@/components/shadcn/badge";
import { cn } from "@/lib/utils";

const STYLE: Record<Severity, string> = {
  "SEV-1": "bg-danger text-white",
  "SEV-2": "bg-hold text-hold-foreground ring-1 ring-hold-border",
  "SEV-3": "bg-secondary text-secondary-foreground",
  UNATTRIBUTED: "bg-muted text-muted-foreground ring-1 ring-border",
};

export function SeverityBadge({ severity, className }: { severity: Severity; className?: string }) {
  return (
    <Badge className={cn("h-6 rounded-md px-2.5 text-[13px] font-bold", STYLE[severity], className)}>
      {severity}
    </Badge>
  );
}
