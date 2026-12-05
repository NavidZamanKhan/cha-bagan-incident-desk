import type { ReactNode } from "react";
import { Check, CircleAlert, Info, Minus, RotateCw, TriangleAlert, type LucideIcon } from "lucide-react";
import { Alert } from "./ui/Alert.tsx";
import { Badge, type BadgeTone } from "./ui/Badge.tsx";
import { Button } from "./ui/Button.tsx";

export type { BadgeTone } from "./ui/Badge.tsx";

export type BadgeCategory =
  | "severity"
  | "lifecycle"
  | "processing"
  | "decision"
  | "quality"
  | "gate"
  | "autonomy"
  | "generic";

export function resolveTone(
  label: string | null | undefined,
  category: BadgeCategory = "generic",
): BadgeTone {
  if (!label) {
    return "neutral";
  }

  const normalized = label.trim().toUpperCase();
  if (!normalized) {
    return "neutral";
  }

  switch (category) {
    case "severity":
      if (normalized === "SEV-1") return "critical";
      if (normalized === "SEV-2") return "warning";
      if (normalized === "SEV-3") return "info";
      if (normalized === "UNATTRIBUTED") return "neutral";
      return "neutral";

    case "gate":
      if (normalized === "REFUSE") return "critical";
      if (normalized === "HOLD") return "warning";
      if (normalized === "PASS") return "success";
      return "neutral";

    case "quality":
      if (normalized === "MEASURED") return "success";
      if (normalized === "PARTIAL" || normalized === "PROJECTED") return "warning";
      if (normalized === "UNAVAILABLE") return "critical";
      return "neutral";

    case "autonomy":
      if (normalized === "L0") return "neutral";
      if (normalized === "L1") return "info";
      if (normalized === "L2") return "warning";
      if (normalized === "L3") return "success";
      return "neutral";

    case "lifecycle":
      if (normalized === "ESCALATED") return "critical";
      if (normalized === "AWAITING_APPROVAL" || normalized === "NEEDS_REVIEW") return "warning";
      if (normalized === "RESOLVED") return "success";
      if (
        normalized === "DETECTED" ||
        normalized === "ATTRIBUTING" ||
        normalized === "ATTRIBUTED" ||
        normalized === "PLANNING" ||
        normalized === "EXECUTING" ||
        normalized === "VERIFYING"
      ) {
        return "info";
      }
      return "neutral";

    case "processing":
      if (normalized === "FAILED") return "critical";
      if (normalized === "DEGRADED") return "warning";
      if (normalized === "COMPLETED") return "success";
      if (normalized === "QUEUED" || normalized === "RUNNING") return "info";
      return "neutral";

    case "decision":
      if (normalized === "REJECTED") return "critical";
      if (normalized === "PENDING" || normalized === "EDITED" || normalized === "TAKEN_OVER") {
        return "warning";
      }
      if (normalized === "CONFIRMED") return "success";
      return "neutral";

    case "generic":
    default:
      return "neutral";
  }
}

export interface StatusBadgeProps {
  label: string | null | undefined;
  category?: BadgeCategory;
  prefix?: string;
  tone?: BadgeTone;
}

const TONE_ICON: Record<BadgeTone, LucideIcon> = {
  critical: CircleAlert,
  warning: TriangleAlert,
  success: Check,
  info: Info,
  neutral: Minus,
};

export function StatusBadge({
  label,
  category = "generic",
  prefix,
  tone,
}: StatusBadgeProps) {
  const displayLabel = label && label.trim().length > 0 ? label : "Unknown";
  const resolvedTone = tone ?? resolveTone(label, category);
  const Icon = TONE_ICON[resolvedTone];

  return (
    <Badge tone={resolvedTone}>
      <Icon aria-hidden="true" size={12} />
      {prefix ? <span className="status-badge-prefix">{prefix}:</span> : null}
      <span>{displayLabel}</span>
    </Badge>
  );
}

export interface DegradedBadgeProps {
  status: string;
  reason?: string | null;
}

export function DegradedBadge({ status, reason }: DegradedBadgeProps) {
  return (
    <Alert className="degraded-badge" role="status" tone="warning">
      <TriangleAlert aria-hidden="true" size={15} />
      <span><strong>{status}</strong>{reason ? ` · ${reason}` : null}</span>
    </Alert>
  );
}

export interface LoadingStateProps {
  label?: string;
}

export function LoadingState({ label = "Loading..." }: LoadingStateProps) {
  return (
    <div className="state-loading" role="status" aria-live="polite">
      <p className="state-title">{label}</p>
    </div>
  );
}

export interface ErrorBannerProps {
  error: string;
  message: string;
  detail?: string | null;
  onRetry?: () => void;
}

export function ErrorBanner({ error, message, detail, onRetry }: ErrorBannerProps) {
  return (
    <Alert className="error-banner" role="alert" tone="critical">
      <div className="error-banner-body">
        <div>
          <strong className="mono">{error}</strong>: {message}
        </div>
        {detail ? <p className="error-banner-detail">{detail}</p> : null}
      </div>
      {onRetry ? (
        <Button onClick={onRetry}>
          <RotateCw aria-hidden="true" size={14} />
          Retry
        </Button>
      ) : null}
    </Alert>
  );
}

export interface EmptyStateProps {
  title: string;
  description: string;
  action?: ReactNode;
}

export function EmptyState({ title, description, action }: EmptyStateProps) {
  return (
    <div className="state-empty">
      <h2 className="state-title">{title}</h2>
      <p className="state-description">{description}</p>
      {action ?? null}
    </div>
  );
}
