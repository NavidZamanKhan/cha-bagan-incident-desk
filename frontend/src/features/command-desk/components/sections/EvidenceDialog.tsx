import { useEffect, useState } from "react";
import type { DeskApiClient, ErrorBody, EvidenceRef } from "@/api/index.ts";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/shadcn/dialog";
import { normalizeApiError } from "@/state/deskStore.ts";
import { formatBstTime, humanize } from "../../lib/format.ts";
import { StateMessage } from "../shared/StateMessage.tsx";

interface EvidenceDialogProps {
  client: DeskApiClient;
  evidenceRef: string | null;
  onClose: () => void;
}

/** Opens one piece of proof by its ID. Shows exactly what the backend returns, or why it can't. */
export function EvidenceDialog({ client, evidenceRef, onClose }: EvidenceDialogProps) {
  const [evidence, setEvidence] = useState<EvidenceRef | null>(null);
  const [error, setError] = useState<ErrorBody | null>(null);

  useEffect(() => {
    setEvidence(null);
    setError(null);
    if (!evidenceRef) return;
    const controller = new AbortController();
    client
      .getEvidence(evidenceRef, { signal: controller.signal })
      .then((e) => !controller.signal.aborted && setEvidence(e))
      .catch((err: unknown) => !controller.signal.aborted && setError(normalizeApiError(err)));
    return () => controller.abort();
  }, [client, evidenceRef]);

  return (
    <Dialog open={evidenceRef != null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[85vh] overflow-y-auto font-sans sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle className="text-lg font-bold">Proof</DialogTitle>
          <DialogDescription className="font-mono text-xs break-all">{evidenceRef}</DialogDescription>
        </DialogHeader>
        {error ? <StateMessage kind="error" title={error.message} description={error.detail} /> : null}
        {!error && !evidence ? <StateMessage kind="loading" title="Opening proof…" /> : null}
        {evidence ? (
          <div className="flex flex-col gap-3 text-sm">
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5">
              <dt className="text-muted-foreground">Type</dt><dd className="m-0">{humanize(evidence.kind)}</dd>
              <dt className="text-muted-foreground">About</dt><dd className="m-0 font-mono text-xs break-all">{evidence.entity_ref}</dd>
              <dt className="text-muted-foreground">Source</dt><dd className="m-0 font-mono text-xs break-all">{evidence.source_ref}</dd>
              <dt className="text-muted-foreground">Seen at</dt><dd className="m-0">{formatBstTime(evidence.observed_at)}</dd>
              <dt className="text-muted-foreground">Quality</dt><dd className="m-0">{humanize(evidence.quality)}</dd>
            </dl>
            {evidence.raw ? (
              <pre className="max-h-72 overflow-auto rounded-lg bg-ink p-3 font-mono text-xs text-ink-foreground">
                {JSON.stringify(evidence.raw, null, 2)}
              </pre>
            ) : null}
          </div>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
