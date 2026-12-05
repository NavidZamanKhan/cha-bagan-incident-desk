export const config = { runtime: "edge" };

// Vercel provides process.env on its servers; this line only tells TypeScript it exists.
declare const process: { env: Record<string, string | undefined> };

const ALLOWED_PATH = /^(api\/v1\/[A-Za-z0-9._~\-/{}%:]*|readyz|livez)$/;
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
const FORWARD_REQUEST_HEADERS = [
  "accept", "authorization", "content-type", "cookie", "if-match",
  "idempotency-key", "x-correlation-id", "traceparent",
];
const DROP_RESPONSE_HEADERS = ["content-encoding", "content-length", "transfer-encoding", "connection"];

function error(status: number, code: string, message: string, detail: string): Response {
  return new Response(JSON.stringify({ error: code, message, detail }), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

/** A state-changing call must come from this same site (Origin header or Sec-Fetch-Site). */
function isSameSite(request: Request, siteOrigin: string): boolean {
  const origin = request.headers.get("origin");
  if (origin) return origin === siteOrigin;
  return request.headers.get("sec-fetch-site") === "same-origin";
}

export default async function handler(request: Request): Promise<Response> {
  const backend = (process.env.CHA_BAGAN_RENDER_BACKEND_URL ?? "").replace(/\/+$/, "");
  const secret = process.env.CHA_BAGAN_DEMO_PROXY_SECRET ?? "";
  const siteOrigin = process.env.CHA_BAGAN_DEMO_ORIGIN ?? "";
  if (!backend || !secret || !siteOrigin) {
    return error(503, "PROXY_NOT_CONFIGURED", "The backend proxy is not configured.",
      "Set CHA_BAGAN_RENDER_BACKEND_URL, CHA_BAGAN_DEMO_PROXY_SECRET and CHA_BAGAN_DEMO_ORIGIN in Vercel.");
  }

  const url = new URL(request.url);
  const path = (url.searchParams.get("__path") ?? "").replace(/^\/+/, "");
  if (!ALLOWED_PATH.test(path) || path.includes("..")) {
    return error(404, "UNKNOWN_ROUTE", "This route is not proxied.", "Only /api/v1/*, /readyz and /livez are forwarded.");
  }
  if (!SAFE_METHODS.has(request.method) && !isSameSite(request, siteOrigin)) {
    return error(403, "CROSS_SITE_REFUSED", "Request refused.", "State-changing requests must come from this site.");
  }

  url.searchParams.delete("__path");
  const query = url.searchParams.toString();
  const target = `${backend}/${path}${query ? `?${query}` : ""}`;

  const headers = new Headers();
  for (const name of FORWARD_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("origin", siteOrigin);
  headers.set("x-cha-bagan-demo-proxy", secret);

  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers,
      body: SAFE_METHODS.has(request.method) ? undefined : await request.arrayBuffer(),
      redirect: "manual",
    });
  } catch {
    return error(502, "BACKEND_UNREACHABLE", "Could not reach the backend.",
      "Render may be starting up (free plans sleep). Try again in a minute.");
  }

  const responseHeaders = new Headers(upstream.headers);
  for (const name of DROP_RESPONSE_HEADERS) responseHeaders.delete(name);
  responseHeaders.set("cache-control", "no-store");
  return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
}
