import { useState } from "react";
import { Layout, type NavSection } from "./components/Layout.tsx";
import { DegradedBadge, EmptyState } from "./components/StatusStates.tsx";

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
    emptyTitle: "No active incident loaded",
    emptyDescription:
      "Frontend shell initialized (Step F1). Typed API client and mock/live incident feeds will be wired in Step F2.",
  },
  scenarios: {
    title: "Scenarios & Replay",
    subtitle: "Launch approved fixture scenarios (A–R) and monitor replay run status.",
    emptyTitle: "Scenario catalog not connected",
    emptyDescription:
      "Scenario selection and POST /api/v1/runs replay controls will be connected in Step F2/F3.",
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
    emptyTitle: "Platform health probe not connected",
    emptyDescription:
      "Live /livez, /readyz, and GET /api/v1/platform polling will be wired in Step F2/F8.",
  },
};

export default function App() {
  const [activeSection, setActiveSection] = useState<NavSection>("desk");
  const meta = SECTION_META[activeSection];

  return (
    <Layout
      activeSection={activeSection}
      onSelectSection={setActiveSection}
      actorLabel="Session: Not connected"
      dataModeLabel="Mode: UI Shell (F1)"
      autonomyLevel="L0"
    >
      <div className="page-header">
        <div>
          <h1 className="page-title">{meta.title}</h1>
          <p className="page-subtitle">{meta.subtitle}</p>
        </div>
      </div>

      <DegradedBadge
        status="UI Shell Only"
        reason="Awaiting Step F2 typed API client and contract-approved mock/live payloads."
      />

      <EmptyState title={meta.emptyTitle} description={meta.emptyDescription} />
    </Layout>
  );
}
