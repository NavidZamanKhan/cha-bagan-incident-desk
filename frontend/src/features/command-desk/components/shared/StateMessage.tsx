import type { ReactNode } from "react";
import { AlertTriangle, Inbox, Loader2 } from "lucide-react";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";

interface StateMessageProps {
  kind: "loading" | "empty" | "error";
  title: string;
  description?: string;
  action?: ReactNode;
  onRetry?: () => void;
  className?: string;
}

const ICON = { loading: Loader2, empty: Inbox, error: AlertTriangle };

/** One component for loading, empty and error states, so they all look and read the same. */
export function StateMessage({ kind, title, description, action, onRetry, className }: StateMessageProps) {
  const Icon = ICON[kind];
  return (
    <div
      role={kind === "error" ? "alert" : "status"}
      className={cn(
        "flex flex-col items-center gap-2 rounded-xl border border-dashed p-6 text-center text-sm",
        kind === "error" ? "border-danger/40 bg-danger-soft text-danger" : "border-border bg-card text-muted-foreground",
        className,
      )}
    >
      <Icon className={cn("size-5", kind === "loading" && "animate-spin motion-reduce:animate-none")} aria-hidden />
      <p className="font-semibold text-foreground">{title}</p>
      {description ? <p className="max-w-md">{description}</p> : null}
      {onRetry ? <Button variant="outline" size="lg" onClick={onRetry}>Try again</Button> : null}
      {action}
    </div>
  );
}
