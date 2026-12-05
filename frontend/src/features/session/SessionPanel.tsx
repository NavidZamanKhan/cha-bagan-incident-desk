import type { DataSourceMode } from "@/api/index.ts";
import type { SessionActor } from "@/api/session.ts";
import { Button } from "@/components/shadcn/button";
import { humanize } from "@/features/command-desk/lib/format.ts";

interface SessionPanelProps {
  mode: DataSourceMode;
  actor: SessionActor | null;
  onSignIn: () => void;
  onSignOut: () => void;
}

/** Who is signed in. Mock mode needs no sign-in; live mode needs a demo role for protected actions. */
export function SessionPanel({ mode, actor, onSignIn, onSignOut }: SessionPanelProps) {
  if (mode === "mock") {
    return <p className="px-1 text-[13px] text-muted-foreground">Mock operator, no sign-in needed.</p>;
  }
  if (!actor) {
    return (
      <div className="rounded-xl bg-card p-3 text-[13px] ring-1 ring-sidebar-border">
        <p className="mb-2">Not signed in. You can look, but approvals and controls will be refused.</p>
        <Button className="h-10 w-full font-semibold" onClick={onSignIn}>Choose a role</Button>
      </div>
    );
  }
  return (
    <div className="rounded-xl bg-card p-3 text-[13px] ring-1 ring-sidebar-border">
      <p className="font-semibold break-all">{actor.subject}</p>
      <p className="mb-2 text-muted-foreground">{humanize(actor.role)}</p>
      <Button variant="outline" className="h-9 w-full" onClick={onSignOut}>Sign out</Button>
    </div>
  );
}
