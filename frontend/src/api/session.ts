let bearerToken: string | null = null;
const listeners = new Set<() => void>();

export function getBearerToken(): string | null {
  return bearerToken;
}

export function setBearerToken(token: string | null): void {
  bearerToken = token && token.trim() ? token.trim() : null;
  listeners.forEach((listener) => listener());
}

export function subscribeBearerToken(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export interface SessionActor {
  subject: string;
  role: string;
}

export class SessionError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

/**
 * POST /api/v1/session with the candidate token. Returns the server-trusted actor.
 * The token is only stored if the server accepts it.
 */
export async function signInWithToken(baseUrl: string, token: string, fetchImpl: typeof fetch = fetch): Promise<SessionActor> {
  const candidate = token.trim();
  if (candidate.length < 32) throw new SessionError("That token is too short. Paste the full demo token.", 400);

  let response: Response;
  try {
    response = await fetchImpl(`${baseUrl.replace(/\/+$/, "")}/api/v1/session`, {
      method: "POST",
      headers: { Accept: "application/json", Authorization: `Bearer ${candidate}` },
    });
  } catch {
    throw new SessionError("Could not reach the backend. Check that it is running.", 0);
  }

  if (response.status === 403) throw new SessionError("The backend did not accept this token.", 403);
  if (!response.ok) throw new SessionError(`Sign-in failed (HTTP ${response.status}).`, response.status);

  const body: unknown = await response.json().catch(() => null);
  const record = body as Record<string, unknown> | null;
  if (!record || typeof record.subject !== "string" || typeof record.role !== "string") {
    throw new SessionError("The backend answered, but not with a valid session.", response.status);
  }

  setBearerToken(candidate);
  demoSession = false;
  return { subject: record.subject, role: record.role };
}

/* ---------- Demo roles (cookie session through the same-origin proxy) ---------- */

/** The 4 seeded demo roles the backend accepts (docs/platform-render-demo.md). */
export const DEMO_ROLES = [
  { id: "sre_on_call", label: "SRE on call", hint: "First responder for the incident." },
  { id: "sre_lead", label: "SRE lead", hint: "Senior responder who can approve recovery." },
  { id: "mesh_owner", label: "Mesh owner", hint: "Owns the service-mesh configuration." },
  { id: "manager", label: "Engineering manager", hint: "Watches the error budget and impact." },
] as const;

export type DemoRole = (typeof DEMO_ROLES)[number]["id"];

/** True while signed in with a demo role cookie (as opposed to a pasted token). */
let demoSession = false;

function readActor(body: unknown, status: number): SessionActor {
  const record = body as Record<string, unknown> | null;
  if (!record || typeof record.subject !== "string" || typeof record.role !== "string") {
    throw new SessionError("The backend answered, but not with a valid session.", status);
  }
  return { subject: record.subject, role: record.role };
}

/**
 * POST /api/v1/session/demo {role}. The backend sets an HttpOnly cookie; no token reaches this code.
 * Works only through the same-origin proxy (Vercel), so the request goes to this site's own /api/v1.
 */
export async function signInAsRole(baseUrl: string, role: DemoRole, fetchImpl: typeof fetch = fetch): Promise<SessionActor> {
  let response: Response;
  try {
    response = await fetchImpl(`${baseUrl.replace(/\/+$/, "")}/api/v1/session/demo`, {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ role }),
    });
  } catch {
    throw new SessionError("Could not reach the backend. It may be waking up; try again in a minute.", 0);
  }
  if (response.status === 403) throw new SessionError("Demo roles are turned off on this backend, or this site is not allowed.", 403);
  if (response.status === 429) throw new SessionError("Too many sign-ins. Wait a few minutes and try again.", 429);
  if (!response.ok) throw new SessionError(`Sign-in failed (HTTP ${response.status}).`, response.status);
  const actor = readActor(await response.json().catch(() => null), response.status);
  setBearerToken(null);
  demoSession = true;
  return actor;
}

/** On page load: if a demo cookie is still valid, POST /api/v1/session returns who we are. */
export async function restoreSession(baseUrl: string, fetchImpl: typeof fetch = fetch): Promise<SessionActor | null> {
  try {
    const response = await fetchImpl(`${baseUrl.replace(/\/+$/, "")}/api/v1/session`, {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) return null;
    const actor = readActor(await response.json().catch(() => null), response.status);
    demoSession = true;
    return actor;
  } catch {
    return null;
  }
}

/** Signs out of both kinds of session. A demo cookie is revoked on the server (DELETE /api/v1/session/demo). */
export async function signOut(baseUrl = "", fetchImpl: typeof fetch = fetch): Promise<void> {
  setBearerToken(null);
  if (!demoSession) return;
  demoSession = false;
  try {
    await fetchImpl(`${baseUrl.replace(/\/+$/, "")}/api/v1/session/demo`, { method: "DELETE", credentials: "same-origin" });
  } catch {
    // The cookie also expires on its own after 15 minutes.
  }
}
