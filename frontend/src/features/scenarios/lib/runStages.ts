import { parsePipelineSnapshot } from "@/state/triageViewModel.ts";

/** The run's 8 stages, exactly as the backend recorded them. Blocked is never shown as done. */

export type StageTone = "done" | "stopped" | "blocked" | "waiting";

export interface RunStage {
  key: string;
  label: string;
  tone: StageTone;
  statusText: string;
  reason: string | null;
}

const ORDER = ["collect", "observe", "correlate", "attribute", "decide", "remediate", "verify", "learn"] as const;

function toneOf(status: string): StageTone {
  const s = status.toLowerCase();
  if (["complete", "completed", "success", "succeeded", "passed", "done"].includes(s)) return "done";
  if (["stopped", "failed", "error", "refused", "aborted"].includes(s)) return "stopped";
  if (s === "blocked" || s === "held" || s === "hold") return "blocked";
  return "waiting";
}

/** Returns null when the run has no pipeline record (mock runs). */
export function runStages(pipeline: unknown): { stages: RunStage[]; termination: string | null; remediationEnabled: boolean | null } | null {
  const snapshot = parsePipelineSnapshot(pipeline);
  if (!snapshot) return null;
  const stages = ORDER.map((key) => {
    const rec = snapshot.stages.find((s) => s.stage === key);
    const label = key.charAt(0).toUpperCase() + key.slice(1);
    if (!rec) return { key, label, tone: "waiting" as const, statusText: "not reported", reason: null };
    return { key, label, tone: toneOf(rec.status), statusText: rec.status, reason: rec.reason };
  });
  return { stages, termination: snapshot.terminationReason, remediationEnabled: snapshot.remediationEnabled };
}
