/**
 * Mock data exported from the REAL backend pipeline by tools/export_mock_scenarios.py
 * (signals_real profile, in-memory store). Nothing here is typed by hand.
 *
 * The live IncidentView keeps the measured SLI in its history (the "observe" event),
 * not inside the view, so we attach it as sli_summary for the mock desk.
 */
import genA from "../../../docs/contracts/mocks/generated/scenario-A.json" with { type: "json" };
import genB from "../../../docs/contracts/mocks/generated/scenario-B.json" with { type: "json" };
import genC from "../../../docs/contracts/mocks/generated/scenario-C.json" with { type: "json" };
import genD from "../../../docs/contracts/mocks/generated/scenario-D.json" with { type: "json" };
import genE from "../../../docs/contracts/mocks/generated/scenario-E.json" with { type: "json" };
import genF from "../../../docs/contracts/mocks/generated/scenario-F.json" with { type: "json" };
import genG from "../../../docs/contracts/mocks/generated/scenario-G.json" with { type: "json" };
import genH from "../../../docs/contracts/mocks/generated/scenario-H.json" with { type: "json" };

import type { EventEnvelope, IncidentView, RunResponse, SliEvaluation } from "./types.ts";
import { validateIncidentView, validateSliEvaluation } from "./validators.ts";

export interface GeneratedScenario {
  id: string;
  title: string;
  datasetRef: string;
  run: RunResponse;
  incident: IncidentView | null;
  sli: SliEvaluation | null;
  history: EventEnvelope[];
}

interface RawExport {
  scenario: { id: string; title?: string | null; dataset_ref: string };
  run: unknown;
  incident: unknown;
  sli: unknown;
  history: unknown[];
}

function load(raw: RawExport): GeneratedScenario {
  const id = raw.scenario.id;
  const sli = raw.sli ? validateSliEvaluation(raw.sli, `generated_${id}.sli`) : null;
  const incident = raw.incident
    ? validateIncidentView(
        { ...(raw.incident as Record<string, unknown>), sli_summary: sli },
        `generated_${id}.incident`,
      )
    : null;
  return {
    id,
    title: raw.scenario.title ?? `Scenario ${id}`,
    datasetRef: raw.scenario.dataset_ref,
    run: raw.run as RunResponse,
    incident,
    sli,
    history: raw.history as EventEnvelope[],
  };
}

export const GENERATED_SCENARIOS: readonly GeneratedScenario[] = [
  genA, genB, genC, genD, genE, genF, genG, genH,
].map((raw) => load(raw as unknown as RawExport));
