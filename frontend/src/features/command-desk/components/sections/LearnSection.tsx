import { Button } from "@/components/shadcn/button";
import { SectionCard } from "../shared/SectionCard.tsx";

/** Step 5: points to the Review & Learning page. */
export function LearnSection({ onOpenReview }: { onOpenReview?: () => void }) {
  return (
    <SectionCard
      id="step-learned"
      title="5. What did we learn?"
      description="After closing, the report shows time lost, budget used and any correction the operator made. Corrections are reused next time, without retraining the AI."
    >
      {onOpenReview ? (
        <Button variant="outline" className="h-11 px-4 font-semibold" onClick={onOpenReview}>Open review and learning</Button>
      ) : null}
    </SectionCard>
  );
}
