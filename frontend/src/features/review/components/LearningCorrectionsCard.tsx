import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  ApiError,
  type CorrectionItem,
  type DeskApiClient,
  type LearningDecisionResponse,
  type ReviewCorrection,
} from "@/api/index.ts";
import { Badge } from "@/components/shadcn/badge";
import { Button } from "@/components/shadcn/button";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";

interface LearningCorrectionsCardProps {
  client: DeskApiClient;
  incidentId: string;
  incidentVersion: number;
}

function makeCorrectionKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `corr-ui-${crypto.randomUUID()}`;
  }
  return `corr-ui-${Date.now().toString(36)}`;
}

export function LearningCorrectionsCard({
  client,
  incidentId,
  incidentVersion,
}: LearningCorrectionsCardProps) {
  const [learning, setLearning] = useState<LearningDecisionResponse | null>(null);
  const [corrections, setCorrections] = useState<CorrectionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [latestCorrection, setLatestCorrection] = useState<ReviewCorrection | null>(null);
  const [afterRef, setAfterRef] = useState("");
  const [rationale, setRationale] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitStatus, setSubmitStatus] = useState<{ kind: "ok" | "err"; message: string } | null>(null);

  const loadAll = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setLoadError(null);
      try {
        const [learnRes, corrRes, pirRes] = await Promise.allSettled([
          client.getLearningDecision(incidentId, { signal }),
          client.getCorrections(incidentId, { signal }),
          client.getReview(incidentId, { signal }),
        ]);
        if (signal?.aborted) return;
        setLearning(learnRes.status === "fulfilled" ? learnRes.value : null);
        setLatestCorrection(pirRes.status === "fulfilled" ? (pirRes.value.corrections?.at(-1) ?? null) : null);
        setCorrections(corrRes.status === "fulfilled" ? corrRes.value.items : []);
        if (learnRes.status === "rejected" || corrRes.status === "rejected" || pirRes.status === "rejected") {
          setLoadError("Some learning or correction records could not be loaded.");
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [client, incidentId],
  );

  useEffect(() => {
    const ac = new AbortController();
    void loadAll(ac.signal);
    return () => ac.abort();
  }, [loadAll, incidentVersion]);

  const review = learning?.learning_review;
  const beforeRef = typeof latestCorrection?.after.ref === "string"
    ? latestCorrection.after.ref : review?.selected_ref;
  const availableOptions = review?.options.filter((option) => option.ref !== beforeRef) ?? [];
  const selected = availableOptions.find((option) => option.ref === afterRef);
  const canCorrect = Boolean(beforeRef && availableOptions.length && !review?.contradictory_evidence);

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (submitting) return;
    if (!canCorrect || !beforeRef || !selected || !rationale.trim()) {
      setSubmitStatus({ kind: "err", message: "Choose a review question and enter a rationale." });
      return;
    }

    setSubmitting(true);
    setSubmitStatus(null);
    try {
      await client.submitCorrection(
        incidentId,
        {
          before_ref: beforeRef,
          after_ref: selected.ref,
          rationale: rationale.trim(),
          evidence_refs: selected.evidence_refs,
          supersedes: latestCorrection?.id ?? null,
        },
        learning?.incident_version ?? incidentVersion,
        makeCorrectionKey(),
      );
      setSubmitStatus({ kind: "ok", message: "Correction recorded in audit history." });
      setAfterRef("");
      setRationale("");
      await loadAll();
    } catch (err: unknown) {
      const msg =
        err instanceof ApiError
          ? err.status === 401 || err.status === 403
            ? "Sign in as a trusted operator to record corrections."
            : err.detail || err.message
          : "Failed to record correction.";
      setSubmitStatus({ kind: "err", message: msg });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <SectionCard
      title="Learning & operator corrections"
      description="Audit-backed attribution corrections and learning review state."
    >
      {loading && !learning ? <StateMessage kind="loading" title="Loading learning state…" /> : null}
      {loadError ? <StateMessage kind="error" title="Unavailable" description={loadError} /> : null}

      {learning ? (
        <div className="mb-4 rounded-xl bg-secondary/60 p-3 text-[13px]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold">Latest learning review</span>
            <Badge variant="outline" className="h-5 px-2 font-mono text-[11px]">
              v{learning.incident_version}
            </Badge>
          </div>
          <p className="mt-1 text-muted-foreground">
            {review?.options.find((option) => option.ref === beforeRef)?.question
              ?? "No evidence review question recorded."}
          </p>
        </div>
      ) : null}

      {corrections.length > 0 ? (
        <ul className="mb-4 flex flex-col gap-2">
          {corrections.map((c) => (
            <li key={c.event_id} className="rounded-lg border border-border p-2.5 text-[13px]">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <code className="font-mono text-[12px] font-semibold">{c.proposal_ref}</code>
                <span className="text-[12px] text-muted-foreground">{c.recorded_at}</span>
              </div>
              {c.evidence_refs && c.evidence_refs.length > 0 ? (
                <p className="mt-1 text-[12px] text-muted-foreground">
                  Evidence: <code className="font-mono">{c.evidence_refs.join(", ")}</code>
                </p>
              ) : null}
            </li>
          ))}
        </ul>
      ) : (
        <p className="mb-4 text-[13px] text-muted-foreground">No operator corrections recorded for this incident.</p>
      )}

      {canCorrect ? (
      <form onSubmit={(e) => void handleSubmit(e)} className="flex flex-col gap-2.5 border-t border-border pt-3">
        <label className="flex flex-col gap-1 text-[13px] font-semibold">
          Prioritize a different evidence question
          <select value={afterRef} onChange={(e) => setAfterRef(e.target.value)} required
            className="h-9 rounded-lg border border-input bg-background px-2.5">
            <option value="">Choose a question</option>
            {availableOptions.map((option) => <option key={option.ref} value={option.ref}>{option.question}</option>)}
          </select>
        </label>
        <textarea
          rows={2}
          aria-label="Correction rationale"
          placeholder="Correction rationale"
          maxLength={2000}
          required
          value={rationale}
          onChange={(e) => setRationale(e.target.value)}
          className="rounded-lg border border-input bg-background p-2.5 text-[13px]"
        />
        <div className="flex items-center gap-2">
          <Button type="submit" size="sm" disabled={submitting}>
            {submitting ? "Saving…" : "Submit Correction"}
          </Button>
          {submitStatus ? (
            <span className={submitStatus.kind === "err" ? "text-[12px] text-danger" : "text-[12px] text-muted-foreground"}>
              {submitStatus.message}
            </span>
          ) : null}
        </div>
      </form>
      ) : null}
    </SectionCard>
  );
}
