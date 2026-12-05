import { useState, type FormEvent } from "react";
import { signInWithToken, type SessionActor, SessionError } from "@/api/session.ts";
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

/** Paste the private demo token. It is checked with POST /api/v1/session and kept in memory only. */
export function SignInDialog({ open, onOpenChange, baseUrl, onSignedIn }: SignInDialogProps) {
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const actor = await signInWithToken(baseUrl, token);
      setToken("");
      onSignedIn(actor);
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof SessionError ? err.message : "Sign-in failed.");
    } finally {
      setBusy(false);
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
      <DialogContent className="font-sans sm:max-w-md">
        <DialogHeader>
          <DialogTitle className="text-lg font-bold">Sign in to the live backend</DialogTitle>
          <DialogDescription>
            Paste your demo token. It stays in this browser tab's memory and is gone when you reload.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="flex flex-col gap-3">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="demo-token">Demo token</Label>
            <Input
              id="demo-token"
              type="password"
              autoComplete="off"
              spellCheck={false}
              className="h-11 font-mono"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? "demo-token-error" : undefined}
            />
          </div>
          {error ? <p id="demo-token-error" role="alert" className="text-sm text-danger">{error}</p> : null}
          <Button type="submit" className="h-11 font-semibold" disabled={busy || token.trim() === ""}>
            {busy ? "Checking…" : "Sign in"}
          </Button>
        </form>
      </DialogContent>
    </Dialog>
  );
}
