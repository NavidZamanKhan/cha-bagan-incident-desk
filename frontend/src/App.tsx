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
import type { NavSection } from "./components/Layout.tsx";
import { AppShell } from "./features/shell/AppShell.tsx";
import { pathForSection, sectionFromPath } from "./features/shell/routes.ts";
import { PlatformPage } from "./features/platform/PlatformPage.tsx";
import { StateMessage } from "./features/command-desk/components/shared/StateMessage.tsx";
import { ArchitecturePage } from "./features/architecture/ArchitecturePage.tsx";
import { SessionPanel } from "./features/session/SessionPanel.tsx";
import { SignInDialog } from "./features/session/SignInDialog.tsx";
import { getBearerToken, restoreSession, signOut, type SessionActor } from "./api/session.ts";
import { CommandDeskPage } from "./features/command-desk/CommandDeskPage.tsx";
import { RunScenarioPage } from "./features/scenarios/RunScenarioPage.tsx";
import { normalizeApiError } from "./state/deskStore.ts";

const ReviewLearningPage = lazy(async () => ({ default: (await import("./features/review/ReviewPage.tsx")).ReviewPage }));

export default function App() {
  const [activeSection, setActiveSection] = useState<NavSection>(() => sectionFromPath(window.location.pathname));

  // Keep the address bar in step with the page (refresh, back/forward and shared links work).
  useEffect(() => {
    const path = pathForSection(activeSection);
    if (window.location.pathname !== path) window.history.pushState(null, "", path);
  }, [activeSection]);
  useEffect(() => {
    const onPop = () => setActiveSection(sectionFromPath(window.location.pathname));
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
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
  const [sessionActor, setSessionActor] = useState<SessionActor | null>(null);
  const [signInOpen, setSignInOpen] = useState(false);
  const apiBaseUrl = import.meta.env.VITE_API_BASE_URL ?? "";

  const activeRequestRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef<number>(0);

  // Live mode: if a demo role cookie is still valid, show who is signed in after a reload.
  useEffect(() => {
    if (dataMode !== "live") return;
    let cancelled = false;
    void restoreSession(apiBaseUrl).then((actor) => {
      if (!cancelled && actor) setSessionActor(actor);
    });
    return () => { cancelled = true; };
  }, [dataMode, apiBaseUrl]);

  const client = useMemo(
    () =>
      createDeskApiClient(dataMode, {
        baseUrl: apiBaseUrl,
        getAuthToken: getBearerToken,
      }, { includeGenerated: true }),
    [dataMode, apiBaseUrl],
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

  const handleControlsOpened = useCallback(() => setFocusControls(false), []);

  const handleReviewSelectIncident = useCallback((incidentId: string) => {
    setSelectedIncidentId(incidentId);
  }, []);

  const isMock = dataMode === "mock";
  return (
    <AppShell
      activeSection={activeSection}
      onSelectSection={setActiveSection}
      mode={dataMode}
      onModeChange={handleModeSwitch}
      killSwitch={killSwitch}
      onManageKillSwitch={handleManageKillSwitch}
      session={
        <SessionPanel
          mode={dataMode}
          actor={sessionActor}
          onSignIn={() => setSignInOpen(true)}
          onSignOut={() => {
            void signOut(apiBaseUrl).finally(() => {
              setSessionActor(null);
              void loadBootstrapState();
            });
          }}
        />
      }
    >
      <SignInDialog
        open={signInOpen}
        onOpenChange={setSignInOpen}
        baseUrl={apiBaseUrl}
        onSignedIn={(actor) => {
          setSessionActor(actor);
          void loadBootstrapState();
        }}
      />

      {!isMock && health && !health.durable_store ? (
        <p className="mx-auto mb-4 max-w-[1220px] rounded-xl bg-hold px-4 py-3 text-sm text-hold-foreground ring-1 ring-hold-border">
          The backend keeps data in memory only (telemetry: {health.telemetry_mode}). History is lost if it restarts.
        </p>
      ) : null}

      {!loading && apiError ? (
        <StateMessage
          kind="error"
          title={apiError.message}
          description={apiError.detail}
          onRetry={() => void loadBootstrapState()}
          className="mx-auto mb-4 max-w-[1220px]"
        />
      ) : null}

      {activeSection === "desk" ? (
        <CommandDeskPage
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

      {activeSection === "architecture" ? (
        <ArchitecturePage key={dataMode} client={client} mode={dataMode} />
      ) : null}

      {activeSection === "scenarios" ? (
        <RunScenarioPage
          key={dataMode}
          client={client}
          mode={dataMode}
          onOpenIncident={handleOpenIncident}
        />
      ) : null}

      {activeSection === "review" ? (
        <>
          {reviewListLoading ? <StateMessage kind="loading" title="Loading incidents…" className="mx-auto mb-4 max-w-[1220px]" /> : null}
          {reviewListError ? (
            <StateMessage kind="error" title={reviewListError.message} description={reviewListError.detail} onRetry={() => setReviewRefresh((n) => n + 1)} className="mx-auto mb-4 max-w-[1220px]" />
          ) : null}
          <Suspense fallback={<StateMessage kind="loading" title="Opening review…" className="mx-auto max-w-[1220px]" />}>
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
        <PlatformPage
          key={dataMode}
          client={client}
          mode={dataMode}
          health={health}
          killSwitch={killSwitch}
          openControls={focusControls}
          onControlsOpened={handleControlsOpened}
          onStateChanged={() => void loadBootstrapState()}
        />
      ) : null}
    </AppShell>
  );
}
