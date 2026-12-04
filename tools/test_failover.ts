/** Live Step 15 check against the local HAProxy/PostgreSQL stack. */

const compose = ["docker", "compose", "-f", "infrastructure/platform-failover.compose.yml",
  "-p", "cha-bagan-failover"];
const base = "http://127.0.0.1:18080";

function check(value: unknown, message: string): asserts value {
  if (!value) throw new Error(message);
}

async function command(args: string[]): Promise<string> {
  const child = Bun.spawn(args, { stdout: "pipe", stderr: "pipe" });
  const [stdout, stderr, code] = await Promise.all([
    new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited,
  ]);
  if (code !== 0) throw new Error(`${args[0]} ${args[1]} failed: ${stderr.trim()}`);
  return stdout.trim();
}

async function request(path: string, init?: RequestInit): Promise<Response> {
  return fetch(`${base}${path}`, { ...init, signal: AbortSignal.timeout(15_000) });
}

async function ready(expected?: string): Promise<Response> {
  for (let attempt = 0; attempt < 40; attempt++) {
    try {
      const response = await request("/readyz");
      if (response.status === 200 && (!expected || response.headers.get("x-served-by") === expected)) {
        return response;
      }
    } catch { /* HAProxy may still be starting or marking a backend down. */ }
    await Bun.sleep(500);
  }
  throw new Error(`HAProxy readiness did not converge${expected ? ` on ${expected}` : ""}`);
}

async function run(): Promise<void> {
  check(Bun.env.CHA_BAGAN_PG_PASSWORD_FILE, "Set CHA_BAGAN_PG_PASSWORD_FILE first");
  await command([...compose, "up", "-d", "--build"]);
  await ready();
  const readyBackends = new Set<string>();
  for (let attempt = 0; attempt < 40 && readyBackends.size < 2; attempt++) {
    const response = await request("/readyz");
    if (response.status === 200) readyBackends.add(response.headers.get("x-served-by") ?? "");
    await Bun.sleep(250);
  }
  check(readyBackends.has("api-1") && readyBackends.has("api-2"),
    "both API backends did not become ready before intake");

  const ids = Object.fromEntries(await Promise.all(
    ["api-1", "api-2", "worker", "haproxy"].map(async service =>
      [service, await command([...compose, "ps", "-q", service])]),
  ));
  for (const service of ["api-1", "api-2", "worker"]) {
    check(ids[service], `${service} container is missing`);
    const ports = JSON.parse(await command(["docker", "inspect", ids[service], "--format",
      "{{json .NetworkSettings.Ports}}"]));
    check(Object.values(ports).every(value => value === null), `${service} has a published port`);
  }
  const worker = JSON.parse(await command(["docker", "inspect", ids.worker, "--format",
    "{{json .State.Running}}"]));
  check(worker === true, "separate worker process is not running");
  const proxyPorts = JSON.parse(await command(["docker", "inspect", ids.haproxy, "--format",
    "{{json .NetworkSettings.Ports}}"]));
  check(proxyPorts["8080/tcp"]?.[0]?.HostIp === "127.0.0.1", "HAProxy is not loopback-bound");

  const key = `step15-${crypto.randomUUID()}`;
  const body = JSON.stringify({ dataset_ref: "corrected/scenario-A.compact.json" });
  const submit = () => request("/api/v1/runs", {
    method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": key }, body,
  });
  let first = await submit();
  check(first.status === 202, `first intake failed: ${first.status}`);
  const original = await first.json();
  check(original.pipeline?.remediation_enabled === false,
    "real remediation became enabled");
  const firstNode = first.headers.get("x-served-by");
  check(firstNode === "api-1" || firstNode === "api-2", "HAProxy did not identify first backend");

  let otherNode: string | null = null;
  for (let attempt = 0; attempt < 8; attempt++) {
    const duplicate = await submit();
    check(duplicate.status === 202, `duplicate intake failed: ${duplicate.status}`);
    const replay = await duplicate.json();
    check(replay.id === original.id && replay.incident_id === original.incident_id &&
      replay.replayed === true, "cross-instance duplicate created another run");
    otherNode = duplicate.headers.get("x-served-by");
    if (otherNode !== firstNode) break;
  }
  check(otherNode !== firstNode && otherNode !== null, "both API backends were not observed");

  const history = await request(`/api/v1/history/${original.incident_id}`);
  check(history.status === 200, "incident history unavailable before failover");
  const initialEvents = (await history.json()).items;
  check(initialEvents.filter((event: { event_type: string }) =>
    event.event_type === "incident_detected").length === 1,
  "duplicate intake created more than one incident event");

  const raceKey = `step15-race-${crypto.randomUUID()}`;
  const raceSubmit = () => request("/api/v1/runs", {
    method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": raceKey }, body,
  });
  const raceResponses = await Promise.all([raceSubmit(), raceSubmit()]);
  check(raceResponses.every(response => response.status === 202),
    "concurrent duplicate intake failed");
  const [raceA, raceB] = await Promise.all(raceResponses.map(response => response.json()));
  check(raceA.id === raceB.id && raceA.incident_id === raceB.incident_id &&
    [raceA.replayed, raceB.replayed].filter(Boolean).length === 1,
  "concurrent duplicate created more than one run");

  const effectKey = `step15-effect-${crypto.randomUUID()}`;
  const probe = (container: string, operation: string, ...args: string[]) =>
    command(["docker", "exec", ids[container], "python", "tools/probe_simulated_effect.py",
      operation, original.incident_id, effectKey, ...args]);
  let workerPaused = false;
  let apiKilled = false;
  let killRestored = false;
  try {
    await command([...compose, "stop", "worker"]);
    workerPaused = true;
    const prepared = JSON.parse(await probe("api-2", "prepare"));
    const reservations = await Promise.all([
      probe("api-1", "reserve", String(prepared.version)),
      probe("api-2", "reserve", String(prepared.version)),
    ]);
    const duplicateEffects = reservations.map(value => JSON.parse(value));
    check(duplicateEffects.every(value => value.status === "pending") &&
      duplicateEffects.filter(value => value.replayed).length === 1 &&
      duplicateEffects.every(value => value.effect_key === prepared.effect_key),
    "cross-container duplicate effect reservation was not idempotent");

    await command(["docker", "kill", ids["api-1"]]);
    apiKilled = true;
    await command([...compose, "start", "worker"]);
    workerPaused = false;
    await Bun.sleep(5000);
    await ready("api-2");
    for (let attempt = 0; attempt < 8; attempt++) {
      const state = await request(`/api/v1/incidents/${original.incident_id}`);
      check(state.status === 200 && state.headers.get("x-served-by") === "api-2",
        "incident read failed over to an unavailable backend");
      check((await state.json()).incident_id === original.incident_id,
        "incident state disappeared after API kill");
    }
    const replay = await submit();
    check(replay.status === 202 && replay.headers.get("x-served-by") === "api-2",
      "duplicate submission failed after API kill");
    const replayed = await replay.json();
    check(replayed.replayed === true && replayed.id === original.id,
      "idempotency state disappeared after API kill");
    let effectApplied = false;
    let lastEffectStatus: unknown = null;
    for (let attempt = 0; attempt < 30; attempt++) {
      const status = JSON.parse(await probe("worker", "status"));
      lastEffectStatus = status;
      if (status.admissions === 1 && status.outbox.length === 1 &&
          status.outbox[0] === "acked" && status.execution === "applied" &&
          status.action_events === 1 && status.effects === 1) {
        effectApplied = true;
        break;
      }
      await Bun.sleep(1000);
    }
    check(effectApplied, `independent worker effect mismatch: ${JSON.stringify(lastEffectStatus)}`);
    await probe("api-2", "restore");
    killRestored = true;
    await probe("worker", "cleanup");
  } finally {
    if (workerPaused) await command([...compose, "start", "worker"]);
    if (apiKilled) await command([...compose, "up", "-d", "api-1"]);
    if (!killRestored) await probe("api-2", "restore");
  }
  await ready();
  console.log(`PASS failover: ${firstNode} and ${otherNode} served one incident; ` +
    `api-2 preserved ${original.incident_id} after api-1 kill; ` +
    `one durable simulated effect; worker separate; ports loopback-only`);
}

await run();
