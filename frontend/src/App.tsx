import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  createDeskApiClient,
  resolveDefaultApiMode,
  type DataSourceMode,
  type ErrorBody,
  type KillSwitchState,
  type PlatformHealth,
} from "./api/index.ts";
import { Layout, type NavSection } from "./components/Layout.tsx";
import {
  DegradedBadge,
  EmptyState,
  ErrorBanner,
  LoadingState,
} from "./components/StatusStates.tsx";
import { IncidentDeskPage } from "./pages/IncidentDeskPage.tsx";
import { ScenariosPage } from "./pages/ScenariosPage.tsx";

interface SectionMeta {
  title: string;
  subtitle: string;
  emptyTitle: string;
  emptyDescription: string;
}

const SECTION_META: Record<NavSection, SectionMeta> = {
  desk: {
    title: "Incident Command Desk",
    subtitle: "Backend-driven incident triage, SLI burn, attribution, guardrails, and approvals.",
    emptyTitle: "Incident Command Desk",
    emptyDescription: "Live and mock incident queue and active overview.",
  },
  scenarios: {
    title: "Scenarios & Replay",
    subtitle: "Launch approved fixture scenarios (A–R) and monitor replay run status.",
    emptyTitle: "Scenarios & Replay",
    emptyDescription: "Scenario catalog and POST /api/v1/runs replay controls.",
  },
  review: {
    title: "Evaluation & Post-Incident Review",
    subtitle: "Calibration metrics, correction precedents, audit timeline, and PIR export.",
    emptyTitle: "Evaluation and PIR views pending",
    emptyDescription:
      "Audit history, calibration counts, and PIR rendering will be wired in Step F8.",
  },
  platform: {
    title: "Platform Health",
    subtitle: "API readiness, telemetry freshness, worker queue, and dead-man alert state.",
    emptyTitle: "Detailed Platform Health page pending",
    emptyDescription:
      "Live/mock probes are active via Step F2; full worker/alert dashboard will be wired in Step F8.",
  },
};

export default function App() {
  const [activeSection, setActiveSection] = useState<NavSection>("desk");
  const [dataMode, setDataMode] = useState<DataSourceMode>(() =>
    resolveDefaultApiMode(import.meta.env.VITE_API_MODE),
  );
  const [selectedIncidentId, setSelectedIncidentId] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [health, setHealth] = useState<PlatformHealth | null>(null);
  const [killSwitch, setKillSwitch] = useState<KillSwitchState | null>(null);
  const [apiError, setApiError] = useState<ErrorBody | null>(null);

  const activeRequestRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef<number>(0);

  const client = useMemo(
    () =>
      createDeskApiClient(dataMode, {
        baseUrl: import.meta.env.VITE_API_BASE_URL ?? "",
      }),
    [dataMode],
  );

  const loadBootstrapState = useCallback(async () => {
    // Cancel any in-flight request and clear stale platform data before probing the active mode.
    activeRequestRef.current?.abort();
    const controller = new AbortController();
    activeRequestRef.current = controller;
    const seq = ++requestSeqRef.current;

    setLoading(true);
    setHealth(null);
    setKillSwitch(null);
    setApiError(null);

    try {
      const [platformHealth, killState] = await Promise.all([
        client.getPlatformHealth({ signal: controller.signal }),
        client.getKillSwitch({ signal: controller.signal }),
      ]);
      if (controller.signal.aborted || seq !== requestSeqRef.current) {
        return;
      }
      setHealth(platformHealth);
      setKillSwitch(killState);
    } catch (err: unknown) {
      if (controller.signal.aborted || seq !== requestSeqRef.current) {
        return;
      }
      if (err instanceof ApiError) {
        if (err.aborted) return;
        // Never auto-switch from live to mock on backend failure; surface exact error cleanly.
        setApiError(err.toErrorBody());
      } else {
        setApiError({
          error: "UNEXPECTED_ERROR",
          message: "Failed to query API client.",
          detail: err instanceof Error ? err.message : String(err),
        });
      }
    } finally {
      if (seq === requestSeqRef.current && !controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [client]);

  useEffect(() => {
    void loadBootstrapState();
    return () => {
      activeRequestRef.current?.abort();
    };
  }, [loadBootstrapState]);

  const handleModeSwitch = (nextMode: DataSourceMode) => {
    if (nextMode === dataMode) return;
    // Explicitly cancel outstanding requests and clear stale state immediately on mode switch.
    activeRequestRef.current?.abort();
    requestSeqRef.current += 1;
    setSelectedIncidentId(null);
    setHealth(null);
    setKillSwitch(null);
    setApiError(null);
    setLoading(true);
    setDataMode(nextMode);
  };

  const handleOpenIncident = useCallback((incidentId: string) => {
    setSelectedIncidentId(incidentId);
    setActiveSection("desk");
  }, []);

  const handleNavigateScenarios = useCallback(() => {
    setActiveSection("scenarios");
  }, []);

  const meta = SECTION_META[activeSection];
  const isMock = dataMode === "mock";
  const isPlaceholderSection = activeSection === "review" || activeSection === "platform";

  return (
    <Layout
      activeSection={activeSection}
      onSelectSection={setActiveSection}
      actorLabel={isMock ? "Session: Mock Operator" : "Session: Backend Auth"}
      dataModeLabel={isMock ? "MOCK MODE" : "LIVE API"}
      autonomyLevel={killSwitch?.kill_enabled ? "L0" : health ? "L1" : "L0"}
      killSwitchBanner={
        killSwitch?.kill_enabled ? (
          <span>
            <strong>GLOBAL KILL SWITCH ACTIVE (L0):</strong> Automated proposals and writes are
            halted (version {killSwitch.version}).
          </span>
        ) : undefined
      }
    >
      <div className="page-header">
        <div>
          <h1 className="page-title">{meta.title}</h1>
          <p className="page-subtitle">{meta.subtitle}</p>
        </div>

        <div className="topbar-meta" role="group" aria-label="Data source mode">
          <button
            type="button"
            className="btn-secondary"
            aria-pressed={isMock}
            onClick={() => handleModeSwitch("mock")}
          >
            Mock Fixtures
          </button>
          <button
            type="button"
            className="btn-secondary"
            aria-pressed={!isMock}
            onClick={() => handleModeSwitch("live")}
          >
            Live API
          </button>
        </div>
      </div>

      {isMock ? (
        <DegradedBadge
          status="MOCK MODE"
          reason="Serving approved contract fixtures from docs/contracts/mocks/. Live backend is not queried."
        />
      ) : null}

      {!isMock && health && !health.durable_store ? (
        <DegradedBadge
          status="Non-Durable Backend Mode"
          reason={`Connected to live API (${health.store_mode ?? health.telemetry_mode}); PostgreSQL durability inactive.`}
        />
      ) : null}

      {!loading && apiError && isPlaceholderSection ? (
        <ErrorBanner
          error={apiError.error}
          message={apiError.message}
          detail={apiError.detail}
          onRetry={() => void loadBootstrapState()}
        />
      ) : null}

      {activeSection === "desk" ? (
        <IncidentDeskPage
          client={client}
          mode={dataMode}
          selectedIncidentId={selectedIncidentId}
          onSelectIncident={setSelectedIncidentId}
          onNavigateScenarios={handleNavigateScenarios}
          killSwitch={killSwitch}
          platformHealth={health}
          onControlStateChanged={() => void loadBootstrapState()}
        />
      ) : null}

      {activeSection === "scenarios" ? (
        <ScenariosPage
          client={client}
          mode={dataMode}
          onOpenIncident={handleOpenIncident}
        />
      ) : null}

      {isPlaceholderSection && loading ? (
        <LoadingState label={`Connecting to ${isMock ? "MOCK MODE" : "LIVE API"}...`} />
      ) : null}

      {isPlaceholderSection && !loading && !apiError ? (
        <EmptyState
          title={meta.emptyTitle}
          description={`${meta.emptyDescription} (Mode: ${isMock ? "MOCK MODE" : "LIVE API"}, platform status: ${health?.status ?? "unknown"}).`}
        />
      ) : null}
    </Layout>
  );
}
