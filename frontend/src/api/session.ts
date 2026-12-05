/**
 * Demo session token, kept IN MEMORY ONLY.
 * Never written to localStorage, cookies, the URL, logs or a VITE_ variable.
 * A page reload signs the operator out, which is intended.
 */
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
  return { subject: record.subject, role: record.role };
}

export function signOut(): void {
  setBearerToken(null);
}
