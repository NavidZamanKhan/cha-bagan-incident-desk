import { useState, type FormEvent } from "react";
import { UserRound } from "lucide-react";
import {
  DEMO_ROLES, SessionError, signInAsRole, signInWithToken, type DemoRole, type SessionActor,
} from "@/api/session.ts";
import { Button } from "@/components/shadcn/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/shadcn/dialog";
import { Input } from "@/components/shadcn/input";
import { Label } from "@/components/shadcn/label";

interface SignInDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  baseUrl: string;
  onSignedIn: (actor: SessionActor) => void;
}

/**
 * Pick a demo role (no password). The backend sets a secure cookie through the site's own proxy.
 * A pasted token is still available for local testing against the docker stack.
 */
export function SignInDialog({ open, onOpenChange, baseUrl, onSignedIn }: SignInDialogProps) {
  const [busyRole, setBusyRole] = useState<DemoRole | null>(null);
  const [token, setToken] = useState("");
  const [busyToken, setBusyToken] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const finish = (actor: SessionActor) => {
    setToken("");
    setError(null);
    onSignedIn(actor);
    onOpenChange(false);
  };

  const pickRole = async (role: DemoRole) => {
    setBusyRole(role);
    setError(null);
    try {
      finish(await signInAsRole(baseUrl, role));
    } catch (err) {
      setError(err instanceof SessionError ? err.message : "Sign-in failed.");
    } finally {
      setBusyRole(null);
    }
  };

  const submitToken = async (event: FormEvent) => {
    event.preventDefault();
    setBusyToken(true);
    setError(null);
    try {
      finish(await signInWithToken(baseUrl, token));
    } catch (err) {
      setError(err instanceof SessionError ? err.message : "Sign-in failed.");
    } finally {
      setBusyToken(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) { setToken(""); setError(null); }
        onOpenChange(next);
      }}
    >
      <DialogContent className="font-sans sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="text-lg font-bold">Choose a demo role</DialogTitle>
          <DialogDescription>
            Each role is a seeded demo person. What you may approve depends on the role, and the backend checks it every time.
          </DialogDescription>
        </DialogHeader>

        <ul className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          {DEMO_ROLES.map((r) => (
            <li key={r.id}>
              <button
                type="button"
                disabled={busyRole !== null}
                onClick={() => void pickRole(r.id)}
                className="flex h-full w-full items-start gap-2.5 rounded-xl bg-muted p-3 text-left ring-1 ring-border hover:bg-secondary focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none disabled:opacity-60"
              >
                <UserRound className="mt-0.5 size-4 shrink-0 text-primary" aria-hidden />
                <span>
                  <span className="block font-semibold">{busyRole === r.id ? "Signing in…" : r.label}</span>
                  <span className="block text-[13px] text-muted-foreground">{r.hint}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>

        {error ? <p role="alert" className="text-sm text-danger">{error}</p> : null}

        <details className="rounded-lg text-sm">
          <summary className="cursor-pointer text-muted-foreground">Local testing: use a demo token instead</summary>
          <form onSubmit={submitToken} className="mt-3 flex flex-col gap-2">
            <Label htmlFor="demo-token">Demo token</Label>
            <Input
              id="demo-token"
              type="password"
              autoComplete="off"
              spellCheck={false}
              className="h-11 font-mono"
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
            <Button type="submit" variant="outline" className="h-10" disabled={busyToken || token.trim() === ""}>
              {busyToken ? "Checking…" : "Sign in with token"}
            </Button>
            <p className="text-[12px] text-muted-foreground">The token stays in this tab's memory and is gone when you reload.</p>
          </form>
        </details>
      </DialogContent>
    </Dialog>
  );
}
