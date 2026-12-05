import type { GuardEntry, GuardOutcome, IncidentView } from "@/api/index.ts";
import { Button } from "@/components/shadcn/button";
import { cn } from "@/lib/utils";
import { describeRecoveryLadder } from "@/state/recoveryStore.ts";
import { humanize } from "../../lib/format.ts";
import { focusAction, latestPlan } from "../../lib/story.ts";
import { SectionCard } from "../shared/SectionCard.tsx";

const OUTCOME_STYLE: Record<GuardOutcome, string> = {
  pass: "bg-secondary text-foreground",
  hold: "bg-hold text-hold-foreground ring-1 ring-hold-border",
  refuse: "bg-danger-soft text-danger ring-1 ring-danger/40",
};
const OUTCOME_WORD: Record<GuardOutcome, string> = { pass: "Pass", hold: "Hold", refuse: "Refuse" };

function actionStatus(outcome: GuardOutcome | undefined, needsApproval: boolean) {
  if (outcome === "refuse") return { text: "Refused by a safety check", cls: "text-danger" };
  if (outcome === "hold" || needsApproval) return { text: "Held for a human", cls: "text-hold-foreground" };
  if (outcome === "pass") return { text: "Safe, can run alone", cls: "text-primary" };
  return { text: "Not checked yet", cls: "text-muted-foreground" };
}

interface SafetySectionProps {
  incident: IncidentView;
  onOpenApprovals: () => void;
}

/** Step 3: the plan from gentle to strong, and the safety checks on the key action. */
export function SafetySection({ incident, onOpenApprovals }: SafetySectionProps) {
  const plan = latestPlan(incident);
  const action = focusAction(plan);
  const guards: GuardEntry[] = action?.guards?.guards ?? [];
  const waitingOnHuman = plan?.actions.some((a) => a.requires_approval || a.guards?.effective_decision === "hold") ?? false;

  return (
    <SectionCard
      id="step-safe"
      title="3. Is the fix safe?"
      description="The plan goes from gentle to strong. Safety checks are written in code, not in the AI, and the AI cannot skip them."
      tone={waitingOnHuman ? "hold" : "default"}
    >
      {!plan ? (
        <p className="rounded-lg bg-muted p-3 text-muted-foreground">No recovery plan yet. A plan appears after the cause is attributed.</p>
      ) : (
        <div className="flex flex-col gap-5">
          <ol className="flex flex-col gap-2">
            {plan.actions.map((a) => {
              const status = actionStatus(a.guards?.effective_decision, a.requires_approval);
              const held = status.cls !== "text-primary" && status.cls !== "text-muted-foreground";
              return (
                <li key={a.id} className={cn("flex flex-wrap justify-between gap-3 rounded-lg px-3.5 py-3", held ? "bg-hold ring-1 ring-hold-border" : "bg-muted")}>
                  <span><b>{describeRecoveryLadder(a.ladder_level).label}</b> <span className="font-mono text-xs">{a.target}</span></span>
                  <span className={cn("font-semibold", status.cls)}>{status.text}</span>
                </li>
              );
            })}
          </ol>

          {action ? (
            <div>
              <h3 className="mb-2 text-sm font-semibold">
                Safety checks on {describeRecoveryLadder(action.ladder_level).label.toLowerCase()}
              </h3>
              {guards.length === 0 ? (
                <p className="text-muted-foreground">The backend has not run the safety checks for this action yet.</p>
              ) : (
                <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
                  {guards.map((g) => (
                    <li key={g.guard_id} className={cn("rounded-lg px-3 py-2.5", OUTCOME_STYLE[g.outcome])}>
                      <b>{OUTCOME_WORD[g.outcome]}:</b> {humanize(g.guard_id)}
                      <span className="mt-0.5 block text-[13px] opacity-90">{g.message}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ) : null}

          <div className="flex flex-wrap items-center gap-2.5">
            <Button className="h-11 px-5 font-semibold" onClick={onOpenApprovals}>Review and approve</Button>
            <span className="text-[13px] text-muted-foreground">
              Plan v{plan.version}, {humanize(plan.approval_state)}. An approval is tied to this exact version; if the plan changes, it resets.
            </span>
          </div>
        </div>
      )}
    </SectionCard>
  );
}
