import { useEffect, useState } from "react";
import type { DataSourceMode, DeskApiClient, ErrorBody, EventEnvelope } from "@/api/index.ts";
import type { ReviewLearningState } from "@/state/f78Contracts.ts";
import { normalizeApiError } from "@/state/deskStore.ts";
import { ReviewLearningController, createInitialReviewLearningState, sortAuditEvents } from "@/state/reviewHealthStore.ts";

/** Report + calibration, loaded by the existing tested controller. */
export function useReviewLearning(client: DeskApiClient, mode: DataSourceMode, incidentId: string | null) {
  const [state, setState] = useState<ReviewLearningState>(() => createInitialReviewLearningState());

  useEffect(() => {
    const controller = new ReviewLearningController(client, mode, incidentId);
    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());
    void controller.loadAll(incidentId ?? undefined);
    return () => {
      unsubscribe();
      controller.dispose();
    };
  }, [client, mode, incidentId]);

  return state;
}

/** Full audit history for one incident, oldest first. Needs sign-in in live mode. */
export function useAuditEvents(client: DeskApiClient, incidentId: string | null) {
  const [state, setState] = useState<{ events: EventEnvelope[]; loading: boolean; error: ErrorBody | null }>({
    events: [], loading: false, error: null,
  });

  useEffect(() => {
    if (!incidentId) {
      setState({ events: [], loading: false, error: null });
      return;
    }
    const controller = new AbortController();
    setState({ events: [], loading: true, error: null });
    client
      .getHistory(incidentId, { signal: controller.signal })
      .then(({ items }) => !controller.signal.aborted && setState({ events: sortAuditEvents(items), loading: false, error: null }))
      .catch((err: unknown) => !controller.signal.aborted && setState({ events: [], loading: false, error: normalizeApiError(err) }));
    return () => controller.abort();
  }, [client, incidentId]);

  return state;
}
