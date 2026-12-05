import type { ComponentProps } from "react";
import { clsx } from "clsx";

type AlertProps = ComponentProps<"div"> & { tone: "critical" | "warning" };

export function Alert({ className, tone, ...props }: AlertProps) {
  return (
    <div
      data-tone={tone}
      className={clsx("ui-alert min-w-0 rounded-control border border-s-2", className)}
      {...props}
    />
  );
}
