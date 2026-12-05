import type { ReactNode } from "react";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/shadcn/dialog";

interface ControlsDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description: string;
  children: ReactNode;
}

/**
 * Opens one of the existing, tested control panels (approvals, verification, AI, autonomy).
 * Those panels hold the safety rules (plan version, digest, If-Match, Idempotency-Key),
 * so we reuse them instead of rewriting them. legacy-panel.css restyles their colours only.
 */
export function ControlsDialog({ open, onOpenChange, title, description, children }: ControlsDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] gap-4 overflow-y-auto font-sans sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle className="text-lg font-bold">{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        {/* legacy-panel (styles/legacy-panel.css) gives the old panels the new light colours. */}
        <div className="legacy-panel rounded-xl p-4 text-sm ring-1 ring-border">
          {children}
        </div>
      </DialogContent>
    </Dialog>
  );
}
