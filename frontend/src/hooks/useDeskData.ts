/**
 * React hooks wiring pure Step F3 controllers (ScenarioLauncherController, IncidentDeskController)
 * to component lifecycles with clean unmount disposal and mode/client switching.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { DataSourceMode, DeskApiClient } from "../api/index.ts";
import {
  IncidentDeskController,
  ScenarioLauncherController,
  createInitialDeskState,
  createInitialScenarioState,
  filterIncidents,
  sortIncidents,
} from "../state/deskStore.ts";
import type {
  IncidentDeskState,
  IncidentFilters,
  LaunchScenarioInput,
  ScenarioLauncherState,
  UseIncidentDeskResult,
  UseScenarioLauncherResult,
} from "../state/f3Contracts.ts";

export function useScenarioLauncher(
  client: DeskApiClient,
  mode: DataSourceMode,
): UseScenarioLauncherResult {
  const controllerRef = useRef<ScenarioLauncherController | null>(null);
  const lastClientRef = useRef<DeskApiClient>(client);
  const lastModeRef = useRef<DataSourceMode>(mode);

  if (controllerRef.current === null || controllerRef.current.isDisposed()) {
    controllerRef.current = new ScenarioLauncherController(client, mode);
    lastClientRef.current = client;
    lastModeRef.current = mode;
  }

  const [state, setState] = useState<ScenarioLauncherState>(() =>
    controllerRef.current ? controllerRef.current.getState() : createInitialScenarioState(),
  );

  useEffect(() => {
    let controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      controller = new ScenarioLauncherController(client, mode);
      controllerRef.current = controller;
      lastClientRef.current = client;
      lastModeRef.current = mode;
    }

    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());

    return () => {
      unsubscribe();
      controller.dispose();
    };
    // Mount/unmount lifecycle only; client/mode updates handled in the dedicated effect below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      return;
    }
    if (lastClientRef.current !== client || lastModeRef.current !== mode) {
      lastClientRef.current = client;
      lastModeRef.current = mode;
      controller.setClient(client, mode);
    }
    void controller.loadCatalog();
  }, [client, mode]);

  const reloadCatalog = useCallback(async () => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      await controller.loadCatalog();
    }
  }, []);

  const launchScenario = useCallback(async (input: LaunchScenarioInput) => {
    const controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      return null;
    }
    return controller.launchScenario(input);
  }, []);

  const retryLastLaunch = useCallback(async () => {
    const controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      return null;
    }
    return controller.retryLastLaunch();
  }, []);

  const refreshActiveRun = useCallback(async () => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      await controller.refreshActiveRun();
    }
  }, []);

  return {
    state,
    reloadCatalog,
    launchScenario,
    retryLastLaunch,
    refreshActiveRun,
  };
}

export function useIncidentDesk(
  client: DeskApiClient,
  mode: DataSourceMode,
  selectedIncidentId: string | null,
  onSelectIncident: (incidentId: string | null) => void,
): UseIncidentDeskResult {
  const controllerRef = useRef<IncidentDeskController | null>(null);
  const lastClientRef = useRef<DeskApiClient>(client);
  const lastModeRef = useRef<DataSourceMode>(mode);
  const onSelectIncidentRef = useRef(onSelectIncident);
  onSelectIncidentRef.current = onSelectIncident;

  // Tracks a stale incident ID that belonged to the previous mode until parent clears it.
  const staleModeSelectionRef = useRef<string | null>(null);

  if (controllerRef.current === null || controllerRef.current.isDisposed()) {
    controllerRef.current = new IncidentDeskController(client, mode, {
      initialSelectedIncidentId: selectedIncidentId,
    });
    lastClientRef.current = client;
    lastModeRef.current = mode;
  }

  const [state, setState] = useState<IncidentDeskState>(() =>
    controllerRef.current
      ? controllerRef.current.getState()
      : createInitialDeskState(selectedIncidentId),
  );

  useEffect(() => {
    let controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      controller = new IncidentDeskController(client, mode, {
        initialSelectedIncidentId: selectedIncidentId,
      });
      controllerRef.current = controller;
      lastClientRef.current = client;
      lastModeRef.current = mode;
    }

    const unsubscribe = controller.subscribe(setState);
    setState(controller.getState());
    controller.startPolling();

    return () => {
      unsubscribe();
      controller.dispose();
    };
    // Mount/unmount lifecycle only; client/mode and selection updates handled below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      return;
    }
    const modeOrClientChanged =
      lastClientRef.current !== client || lastModeRef.current !== mode;

    if (modeOrClientChanged) {
      lastClientRef.current = client;
      lastModeRef.current = mode;
      controller.setClient(client, mode);
      controller.startPolling();
      if (selectedIncidentId !== null) {
        staleModeSelectionRef.current = selectedIncidentId;
        onSelectIncidentRef.current(null);
      } else {
        staleModeSelectionRef.current = null;
      }
    }

    void controller.loadIncidents();
    // Intentionally excludes selectedIncidentId to avoid re-fetching the entire list on every selection click.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, mode]);

  useEffect(() => {
    const controller = controllerRef.current;
    if (controller === null || controller.isDisposed()) {
      return;
    }
    if (selectedIncidentId === null) {
      staleModeSelectionRef.current = null;
      void controller.selectIncident(null);
      return;
    }
    if (
      staleModeSelectionRef.current !== null &&
      selectedIncidentId === staleModeSelectionRef.current
    ) {
      // Ignore stale selection ID from a previous mode while waiting for parent reset.
      return;
    }
    staleModeSelectionRef.current = null;
    void controller.selectIncident(selectedIncidentId);
  }, [selectedIncidentId, client, mode]);

  useEffect(() => {
    if (
      selectedIncidentId === null &&
      !state.loadingList &&
      state.listError === null &&
      state.incidents.length > 0
    ) {
      const firstId = state.incidents[0]?.incident_id ?? null;
      if (firstId !== null) {
        onSelectIncidentRef.current(firstId);
      }
    }
  }, [selectedIncidentId, state.loadingList, state.listError, state.incidents]);

  const filteredIncidents = useMemo(
    () => sortIncidents(filterIncidents(state.incidents, state.filters)),
    [state.incidents, state.filters],
  );

  const setFilters = useCallback((patch: Partial<IncidentFilters>) => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      controller.setFilters(patch);
    }
  }, []);

  const resetFilters = useCallback(() => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      controller.resetFilters();
    }
  }, []);

  const refreshNow = useCallback(async () => {
    const controller = controllerRef.current;
    if (controller !== null && !controller.isDisposed()) {
      await controller.refreshNow();
    }
  }, []);

  return {
    state,
    filteredIncidents,
    setFilters,
    resetFilters,
    refreshNow,
  };
}
