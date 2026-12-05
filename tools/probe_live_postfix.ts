/** Feed three isolated request streams through the existing OTLP Collector. */
const collector = "http://127.0.0.1:4318";
const environment = "postfix-acceptance";
const service = "payments-api";
const checkOnly = process.argv[2] === "--check";
const suffix = checkOnly ? process.argv[4] : Date.now().toString(36);
if (!suffix) throw new Error("Usage: bun tools/probe_live_postfix.ts --check START_ISO SUFFIX");
const runs = ["healthy", "symptoms", "sparse"].map(kind => ({
  kind, id: `postfix-${kind}-${suffix}`, total: 0, errors: 0,
}));
const attribute = (key: string, value: string) => ({ key, value: { stringValue: value } });
const startMs = checkOnly ? Date.parse(process.argv[3]) : Math.ceil(Date.now() / 60000) * 60000;
if (!Number.isFinite(startMs)) throw new Error("Invalid probe start time");
const startNs = String(BigInt(startMs) * 1000000n);
const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

async function post(path: string, body: unknown) {
  const response = await fetch(`${collector}${path}`, {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`${path}: ${response.status} ${await response.text()}`);
}

async function emit(tick: number, atMs: number) {
  const atNs = String(BigInt(atMs) * 1000000n);
  const logs = [];
  const metrics = [];
  for (const run of runs) {
    const active = run.kind !== "sparse" || tick % 2 === 0;
    const error = run.kind === "symptoms" && tick % 10 === 0;
    if (active) {
      run.total++;
      if (error) run.errors++;
      const row = {
        event: "request", environment, service, run_id: run.id,
        route: "/v1/payments/charge", request_id: `${run.id}-${tick}`,
        outcome: error ? "error" : "success", attempt_number: 1,
        is_canary: false, mesh_rejected: false,
      };
      logs.push({
        resource: { attributes: [attribute("service.name", service),
          attribute("environment", environment), attribute("service", service),
          attribute("run_id", run.id)] },
        scopeLogs: [{ scope: { name: "postfix-acceptance" }, logRecords: [{
          timeUnixNano: atNs, severityText: error ? "ERROR" : "INFO",
          body: { stringValue: JSON.stringify(row) },
        }] }],
      });
    }
    const labels = [attribute("environment", environment), attribute("service", service),
      attribute("run_id", run.id)];
    metrics.push({
      resource: { attributes: [attribute("service.name", service)] },
      scopeMetrics: [{ scope: { name: "postfix-acceptance" }, metrics: [
        ["http_requests", run.total], ["http_requests_errors", run.errors],
      ].map(([name, value]) => ({
        name, sum: { aggregationTemporality: 2, isMonotonic: true, dataPoints: [{
          attributes: labels, startTimeUnixNano: startNs, timeUnixNano: atNs,
          asInt: String(value),
        }] },
      })) }],
    });
  }
  if (logs.length) await post("/v1/logs", { resourceLogs: logs });
  await post("/v1/metrics", { resourceMetrics: metrics });
}

async function query(base: string, path: string, params: Record<string, string>) {
  const response = await fetch(`${base}${path}?${new URLSearchParams(params)}`);
  if (!response.ok) throw new Error(`${path}: HTTP ${response.status}`);
  const body = await response.json();
  if (body.status !== "success") throw new Error(`${path}: query failed`);
  return body.data;
}

console.log(JSON.stringify({ environment, service, start: new Date(startMs).toISOString(),
  runs: Object.fromEntries(runs.map(run => [run.kind, run.id])) }));
if (!checkOnly) {
  for (let tick = 0; tick < 30; tick++) {
    const atMs = startMs + 2000 + tick * 6000;
    await sleep(Math.max(0, atMs - Date.now()));
    await emit(tick, atMs);
  }
  await sleep(Math.max(0, startMs + 4 * 60000 + 3000 - Date.now()));
}
const observations = [];
for (const run of runs) {
  for (let minute = 0; minute < 3; minute++) {
    const start = startMs + minute * 60000;
    const end = start + 60000;
    const logQuery = `{service_name=${JSON.stringify(service)}} | environment=${JSON.stringify(environment)}`
      + ` | service=${JSON.stringify(service)} | run_id=${JSON.stringify(run.id)}`
      + ' | json | event="request"';
    const logData = await query("http://127.0.0.1:3100", "/loki/api/v1/query_range", {
      query: logQuery, start: String(BigInt(start) * 1000000n),
      end: String(BigInt(end) * 1000000n), limit: "100", direction: "forward",
    });
    const rows = logData.result.flatMap((stream: { values: [string, string][] }) =>
      stream.values.map((entry: [string, string]) => JSON.parse(entry[1])));
    const errors = rows.filter((row: { outcome: string }) => row.outcome === "error").length;
    const metric = async (name: string) => {
      const selector = `environment=${JSON.stringify(environment)},service=${JSON.stringify(service)},run_id=${JSON.stringify(run.id)}`;
      const data = await query("http://127.0.0.1:9090", "/api/v1/query", {
        query: `sum(increase(${name}{${selector}}[60s]))`, time: String(end / 1000),
      });
      return Number(data.result[0]?.value[1]);
    };
    const totalMetric = await metric("http_requests_total");
    const errorMetric = await metric("http_requests_errors_total");
    const expectedRows = run.kind === "sparse" ? 5 : 10;
    const expectedErrors = run.kind === "symptoms" ? 1 : 0;
    if (rows.length !== expectedRows || errors !== expectedErrors
        || !Number.isFinite(totalMetric) || !Number.isFinite(errorMetric)) {
      throw new Error(`Unexpected live evidence for ${run.kind} minute ${minute}`);
    }
    observations.push({ kind: run.kind, minute, requests: rows.length, errors,
      metricRequests: totalMetric, metricErrors: errorMetric });
  }
}
const wrongRun = await query("http://127.0.0.1:3100", "/loki/api/v1/query_range", {
  query: `{service_name=${JSON.stringify(service)}} | environment=${JSON.stringify(environment)}`
    + ` | service=${JSON.stringify(service)} | run_id="wrong-run" | json | event="request"`,
  start: String(BigInt(startMs) * 1000000n),
  end: String(BigInt(startMs + 60000) * 1000000n), limit: "100",
});
if (wrongRun.result.length !== 0) throw new Error("Cross-run Loki query returned evidence");
console.log(JSON.stringify({ completed: true, runIsolation: true, observations }));
