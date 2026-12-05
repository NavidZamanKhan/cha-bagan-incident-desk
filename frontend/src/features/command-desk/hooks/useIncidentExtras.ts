import { useEffect, useState } from "react";
import type { DataSourceMode, DeskApiClient, ErrorBody, EventEnvelope, TrajectoryStep } from "@/api/index.ts";
import { normalizeApiError } from "@/state/deskStore.ts";
import { parsePipelineSnapshot, type PipelineSnapshot } from "@/state/triageViewModel.ts";

interface Loadable<T> {
  data: T;
  loading: boolean;
  error: ErrorBody | null;
}

/**
 * Small loader used by the three hooks below. Re-runs when `deps` change,
 * cancels the old request, and never keeps stale data from another incident.
 */
function useLoad<T>(load: (signal: AbortSignal) => Promise<T>, empty: T, deps: unknown[]): Loadable<T> {
  const [state, setState] = useState<Loadable<T>>({ data: empty, loading: true, error: null });

  useEffect(() => {
    const controller = new AbortController();
    setState({ data: empty, loading: true, error: null });
    load(controller.signal)
      .then((data) => !controller.signal.aborted && setState({ data, loading: false, error: null }))
      .catch((err: unknown) => {
        if (!controller.signal.aborted) setState({ data: empty, loading: false, error: normalizeApiError(err) });
      });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  return state;
}

/** Newest history events first. */
export function useIncidentHistory(client: DeskApiClient, incidentId: string, version: number, limit = 5) {
  return useLoad<EventEnvelope[]>(
    async (signal) => {
      const { items } = await client.getHistory(incidentId, { signal });
      return [...items].sort((a, b) => b.occurred_at.localeCompare(a.occurred_at)).slice(0, limit);
    },
    [],
    [client, incidentId, version, limit],
  );
}

/** Recorded agent steps, in order. */
export function useTrajectory(client: DeskApiClient, incidentId: string, version: number) {
  return useLoad<TrajectoryStep[]>(
    async (signal) => {
      const { items } = await client.getTrajectory(incidentId, { signal });
      return [...items].sort((a, b) => a.step_index - b.step_index);
    },
    [],
    [client, incidentId, version],
  );
}

/** Live mode only: the run's real pipeline stages. Mock fixtures have no runs, so this stays null. */
export function usePipeline(client: DeskApiClient, mode: DataSourceMode, runId: string | null) {
  const result = useLoad<PipelineSnapshot | null>(
    async (signal) => {
      if (mode !== "live" || !runId) return null;
      const run = await client.getRun(runId, { signal });
      return parsePipelineSnapshot(run.pipeline);
    },
    null,
    [client, mode, runId],
  );
  return result.error ? null : result.data;
}
