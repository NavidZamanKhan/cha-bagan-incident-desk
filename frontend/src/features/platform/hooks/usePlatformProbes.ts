import { useCallback, useEffect, useRef, useState } from "react";
import type { DataSourceMode, DeskApiClient, KillSwitchState, PlatformHealth } from "@/api/index.ts";
import {
  PlatformHealthController,
  createInitialPlatformProbeState,
  type PlatformHealthControllerState,
} from "@/state/reviewHealthStore.ts";

/** Liveness, readiness, health and kill-switch probes, run by the existing tested controller. */
export function usePlatformProbes(
  client: DeskApiClient,
  mode: DataSourceMode,
  seed: { health: PlatformHealth | null; killSwitch: KillSwitchState | null },
) {
  const controllerRef = useRef<PlatformHealthController | null>(null);
  const [state, setState] = useState<PlatformHealthControllerState>(() => createInitialPlatformProbeState(seed));

  useEffect(() => {
    const controller = new PlatformHealthController(client, mode, seed);
    controllerRef.current = controller;
    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());
    void controller.refreshProbes();
    return () => {
      unsubscribe();
      controller.dispose();
      if (controllerRef.current === controller) controllerRef.current = null;
    };
    // seed is only the first value; later updates come from the probes themselves.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, mode]);

  const refresh = useCallback(() => void controllerRef.current?.refreshProbes(), []);
  return { state, refresh };
}
