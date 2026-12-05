import { FileSearch } from "lucide-react";
import type { IncidentView } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { humanize } from "../../lib/format.ts";
import { configChanges, topCandidate } from "../../lib/story.ts";
import { SectionCard } from "../shared/SectionCard.tsx";
import { ConfigDiff } from "./ConfigDiff.tsx";

interface CauseSectionProps {
  incident: IncidentView;
  onOpenEvidence: (ref: string) => void;
}

/** Step 2: the failing service vs the real cause, the config change, proof and what was ruled out. */
export function CauseSection({ incident, onOpenEvidence }: CauseSectionProps) {
  const attribution = incident.attribution;
  const candidate = topCandidate(incident);
  const changes = configChanges(candidate);
  // Clickable proof = evidence IDs on the changed fields and on the attribution findings.
  // Evidence IDs look like "mock-ev-A-met" or "ev:..."; free-text reasons do not contain spaces-free ids.
  const isRef = (s: string) => !/\s/.test(s) && s.length <= 200;
  const supportRefs = candidate?.support.filter(isRef) ?? [];
  const supportText = candidate?.support.filter((s) => !isRef(s)) ?? [];
  const proof = [...new Set([
    ...(candidate?.fields.flatMap((f) => f.evidence_refs) ?? []),
    ...(attribution?.findings.flatMap((f) => f.evidence_refs) ?? []),
    ...supportRefs,
  ])];
  const service = incident.scope.service;

  return (
    <SectionCard
      id="step-cause"
      title="2. What broke?"
      description="The service showing errors is not always the broken one. We name the exact change and show the proof."
    >
      {!attribution || !candidate ? (
        <p className="rounded-lg bg-muted p-3 text-muted-foreground">
          {attribution?.decision === "abstained"
            ? `The AI declined to name a cause: ${attribution.reason}`
            : "No cause has been attributed yet. In live mode this needs the attribution step to be wired in the backend."}
        </p>
      ) : (
        <div className="flex flex-col gap-5">
          <ol aria-label="Request path" className="flex flex-wrap items-center gap-2.5">
            {service ? (
              <li className="rounded-lg border border-border px-3.5 py-2.5">
                {service} <span className="text-muted-foreground">shows the errors</span>
              </li>
            ) : null}
            {service ? <li aria-hidden className="text-muted-foreground">›</li> : null}
            <li className="rounded-lg border-2 border-danger bg-danger-soft px-3.5 py-2 font-semibold">
              {candidate.entity} <span className="font-normal text-danger">{humanize(candidate.mechanism)}</span>
            </li>
          </ol>

          {changes.length > 0 ? <ConfigDiff changes={changes} /> : null}

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <h3 className="mb-1.5 text-sm font-semibold">Proof</h3>
              {proof.length === 0 ? (
                <p className="text-muted-foreground">No evidence links were returned.</p>
              ) : (
                <ul className="flex flex-col">
                  {proof.map((ref) => (
                    <li key={ref}>
                      <Button variant="link" className="h-auto px-0 py-1.5 text-left font-mono text-xs whitespace-normal break-all" onClick={() => onOpenEvidence(ref)}>
                        <FileSearch aria-hidden /> {ref}
                      </Button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
            <div>
              {supportText.length > 0 ? (
                <>
                  <h3 className="mb-1.5 text-sm font-semibold">Supports this cause</h3>
                  <ul className="mb-3 flex flex-col gap-1.5 text-muted-foreground">
                    {supportText.map((s) => <li key={s} className="break-words">{s}</li>)}
                  </ul>
                </>
              ) : null}
              <h3 className="mb-1.5 text-sm font-semibold">Ruled out or against</h3>
              {candidate.against.length === 0 ? (
                <p className="text-muted-foreground">Nothing recorded.</p>
              ) : (
                <ul className="flex flex-col gap-1.5 text-muted-foreground">
                  {candidate.against.map((a) => <li key={a} className="break-words">{a}</li>)}
                </ul>
              )}
              {candidate.missing.length > 0 ? (
                <p className="mt-2 rounded-lg bg-hold px-3 py-2 text-hold-foreground">
                  {candidate.missing.length} piece(s) of evidence are missing, so this stays a proposal.
                </p>
              ) : null}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button className="h-11 px-4 font-semibold" disabled>Confirm this cause</Button>
            <Button variant="outline" className="h-11 px-4 font-semibold" disabled>Correct it</Button>
            <span className="text-[13px] text-muted-foreground">
              Status: {humanize(attribution.decision)}. Confirming needs the backend attribution route, which is not ready yet.
            </span>
          </div>
        </div>
      )}
    </SectionCard>
  );
}
