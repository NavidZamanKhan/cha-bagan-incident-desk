import type { ReactNode } from "react";

export type BadgeTone = "critical" | "warning" | "success" | "info" | "neutral";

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

const TONE_GLYPH: Record<BadgeTone, string> = {
  critical: "!",
  warning: "▲",
  success: "✓",
  info: "●",
  neutral: "·",
};

export function StatusBadge({
  label,
  category = "generic",
  prefix,
  tone,
}: StatusBadgeProps) {
  const displayLabel = label && label.trim().length > 0 ? label : "Unknown";
  const resolvedTone = tone ?? resolveTone(label, category);

  return (
    <span className={`status-badge tone-${resolvedTone}`}>
      <span aria-hidden="true">{TONE_GLYPH[resolvedTone]}</span>
      {prefix ? <span className="status-badge-prefix">{prefix}:</span> : null}
      <span>{displayLabel}</span>
    </span>
  );
}

export interface DegradedBadgeProps {
  status: string;
  reason?: string | null;
}

export function DegradedBadge({ status, reason }: DegradedBadgeProps) {
  return (
    <div className="degraded-badge" role="status">
      <strong>{status}</strong>
      {reason ? <span>— {reason}</span> : null}
    </div>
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
    <div className="error-banner" role="alert">
      <div className="error-banner-body">
        <div>
          <strong className="mono">{error}</strong>: {message}
        </div>
        {detail ? <p className="error-banner-detail">{detail}</p> : null}
      </div>
      {onRetry ? (
        <button type="button" className="btn-secondary" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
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
