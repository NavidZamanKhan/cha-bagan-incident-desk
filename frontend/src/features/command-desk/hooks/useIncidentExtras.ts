import { useEffect, useState } from "react";
import type { DataSourceMode, DeskApiClient, ErrorBody, EventEnvelope, IncidentView, SliEvaluation, TrajectoryStep } from "@/api/index.ts";
import { validateSliEvaluation } from "@/api/index.ts";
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

/**
 * The live backend keeps the measured SLI in the incident history ("observe" event), not in the view.
 * If the view has no sli_summary, read it from there so section 1 shows the real numbers.
 */
export function useIncidentWithSli(client: DeskApiClient, incident: IncidentView | null): IncidentView | null {
  const needsSli = incident != null && incident.sli_summary == null;
  const result = useLoad<SliEvaluation | null>(
    async (signal) => {
      if (!incident || !needsSli) return null;
      const { items } = await client.getHistory(incident.incident_id, { signal });
      const observe = [...items].reverse().find((e) => e.payload?.stage === "observe" && e.event_type === "indicator_computed");
      const raw = (observe?.payload?.summary as Record<string, unknown> | undefined)?.sli;
      return raw ? validateSliEvaluation(raw, "history.observe.sli") : null;
    },
    null,
    [client, incident?.incident_id, incident?.version, needsSli],
  );
  if (!incident || !needsSli || !result.data) return incident;
  return { ...incident, sli_summary: result.data, budget: incident.budget ?? result.data.budget ?? null };
}
