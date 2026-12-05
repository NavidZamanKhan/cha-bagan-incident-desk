import type { ReactNode } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/shadcn/card";
import { cn } from "@/lib/utils";

interface SectionCardProps {
  id?: string;
  title: string;
  description?: string;
  /** "hold" draws the amber border used for anything waiting on a human. */
  tone?: "default" | "hold";
  className?: string;
  children: ReactNode;
}

/** One white card per story section. Keeps padding, radius and heading sizes the same everywhere. */
export function SectionCard({ id, title, description, tone = "default", className, children }: SectionCardProps) {
  const headingId = id ? `${id}-heading` : undefined;
  return (
    <Card
      id={id}
      aria-labelledby={headingId}
      className={cn(
        "gap-5 rounded-2xl py-6 shadow-none",
        tone === "hold" ? "ring-2 ring-hold-border" : "ring-border",
        className,
      )}
    >
      <CardHeader className="px-6 sm:px-7">
        <CardTitle id={headingId} className="text-xl font-bold">{title}</CardTitle>
        {description ? <CardDescription className="text-[15px]">{description}</CardDescription> : null}
      </CardHeader>
      <CardContent className="px-6 text-sm sm:px-7">{children}</CardContent>
    </Card>
  );
}
