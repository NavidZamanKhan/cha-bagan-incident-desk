import { forwardRef } from "react";
import type { IncidentView } from "@/api/index.ts";
import { Badge } from "@/components/shadcn/badge";
import { formatBstDay, formatBurn, formatPercent, humanize } from "../../lib/format.ts";
import { errorRate, worstTier } from "../../lib/story.ts";
import { SeverityBadge } from "../shared/SeverityBadge.tsx";

interface IncidentHeroProps {
  incident: IncidentView;
  sentence: string;
  subtext: string;
}

/** The answer first: one sentence, two numbers. The heading is focusable for keyboard users. */
export const IncidentHero = forwardRef<HTMLHeadingElement, IncidentHeroProps>(function IncidentHero(
  { incident, sentence, subtext },
  headingRef,
) {
  const rate = errorRate(incident);
  const tier = worstTier(incident);
  const proposed = incident.attribution?.decision === "proposed";
  const provenance = incident.provenance ?? incident.telemetry_source ??
    (incident.scope.environment === "synthetic-generated" ? "synthetic_generated" :
      incident.scope.environment === "fixture-replay" ? "fixture" : undefined);
  const provenanceLabel =
    provenance === "synthetic_generated"
      ? "Synthetic Generated"
      : provenance === "fixture_replay" || provenance === "fixture"
        ? "Fixture Replay"
        : provenance === "live" ? "Live Production"
        : provenance
          ? humanize(provenance)
          : null;

  return (
    <section className="flex flex-wrap items-end justify-between gap-7 rounded-2xl bg-card p-7 ring-1 ring-border sm:px-8">
      <div className="min-w-0 flex-[1_1_520px]">
        <div className="mb-3.5 flex flex-wrap items-center gap-2">
          <SeverityBadge severity={incident.severity} />
          <Badge variant="secondary" className="h-6 rounded-md px-2.5 text-[13px] font-semibold">
            {humanize(incident.lifecycle.toLowerCase())}
          </Badge>
          {provenanceLabel ? (
            <Badge variant="outline" className="h-6 rounded-md px-2.5 text-[13px] font-semibold">
              {provenanceLabel}
            </Badge>
          ) : null}
          {proposed ? (
            <Badge className="h-6 rounded-md bg-hold px-2.5 text-[13px] font-semibold text-hold-foreground ring-1 ring-hold-border">
              AI proposal, not confirmed
            </Badge>
          ) : null}
          <span className="text-[13px] text-muted-foreground">As of {formatBstDay(incident.as_of)}</span>
        </div>
        <h1 ref={headingRef} tabIndex={-1} className="max-w-[26ch] text-3xl leading-tight font-extrabold tracking-tight outline-none sm:text-[34px]">
          {sentence}
        </h1>
        <p className="mt-3 max-w-[62ch] text-base leading-relaxed text-muted-foreground">{subtext}</p>
      </div>
      <div className="flex flex-wrap gap-6">
        <p className="m-0">
          <span className="block text-[40px] leading-none font-extrabold text-danger tabular-nums">{formatPercent(rate)}</span>
          <span className="mt-1.5 block text-[13px] text-muted-foreground">of customer requests failed</span>
        </p>
        <p className="m-0">
          <span className="block text-[40px] leading-none font-extrabold tabular-nums">{formatBurn(tier?.burn_short)}</span>
          <span className="mt-1.5 block text-[13px] text-muted-foreground">faster than the budget allows</span>
        </p>
      </div>
    </section>
  );
});
