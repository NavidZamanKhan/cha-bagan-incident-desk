import { useCallback, useEffect, useRef, useState } from "react";
import type { DeskApiClient, ErrorBody, PlatformHealth, ReadyzResponse } from "@/api/index.ts";
import { normalizeApiError } from "@/state/deskStore.ts";

const POLL_MS = 10_000;

interface PlatformStatusState {
  platform: PlatformHealth | null;
  readyz: ReadyzResponse | null;
  error: ErrorBody | null;
  loading: boolean;
  checkedAt: string | null;
}

/** Polls /api/v1/platform and /readyz every 10 s. Old values are cleared on failure, never kept as "healthy". */
export function usePlatformStatus(client: DeskApiClient) {
  const [state, setState] = useState<PlatformStatusState>({ platform: null, readyz: null, error: null, loading: true, checkedAt: null });
  const controllerRef = useRef<AbortController | null>(null);

  const refresh = useCallback(async () => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setState((s) => ({ ...s, loading: true }));

    const [platform, readyz] = await Promise.allSettled([
      client.getPlatformHealth({ signal: controller.signal }),
      client.getReadyz({ signal: controller.signal }),
    ]);
    if (controller.signal.aborted) return;
    setState({
      platform: platform.status === "fulfilled" ? platform.value : null,
      readyz: readyz.status === "fulfilled" ? readyz.value : null,
      error: platform.status === "rejected" ? normalizeApiError(platform.reason) : null,
      loading: false,
      checkedAt: new Date().toISOString(),
    });
  }, [client]);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => {
      clearInterval(timer);
      controllerRef.current?.abort();
    };
  }, [refresh]);

  return { ...state, refresh };
}
