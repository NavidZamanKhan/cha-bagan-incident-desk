import type { CauseCandidate, IncidentView, PlannedAction, RecoveryPlan, SliTierEvaluation } from "@/api/index.ts";
import type { LifecycleStageKey, LifecycleStageStep, StageVisualStatus } from "@/state/f78Contracts.ts";
import { shortField } from "./format.ts";

/** Turns the backend incident into the plain story the page shows. Pure functions, easy to test. */

export function topCandidate(incident: IncidentView): CauseCandidate | null {
  return incident.attribution?.ranked_candidates.candidates[0] ?? null;
}

export interface ConfigChange {
  entity: string;
  field: string;
  previous: string | null;
  current: string | null;
  changeRef: string | null;
}

/** Every field the top candidate says changed. Falls back to the single-field shape. */
export function configChanges(candidate: CauseCandidate | null): ConfigChange[] {
  if (!candidate) return [];
  if (candidate.fields.length > 0) {
    return candidate.fields.map((f) => ({
      entity: f.entity,
      field: f.field,
      previous: f.previous,
      current: f.current,
      changeRef: f.change_ref,
    }));
  }
  if (!candidate.field) return [];
  return [{
    entity: candidate.entity,
    field: candidate.field,
    previous: candidate.previous ?? null,
    current: candidate.current ?? null,
    changeRef: candidate.change_ref ?? null,
  }];
}

/** One-sentence answer for the hero. Uses the cause only when the backend gave one. */
export function heroSentence(incident: IncidentView, fallback: string): string {
  const candidate = topCandidate(incident);
  const change = configChanges(candidate)[0];
  const service = incident.scope.service ?? "The service";
  if (candidate && change && change.previous != null && change.current != null) {
    return `${service} is failing because ${candidate.entity} changed ${shortField(change.field)} from ${change.previous} to ${change.current}.`;
  }
  return fallback;
}

export function errorRate(incident: IncidentView): number | null {
  const sli = incident.sli_summary;
  if (!sli || sli.bad == null || !sli.total) return null;
  return sli.bad / sli.total;
}

/** Tier with the highest short-window burn. */
export function worstTier(incident: IncidentView): SliTierEvaluation | null {
  let worst: SliTierEvaluation | null = null;
  for (const tier of incident.sli_summary?.tiers ?? []) {
    if (tier.burn_short == null) continue;
    if (!worst || (worst.burn_short ?? 0) < tier.burn_short) worst = tier;
  }
  return worst;
}

export function latestPlan(incident: IncidentView): RecoveryPlan | null {
  if (incident.plans.length === 0) return null;
  return [...incident.plans].sort((a, b) => b.version - a.version)[0];
}

/** The action whose safety checks matter most: the first one not cleared, else the first. */
export function focusAction(plan: RecoveryPlan | null): PlannedAction | null {
  if (!plan || plan.actions.length === 0) return null;
  return plan.actions.find((a) => a.guards && a.guards.effective_decision !== "pass")
    ?? plan.actions.find((a) => a.requires_approval)
    ?? plan.actions[0];
}

/* ---------- The 5 questions ---------- */

export type StepTone = "done" | "hold" | "failed" | "todo";

export interface StoryStep {
  id: "broken" | "cause" | "safe" | "worked" | "learned";
  question: string;
  status: string;
  tone: StepTone;
}

const QUESTION_STAGES: Record<StoryStep["id"], { question: string; stages: LifecycleStageKey[] }> = {
  broken: { question: "Is it really broken?", stages: ["collect", "observe"] },
  cause: { question: "What broke?", stages: ["correlate", "attribute"] },
  safe: { question: "Is the fix safe?", stages: ["decide"] },
  worked: { question: "Did it work?", stages: ["remediate", "verify"] },
  learned: { question: "What did we learn?", stages: ["learn"] },
};

function toneOf(statuses: StageVisualStatus[]): StepTone {
  if (statuses.length === 0) return "todo";
  if (statuses.some((s) => s === "failed")) return "failed";
  if (statuses.some((s) => s === "blocked")) return "hold";
  if (statuses.every((s) => s === "success")) return "done";
  return "todo";
}

/** Groups the backend's 8 lifecycle stages into the 5 questions. Status text comes from the backend. */
export function storySteps(stages: readonly LifecycleStageStep[]): StoryStep[] {
  return (Object.keys(QUESTION_STAGES) as StoryStep["id"][]).map((id) => {
    const { question, stages: keys } = QUESTION_STAGES[id];
    const mine = stages.filter((s) => keys.includes(s.key));
    const tone = toneOf(mine.map((s) => s.status));
    const lead = mine.find((s) => s.status !== "success") ?? mine[mine.length - 1];
    return { id, question, tone, status: lead?.statusText ?? "No data" };
  });
}
