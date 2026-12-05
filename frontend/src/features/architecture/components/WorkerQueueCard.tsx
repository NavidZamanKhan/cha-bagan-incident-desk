import type { QueueView } from "../lib/platformStatus.ts";
import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";
import { Stat } from "@/features/command-desk/components/shared/Stat.tsx";
import { formatCount } from "@/features/command-desk/lib/format.ts";

/** Worker heartbeats and the action queue. Ambiguous actions are highlighted, they need a human. */
export function WorkerQueueCard({ queue }: { queue: QueueView }) {
  const age = queue.oldestAgeSeconds == null ? "none waiting" : `oldest ${Math.round(queue.oldestAgeSeconds)} s`;
  return (
    <SectionCard title="Worker and action queue" description="Actions are stored first, then a separate worker runs them, so none are lost or run twice.">
      <div className="grid grid-cols-2 gap-3">
        <Stat label="Workers active" value={formatCount(queue.workersActive)} hint={`of ${formatCount(queue.workersTotal)}, ${formatCount(queue.workersStale)} stale`} />
        <Stat label="Waiting" value={formatCount(queue.outboxPending)} hint={age} />
        <Stat label="Running now" value={formatCount(queue.outboxLeased)} />
        <Stat label="Unclear result" value={formatCount(queue.outboxAmbiguous)} hint={`${formatCount(queue.outboxFailed)} failed`} danger={(queue.outboxAmbiguous ?? 0) > 0} />
      </div>
    </SectionCard>
  );
}
