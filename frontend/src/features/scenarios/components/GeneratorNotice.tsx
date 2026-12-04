import { SectionCard } from "@/features/command-desk/components/shared/SectionCard.tsx";

/**
 * Placeholder for dynamic incident generation. The backend route is not agreed yet,
 * and the handoff says: do not call a guessed endpoint. So this only explains.
 */
export function GeneratorNotice() {
  return (
    <SectionCard title="Make a new incident" description="Build your own fault to show the desk is not following a script.">
      <p className="rounded-lg border border-dashed border-border p-3 text-muted-foreground">
        Not available yet. Runs today replay the challenge's recorded fixtures. The generator will appear here once its backend route is ready.
      </p>
    </SectionCard>
  );
}
