import type { ComponentProps } from "react";
import { clsx } from "clsx";

export type BadgeTone = "critical" | "warning" | "success" | "info" | "neutral";

type BadgeProps = ComponentProps<"span"> & { tone?: BadgeTone };

export function Badge({ className, tone = "neutral", ...props }: BadgeProps) {
  return (
    <span
      data-tone={tone}
      className={clsx(
        "status-badge inline-flex max-w-full items-center gap-1 rounded-control px-1.5 py-0.5 text-[length:var(--font-size-badge)] leading-tight font-semibold",
        className,
      )}
      {...props}
    />
  );
}
