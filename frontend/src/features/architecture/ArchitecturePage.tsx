import { useMemo } from "react";
import { RefreshCw } from "lucide-react";
import type { DataSourceMode, DeskApiClient } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { StateMessage } from "@/features/command-desk/components/shared/StateMessage.tsx";
import { formatBstTime, humanize } from "@/features/command-desk/lib/format.ts";
import { usePlatformStatus } from "./hooks/usePlatformStatus.ts";
import { parseArchitectureStatus } from "./lib/platformStatus.ts";
import { DiagramGallery } from "./components/DiagramGallery.tsx";
import { ComponentGrid } from "./components/ComponentGrid.tsx";
import { WorkerQueueCard } from "./components/WorkerQueueCard.tsx";
import { PlatformSloCard } from "./components/PlatformSloCard.tsx";
import { AdapterModesCard } from "./components/AdapterModesCard.tsx";

interface ArchitecturePageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
}

/** Architecture: verified diagrams on top, live system state below. */
export function ArchitecturePage({ client, mode }: ArchitecturePageProps) {
  const { platform, readyz, error, loading, checkedAt, refresh } = usePlatformStatus(client);
  const status = useMemo(() => parseArchitectureStatus(platform, readyz), [platform, readyz]);

  return (
    <div className="mx-auto flex w-full max-w-[1220px] flex-col gap-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="max-w-[64ch]">
          <h1 className="text-3xl font-extrabold tracking-tight">Architecture</h1>
          <p className="mt-2 text-base leading-relaxed text-muted-foreground">
            How the desk is built, and what each part is doing right now. Diagrams are the verified design; the status below is read live from the backend.
          </p>
        </div>
        <div className="flex items-center gap-3 text-[13px] text-muted-foreground">
          <span>
            {mode === "mock" ? "Mock data. " : ""}
            Overall: <b className="text-foreground">{status.overall ? humanize(status.overall) : "UNKNOWN"}</b>, checked {formatBstTime(checkedAt)}
          </span>
          <Button variant="outline" size="icon-lg" className="size-11" aria-label="Check again" onClick={() => void refresh()} disabled={loading}>
            <RefreshCw className={loading ? "animate-spin motion-reduce:animate-none" : undefined} aria-hidden />
          </Button>
        </div>
      </header>

      {mode === "mock" ? (
        <p className="rounded-xl bg-hold px-4 py-3 text-sm text-hold-foreground ring-1 ring-hold-border">
          You are in Mock mode. Health values below come from fixture data, not a running system. Switch to Live API to see the real stack.
        </p>
      ) : null}
      {error ? (
        <StateMessage kind="error" title="The platform endpoint did not answer" description={`${error.message} Everything below shows UNKNOWN until it answers again.`} onRetry={() => void refresh()} />
      ) : null}

      <DiagramGallery />
      <ComponentGrid components={status.components} />
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <WorkerQueueCard queue={status.queue} />
        <AdapterModesCard adapters={status.adapters} />
      </div>
      <PlatformSloCard status={status} />
    </div>
  );
}
