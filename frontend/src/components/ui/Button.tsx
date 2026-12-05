import type { ComponentProps } from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { clsx } from "clsx";

const buttonVariants = cva(
  "inline-flex min-h-[36px] cursor-pointer items-center justify-center gap-2 rounded-control border px-3 py-1.5 font-sans text-[length:var(--font-size-control)] leading-tight font-semibold motion-safe:transition-colors motion-safe:duration-150 disabled:cursor-not-allowed disabled:opacity-50",
  {
    variants: {
      variant: {
        primary: "border-brand bg-brand text-on-brand enabled:hover:border-brand-hover enabled:hover:bg-brand-hover",
        secondary: "border-desk-border bg-desk-surface text-desk-text enabled:hover:bg-desk-hover",
      },
    },
    defaultVariants: { variant: "secondary" },
  },
);

type ButtonProps = ComponentProps<"button"> & VariantProps<typeof buttonVariants>;

export function Button({ className, variant, type = "button", ...props }: ButtonProps) {
  return (
    <button
      {...props}
      type={type}
      data-slot="desk-button"
      className={clsx(buttonVariants({ variant }), className)}
    />
  );
}
