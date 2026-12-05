/**
 * Small formatting helpers. Rule: if the backend did not send a value, show EMPTY.
 * Never invent a number.
 */
export const EMPTY = "—";

export function formatPercent(ratio: number | null | undefined, digits = 1): string {
  if (ratio == null || !Number.isFinite(ratio)) return EMPTY;
  return `${(ratio * 100).toFixed(digits)}%`;
}

export function formatCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return EMPTY;
  return Math.round(value).toLocaleString("en-US");
}

export function formatBurn(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return EMPTY;
  // Whole numbers stay whole (142×); otherwise keep one decimal so 14.4× is not shown as 14×.
  // Round to one decimal first, so 39.9999 shows as 40× and 14.4 stays 14.4×.
  const r = value >= 100 ? Math.round(value) : Math.round(value * 10) / 10;
  const text = Number.isInteger(r) ? String(r) : r.toFixed(1);
  return `${text}×`;
}

/** Spec: store UTC, show Bangladesh Standard Time (UTC+6). */
const BST_TIME = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Dhaka",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
const BST_DAY = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Dhaka",
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function toDate(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

export function formatBstTime(iso: string | null | undefined): string {
  const d = toDate(iso);
  return d ? `${BST_TIME.format(d)} BST` : EMPTY;
}

export function formatBstDay(iso: string | null | undefined): string {
  const d = toDate(iso);
  return d ? `${BST_DAY.format(d)} BST` : EMPTY;
}

/** "cause_attributed" -> "Cause attributed" */
export function humanize(text: string): string {
  const t = text.replace(/[_.-]+/g, " ").trim();
  return t.charAt(0).toUpperCase() + t.slice(1);
}

/** "trafficPolicy.connectionPool.tcp.maxConnections" -> "maxConnections" */
export function shortField(field: string | null | undefined): string {
  if (!field) return EMPTY;
  const parts = field.split(".");
  return parts[parts.length - 1] || field;
}

/** Plain-English names for exclusion rule ids. Unknown ids are shown as they are. */
export function exclusionLabel(rule: string): string {
  const r = rule.toLowerCase();
  if (r.includes("canary")) return "Canary test traffic";
  if (r.includes("rate")) return "Blocked by rate limit";
  if (r.includes("retr") || r.includes("attempt")) return "Retries of a failure";
  return humanize(rule);
}
