import { useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw } from "lucide-react";
import type { DataSourceMode, DeskApiClient, KillSwitchState, PlatformHealth } from "@/api/index.ts";
import { AutonomyControls } from "@/components/AutonomyControls.tsx";
import { Button } from "@/components/shadcn/button";
import { parseArchitectureStatus } from "@/features/architecture/lib/platformStatus.ts";
import { WorkerQueueCard } from "@/features/architecture/components/WorkerQueueCard.tsx";
import { PlatformSloCard } from "@/features/architecture/components/PlatformSloCard.tsx";
import { ControlsDialog } from "@/features/command-desk/components/shared/ControlsDialog.tsx";
import { formatBstTime, humanize } from "@/features/command-desk/lib/format.ts";
import { usePlatformProbes } from "./hooks/usePlatformProbes.ts";
import { EmergencyControlsCard } from "./components/EmergencyControlsCard.tsx";
import { ProbesCard } from "./components/ProbesCard.tsx";
import { RequiredAlertsCard } from "./components/RequiredAlertsCard.tsx";

interface PlatformPageProps {
  client: DeskApiClient;
  mode: DataSourceMode;
  health: PlatformHealth | null;
  killSwitch: KillSwitchState | null;
  /** True when the user came here from the sidebar kill switch: open the controls right away. */
  openControls: boolean;
  onControlsOpened: () => void;
  onStateChanged: () => void;
}

/** Is our own system healthy, are our alarms firing, and the emergency stop. */
export function PlatformPage(props: PlatformPageProps) {
  const { client, mode } = props;
  const { state, refresh } = usePlatformProbes(client, mode, { health: props.health, killSwitch: props.killSwitch });
  const health = state.health ?? props.health;
  const killSwitch = state.killSwitch ?? props.killSwitch;
  const status = useMemo(() => parseArchitectureStatus(health, state.readyz), [health, state.readyz]);
  const deadman = status.components.find((c) => c.id === "deadman")?.value ?? "UNKNOWN";

  const [controlsOpen, setControlsOpen] = useState(false);
  const controlsButtonRef = useRef<HTMLButtonElement>(null);
  const { openControls, onControlsOpened } = props;
  useEffect(() => {
    if (!openControls) return;
    setControlsOpen(true);
    onControlsOpened();
  }, [openControls, onControlsOpened]);

  const probes = Object.values(state.probes);

  return (
    <div className="mx-auto flex w-full max-w-[1220px] flex-col gap-6">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="max-w-[64ch]">
          <h1 className="text-3xl font-extrabold tracking-tight">Platform health</h1>
          <p className="mt-2 text-base leading-relaxed text-muted-foreground">
            The desk checks itself too. If the system it watches goes down, this page must still work.
          </p>
        </div>
        <div className="flex items-center gap-3 text-[13px] text-muted-foreground">
          <span>
            {mode === "mock" ? "Mock data. " : ""}Overall: <b className="text-foreground">{status.overall ? humanize(status.overall) : "UNKNOWN"}</b>,
            checked {formatBstTime(state.lastCheckedAt)}
          </span>
          <Button
            variant="outline"
            size="icon-lg"
            className="size-11"
            aria-label="Check again"
            disabled={state.loading}
            onClick={() => { refresh(); props.onStateChanged(); }}
          >
            <RefreshCw className={state.loading ? "animate-spin motion-reduce:animate-none" : undefined} aria-hidden />
          </Button>
        </div>
      </header>

      {mode === "mock" ? (
        <p className="rounded-xl bg-hold px-4 py-3 text-sm text-hold-foreground ring-1 ring-hold-border">
          You are in Mock mode. These values come from fixture data, not a running system.
        </p>
      ) : null}

      <EmergencyControlsCard ref={controlsButtonRef} killSwitch={killSwitch} deadman={deadman} onOpenControls={() => setControlsOpen(true)} />

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <ProbesCard probes={probes} />
        <RequiredAlertsCard status={status} />
      </div>
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <WorkerQueueCard queue={status.queue} />
        <PlatformSloCard status={status} />
      </div>

      <ControlsDialog
        open={controlsOpen}
        onOpenChange={(open) => {
          setControlsOpen(open);
          if (!open) controlsButtonRef.current?.focus();
        }}
        title="Kill switch controls"
        description="Turning it on drops every incident to L0 at once. Changing it needs a signed-in human in live mode."
      >
        <AutonomyControls
          client={client}
          mode={mode}
          incident={null}
          killSwitch={killSwitch}
          platformHealth={health}
          onStateChanged={() => { refresh(); props.onStateChanged(); }}
        />
      </ControlsDialog>
    </div>
  );
}
