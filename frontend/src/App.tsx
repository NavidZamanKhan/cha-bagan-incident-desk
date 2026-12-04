import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  createDeskApiClient,
  resolveDefaultApiMode,
  type DataSourceMode,
  type ErrorBody,
  type IncidentView,
  type KillSwitchState,
  type PlatformHealth,
} from "./api/index.ts";
import { AutonomyControls } from "./components/AutonomyControls.tsx";
import { Layout, type NavSection } from "./components/Layout.tsx";
import {
  DegradedBadge,
  ErrorBanner,
  LoadingState,
} from "./components/StatusStates.tsx";
import { IncidentDeskPage } from "./pages/IncidentDeskPage.tsx";
import { ScenariosPage } from "./pages/ScenariosPage.tsx";
import { normalizeApiError } from "./state/deskStore.ts";

const PlatformHealthPage = lazy(async () => ({ default: (await import("./pages/PlatformHealthPage.tsx")).PlatformHealthPage }));
const ReviewLearningPage = lazy(async () => ({ default: (await import("./pages/ReviewLearningPage.tsx")).ReviewLearningPage }));

const SECTION_META: Record<NavSection, { title: string; subtitle: string }> = {
  desk: { title: "Incident Command Desk", subtitle: "Triage incidents and review the next safe action." },
  scenarios: { title: "Scenarios & Replay", subtitle: "Replay a fixture to inspect how the desk handles an incident or suppresses a page." },
  review: { title: "Review & Learning", subtitle: "Inspect incident history, post-incident reports, and calibration." },
  platform: { title: "Platform Health", subtitle: "Check backend readiness, worker health, and global safety controls." },
};

export default function App() {
  const [activeSection, setActiveSection] = useState<NavSection>("desk");
  const [dataMode, setDataMode] = useState<DataSourceMode>(() =>
    resolveDefaultApiMode(import.meta.env.VITE_API_MODE),
  );
  const [selectedIncidentId, setSelectedIncidentId] = useState<string | null>(null);
  const [focusIncidentId, setFocusIncidentId] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [health, setHealth] = useState<PlatformHealth | null>(null);
  const [killSwitch, setKillSwitch] = useState<KillSwitchState | null>(null);
  const [apiError, setApiError] = useState<ErrorBody | null>(null);
  const [knownIncidents, setKnownIncidents] = useState<readonly IncidentView[]>([]);
  const [reviewListLoading, setReviewListLoading] = useState(false);
  const [reviewListError, setReviewListError] = useState<ErrorBody | null>(null);
  const [reviewRefresh, setReviewRefresh] = useState(0);
  const [focusControls, setFocusControls] = useState(false);
  const controlsHeadingRef = useRef<HTMLDivElement>(null);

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

    const [platform, safety] = await Promise.allSettled([
      client.getPlatformHealth({ signal: controller.signal }),
      client.getKillSwitch({ signal: controller.signal }),
    ]);
    if (controller.signal.aborted || seq !== requestSeqRef.current) return;
    if (platform.status === "fulfilled") setHealth(platform.value);
    if (safety.status === "fulfilled") setKillSwitch(safety.value);
    const error = safety.status === "rejected" ? safety.reason
      : platform.status === "rejected" ? platform.reason : null;
    if (error) setApiError(normalizeApiError(error));
    setLoading(false);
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
    setFocusIncidentId(null);
    setKnownIncidents([]);
    setHealth(null);
    setKillSwitch(null);
    setApiError(null);
    setLoading(true);
    setDataMode(nextMode);
  };

  const handleOpenIncident = useCallback((incidentId: string) => {
    setSelectedIncidentId(incidentId);
    setFocusIncidentId(incidentId);
    setActiveSection("desk");
  }, []);

  const handleNavigateScenarios = useCallback(() => {
    setActiveSection("scenarios");
  }, []);

  const handleNavigateSection = useCallback((section: "review" | "platform") => {
    setActiveSection(section);
  }, []);

  useEffect(() => {
    if (activeSection !== "review") return;
    const controller = new AbortController();
    setReviewListLoading(true);
    setReviewListError(null);
    void client.listIncidents({ signal: controller.signal }).then(({ items }) => {
      if (!controller.signal.aborted) setKnownIncidents(items);
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setReviewListError(normalizeApiError(error));
    }).finally(() => {
      if (!controller.signal.aborted) setReviewListLoading(false);
    });
    return () => controller.abort();
  }, [activeSection, client, reviewRefresh]);

  const handleManageKillSwitch = useCallback(() => {
    setActiveSection("platform");
    setFocusControls(true);
  }, []);

  useEffect(() => {
    if (activeSection === "platform" && focusControls) {
      controlsHeadingRef.current?.focus();
      setFocusControls(false);
    }
  }, [activeSection, focusControls]);

  const handleReviewSelectIncident = useCallback((incidentId: string) => {
    setSelectedIncidentId(incidentId);
  }, []);

  const meta = SECTION_META[activeSection];
  const isMock = dataMode === "mock";
  return (
    <Layout
      activeSection={activeSection}
      onSelectSection={setActiveSection}
      actorLabel={isMock ? "Mock operator" : "Backend authorization"}
      dataModeLabel={isMock ? "MOCK MODE" : "LIVE API"}
      killSwitchEnabled={killSwitch?.kill_enabled ?? null}
      onManageKillSwitch={handleManageKillSwitch}
      killSwitchBanner={
        killSwitch?.kill_enabled ? (
          <>
            <span>
              <strong>Global kill switch active (L0).</strong> Read-only investigation is available.
            </span>
            <button type="button" className="btn-secondary" onClick={handleManageKillSwitch}>
              View Kill Switch Controls
            </button>
          </>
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

      {!isMock && health && !health.durable_store ? (
        <DegradedBadge
          status="Non-durable backend"
          reason={`Telemetry source: ${health.telemetry_mode}. Incident history is held in memory.`}
        />
      ) : null}

      {!loading && apiError ? (
        <ErrorBanner
          error={apiError.error}
          message={apiError.message}
          detail={apiError.detail}
          onRetry={() => void loadBootstrapState()}
        />
      ) : null}

      {activeSection === "desk" ? (
        <IncidentDeskPage
          key={dataMode}
          client={client}
          mode={dataMode}
          selectedIncidentId={selectedIncidentId}
          focusIncidentId={focusIncidentId}
          onSelectIncident={setSelectedIncidentId}
          onNavigateScenarios={handleNavigateScenarios}
          killSwitch={killSwitch}
          platformHealth={health}
          onControlStateChanged={() => void loadBootstrapState()}
          onNavigateSection={handleNavigateSection}
        />
      ) : null}

      {activeSection === "scenarios" ? (
        <ScenariosPage
          key={dataMode}
          client={client}
          mode={dataMode}
          onOpenIncident={handleOpenIncident}
        />
      ) : null}

      {activeSection === "review" ? (
        <>
          {reviewListLoading ? <LoadingState label="Loading incidents for review..." /> : null}
          {reviewListError ? <ErrorBanner {...reviewListError} onRetry={() => setReviewRefresh((n) => n + 1)} /> : null}
          <Suspense fallback={<LoadingState label="Opening Review & Learning..." />}>
            <ReviewLearningPage
              key={`${dataMode}:${selectedIncidentId ?? "default"}`}
              client={client}
              mode={dataMode}
              incidents={knownIncidents}
              selectedIncidentId={selectedIncidentId}
              onSelectIncident={handleReviewSelectIncident}
            />
          </Suspense>
        </>
      ) : null}

      {activeSection === "platform" ? (
        <div className="f8-page">
          <div ref={controlsHeadingRef} tabIndex={-1}>
            <AutonomyControls
              key={dataMode}
              client={client}
              mode={dataMode}
              incident={null}
              killSwitch={killSwitch}
              platformHealth={health}
              onStateChanged={() => void loadBootstrapState()}
            />
          </div>
          <Suspense fallback={<LoadingState label="Opening Platform Health..." />}>
            <PlatformHealthPage
              key={`${dataMode}-${killSwitch?.version ?? "unknown"}`}
              client={client}
              mode={dataMode}
              health={health}
              killSwitch={killSwitch}
              onRefreshBootstrap={() => void loadBootstrapState()}
            />
          </Suspense>
        </div>
      ) : null}
    </Layout>
  );
}
