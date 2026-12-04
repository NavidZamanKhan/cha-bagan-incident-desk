/** Editable, dependency-free source for the four presentation architecture SVGs. */
import { mkdir } from "node:fs/promises";
import { join } from "node:path";

type Status = "implemented" | "simulated" | "degraded" | "unavailable";
type Box = { id: string; x: number; y: number; w: number; h: number;
  title: string; lines: string[]; status: Status };
type Link = { from: string; to: string; label?: string; dashed?: boolean };
type Diagram = { name: string; title: string; subtitle: string;
  boxes: Box[]; links: Link[]; note: string };

const colors: Record<Status, string> = {
  implemented: "#087F75", simulated: "#3159A7", degraded: "#AD6B0D",
  unavailable: "#B4454C",
};
const esc = (s: string) => s.replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
const box = (id: string, x: number, y: number, w: number, h: number,
  title: string, status: Status, ...lines: string[]): Box =>
  ({ id, x, y, w, h, title, status, lines });

const diagrams: Diagram[] = [
  {
    name: "deployment", title: "Deployment architecture",
    subtitle: "Observed local topology | 05 Dec 2026 | solid = connected, dashed = capability or gap",
    boxes: [
      box("ui", 55, 140, 220, 104, "Operator browser", "degraded", "React UI separate from stack", "Bearer forwarding pending"),
      box("lb", 345, 140, 215, 104, "HAProxy", "implemented", "127.0.0.1:18080", "500 ms API readiness checks"),
      box("a1", 640, 120, 230, 104, "FastAPI replica 1", "implemented", "/api/v1, /readyz, /metrics", "Shared PostgreSQL state"),
      box("a2", 640, 270, 230, 104, "FastAPI replica 2", "implemented", "Same image and auth file", "No replica-local authority"),
      box("pg", 960, 155, 250, 116, "PostgreSQL 16", "implemented", "platform_audit events, outbox", "reservations, controls, alerts"),
      box("worker", 960, 365, 250, 110, "Separate worker", "implemented", "Fenced outbox claims", "Effect-key reconciliation"),
      box("sim", 1290, 365, 250, 110, "Simulated provider", "simulated", "SQLite effect receipts", "Real remediation disabled"),
      box("otel", 55, 550, 220, 112, "OTel Collector", "implemented", "OTLP ingestion path", "API export currently disabled"),
      box("prom", 345, 510, 215, 105, "Prometheus", "implemented", "Request counters", "Post-fix query adapter"),
      box("loki", 640, 510, 230, 105, "Loki", "implemented", "Request logs", "Post-fix query adapter"),
      box("tempo", 640, 670, 230, 105, "Tempo", "implemented", "Trace storage", "No API live trace port wired"),
      box("git", 960, 600, 250, 110, "Gitea", "implemented", "Loopback Git PR service", "GitOps adapter available"),
      box("ctl", 1290, 600, 250, 110, "Deployment controller", "unavailable", "No applied-revision feed", "Live sync PASS blocked"),
    ],
    links: [
      {from:"ui",to:"lb",dashed:true},{from:"lb",to:"a1"},{from:"lb",to:"a2"},
      {from:"a1",to:"pg"},{from:"a2",to:"pg"},{from:"pg",to:"worker"},
      {from:"worker",to:"sim"},{from:"otel",to:"prom"},{from:"otel",to:"loki"},
      {from:"otel",to:"tempo"},{from:"a2",to:"prom",dashed:true},
      {from:"a2",to:"loki",dashed:true},{from:"worker",to:"git",dashed:true},
      {from:"git",to:"ctl",dashed:true},
    ],
    note: "Live /readyz and /api/v1/platform are served; telemetry_mode=disabled in the observed API. Git merge is not controller sync.",
  },
  {
    name: "hexagonal", title: "Hexagonal software architecture",
    subtitle: "Ports owned by backend/contracts/ | adapter profiles selected in backend/api/app.py",
    boxes: [
      box("browser", 55, 195, 240, 115, "Driving edge", "degraded", "frontend/ polls FastAPI", "Bearer UI integration pending"),
      box("api", 355, 195, 245, 115, "API + application", "implemented", "backend/api/app.py", "IncidentCommand, pipeline, Saga"),
      box("core", 665, 170, 365, 170, "Pure core", "implemented", "domain/signals + safety", "intelligence/evidence + agent", "contracts/ owns 10 ports"),
      box("telemetry", 1095, 125, 430, 112, "Metrics / Log / Trace / Change", "degraded", "Fixture-backed queries integrated", "Live post-fix metrics + logs only"),
      box("reasoning", 1095, 235, 430, 112, "Reasoning adapters", "implemented", "Rules, LLM, fault profiles", "LLM endpoint optional"),
      box("remediation", 1095, 390, 430, 112, "Remediation adapters", "simulated", "Simulated + Gitea GitOps", "Real dispatch disabled"),
      box("store", 1095, 545, 430, 112, "Audit / Notification / Clock", "implemented", "Postgres store, local notifier", "Physical + replay event clocks"),
      box("gates", 355, 430, 675, 170, "Authority boundary", "implemented", "Agent proposes; IncidentCommand mutates", "Human identity + safety chain + version + outbox", "Verification needs trusted telemetry and sync"),
    ],
    links: [
      {from:"browser",to:"api"},{from:"api",to:"core"},{from:"core",to:"telemetry"},
      {from:"core",to:"reasoning"},{from:"gates",to:"remediation"},
      {from:"gates",to:"store"},{from:"api",to:"gates"},
    ],
    note: "Core imports only stdlib and contracts; tests/architecture/test_boundaries.py enforces imports. Ports are interfaces, not claims of live wiring.",
  },
  {
    name: "database", title: "Database relationships",
    subtitle: "platform_audit schema | authoritative PostgreSQL store | arrows show foreign-key or logical ownership",
    boxes: [
      box("streams", 80, 140, 250, 105, "streams", "implemented", "stream_id PK", "version for optimistic CAS"),
      box("events", 400, 140, 280, 105, "events", "implemented", "event_id PK; stream_id FK", "UNIQUE(stream_id, version)"),
      box("reservations", 80, 345, 250, 112, "reservations", "implemented", "(scope_key, key) PK", "digest + original outcome"),
      box("outbox", 765, 140, 270, 105, "outbox", "implemented", "event_id FK", "destination + delivery_key unique"),
      box("executions", 1110, 140, 340, 105, "outbox_executions", "implemented", "outbox_id FK / PK", "effect_key unique; fence"),
      box("safety", 80, 570, 280, 115, "safety_control", "implemented", "singleton kill + autonomy", "serializes admission"),
      box("decisions", 425, 570, 280, 115, "safety_decisions", "implemented", "actor, digest, rationale", "action_admissions nearby"),
      box("verify", 765, 345, 270, 115, "verifications", "implemented", "action, telemetry, sync", "two verdicts + provenance"),
      box("closure", 1110, 345, 340, 115, "incident_closures", "implemented", "verified_ref FK", "trusted human closure"),
      box("alerts", 765, 570, 270, 115, "platform_alerts", "implemented", "incident + code + active", "dead-man and SLO state"),
      box("notices", 1110, 570, 340, 115, "notification_deliveries", "implemented", "alert_id FK", "delivery key + receipt"),
    ],
    links: [
      {from:"streams",to:"events"},{from:"events",to:"outbox"},
      {from:"outbox",to:"executions"},{from:"events",to:"verify",dashed:true},
      {from:"verify",to:"closure"},{from:"alerts",to:"notices"},
      {from:"safety",to:"decisions",dashed:true},{from:"streams",to:"reservations",dashed:true},
    ],
    note: "Sagas and saga_steps persist separately; worker_heartbeats and deadman_heartbeats track platform liveness. Dashed arrows are logical references.",
  },
  {
    name: "incident-flow", title: "Incident data flow",
    subtitle: "One event-backed run | green = integrated | blue = simulated | amber/red = blocked or unavailable",
    boxes: [
      box("start", 55, 145, 230, 108, "Generate / intake", "implemented", "POST /api/v1/runs", "Run + incident event"),
      box("observe", 355, 145, 230, 108, "Detect / SLI", "implemented", "Canonical evaluator", "Budget and severity"),
      box("correlate", 655, 145, 250, 108, "Evidence", "implemented", "18 linked refs in Scenario A", "Run-scoped provenance"),
      box("attribute", 980, 145, 265, 108, "Attribution", "unavailable", "No integrated attributor", "ATTRIBUTOR_UNAVAILABLE"),
      box("plan", 1320, 145, 230, 108, "Recovery plan", "degraded", "Optional injected planner", "No integrated binding"),
      box("approval", 55, 445, 230, 108, "Human checkpoint", "implemented", "Bearer role + exact digest", "Versioned audit event"),
      box("action", 355, 445, 230, 108, "Simulated action", "simulated", "Outbox worker + effect key", "Real dispatch disabled"),
      box("postfix", 655, 445, 250, 108, "Post-fix telemetry", "implemented", "Run-labelled logs + counters", "3 contiguous windows"),
      box("sync", 980, 445, 265, 108, "Controller sync", "unavailable", "No applied revision source", "Cause removed = UNKNOWN"),
      box("closure", 1320, 445, 230, 108, "Human closure", "degraded", "Both verdicts + hold required", "No live PASS without sync"),
    ],
    links: [
      {from:"start",to:"observe"},{from:"observe",to:"correlate"},
      {from:"correlate",to:"attribute"},{from:"attribute",to:"plan",dashed:true},
      {from:"plan",to:"approval",dashed:true},{from:"approval",to:"action"},
      {from:"action",to:"postfix"},{from:"postfix",to:"sync",dashed:true},
      {from:"sync",to:"closure",dashed:true},
    ],
    note: "Current integrated replay stops at attribution. Approval/action and verification have separate tested paths; no end-to-end live closure is claimed.",
  },
];

function anchors(a: Box, b: Box): [number, number, number, number] {
  const ax=a.x+a.w/2, ay=a.y+a.h/2, bx=b.x+b.w/2, by=b.y+b.h/2;
  if (Math.abs(bx-ax) > Math.abs(by-ay)) {
    return [ax+(bx>ax?a.w/2:-a.w/2), ay, bx+(bx>ax?-b.w/2:b.w/2), by];
  }
  return [ax,ay+(by>ay?a.h/2:-a.h/2),bx,by+(by>ay?-b.h/2:b.h/2)];
}

function render(d: Diagram): string {
  const byId = new Map(d.boxes.map(b=>[b.id,b]));
  const links = d.links.map(l=>{
    const a=byId.get(l.from), b=byId.get(l.to);
    if (!a || !b) throw new Error("Missing diagram node");
    const [x1,y1,x2,y2]=anchors(a,b);
    const elbow = Math.abs(x2-x1)>Math.abs(y2-y1)
      ? `M ${x1} ${y1} C ${(x1+x2)/2} ${y1}, ${(x1+x2)/2} ${y2}, ${x2} ${y2}`
      : `M ${x1} ${y1} C ${x1} ${(y1+y2)/2}, ${x2} ${(y1+y2)/2}, ${x2} ${y2}`;
    return `<path d="${elbow}" fill="none" stroke="${l.dashed?"#B37B33":"#71869D"}" stroke-width="2.5" ${l.dashed?'stroke-dasharray="8 7"':''} marker-end="url(#arrow)"/>`;
  }).join("\n");
  const boxes = d.boxes.map(b=>{
    const color=colors[b.status];
    const text=b.lines.map((line,i)=>`<text x="${b.x+19}" y="${b.y+60+i*20}" class="body">${esc(line)}</text>`).join("");
    return `<g><rect x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}" rx="16" fill="#FFFFFF" stroke="#D8E2EC" stroke-width="1.5" filter="url(#shadow)"/>
      <rect x="${b.x}" y="${b.y}" width="7" height="${b.h}" rx="3" fill="${color}"/>
      <text x="${b.x+19}" y="${b.y+32}" class="node-title">${esc(b.title)}</text>
      ${text}</g>`;
  }).join("\n");
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 900" role="img" aria-label="${esc(d.title)}">
    <defs><filter id="shadow" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="6" stdDeviation="9" flood-color="#223451" flood-opacity=".08"/></filter>
      <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0 L10 5 L0 10 Z" fill="#71869D"/></marker></defs>
    <style>.title{font:700 38px 'Segoe UI',Arial,sans-serif;fill:#17283E}.subtitle{font:17px 'Segoe UI',Arial,sans-serif;fill:#5A7086}
      .node-title{font:700 18px 'Segoe UI',Arial,sans-serif;fill:#192D42}.body{font:15px 'Segoe UI',Arial,sans-serif;fill:#52677D}
      .badge{font:700 10px 'Segoe UI',Arial,sans-serif;text-transform:uppercase;letter-spacing:.2px}.note{font:15px 'Segoe UI',Arial,sans-serif;fill:#354B62}</style>
    <rect width="1600" height="900" fill="#F5F8FC"/><rect x="0" y="0" width="1600" height="11" fill="#087F75"/>
    <text x="55" y="65" class="title">${esc(d.title)}</text><text x="55" y="95" class="subtitle">${esc(d.subtitle)}</text>
    ${(Object.keys(colors) as Status[]).map((s,i)=>`<circle cx="${1020+i*137}" cy="53" r="6" fill="${colors[s]}"/><text x="${1032+i*137}" y="58" class="subtitle">${s}</text>`).join("")}
    ${links}${boxes}
    <rect x="55" y="815" width="1490" height="58" rx="13" fill="#E7EEF5"/><text x="73" y="850" class="note">${esc(d.note)}</text>
    </svg>`;
}

const output = join(import.meta.dir, "..", "docs", "architecture", "diagrams");
await mkdir(output, {recursive:true});
for (const diagram of diagrams) {
  await Bun.write(join(output, `${diagram.name}.svg`), render(diagram));
  console.log(join(output, `${diagram.name}.svg`));
}
