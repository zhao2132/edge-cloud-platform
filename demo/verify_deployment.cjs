// Exercise the standalone Compose deployment over its real published ports.
// The generated project name, host ports, credentials, and volumes are isolated.
const { execFileSync } = require("node:child_process");
const { createHash, randomBytes, randomUUID } = require("node:crypto");
const net = require("node:net");
const path = require("node:path");
const { isDeepStrictEqual } = require("node:util");

const REPO = path.resolve(__dirname, "..");
const PROJECT = "edge-cloud-smoke-" + randomBytes(6).toString("hex");
const IMAGE = PROJECT + "-runtime:local";
const LABEL = "label=com.docker.compose.project=" + PROJECT;
const env = Object.fromEntries(Object.entries(process.env)
  .filter(([key]) => !key.startsWith("COMPOSE_")));
env.COMPOSE_PROJECT_NAME = PROJECT;
env.COMPOSE_DISABLE_ENV_FILE = "1";
const timescale = process.argv.includes("--timescale");
if (timescale) {
  env.TIMESCALE_ADMIN_PASSWORD = randomBytes(36).toString("hex");
  env.TIMESCALE_APP_PASSWORD = randomBytes(36).toString("hex");
}

const pause = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
let ownsProject = false;
let interrupted = false;
const checks = [];

class CheckError extends Error {}

function verify(condition, message) {
  if (!condition) throw new CheckError(message);
}

function pass(message) {
  checks.push(message);
  console.log("PASS: " + message);
}

// Never emit captured stderr/stdout for commands that may return credentials.
function docker(args, { visible = false, timeout = 60000, label = args[0] } = {}) {
  try {
    return execFileSync("docker", args, {
      cwd: REPO, env, encoding: "utf8", timeout, maxBuffer: 12 * 1024 * 1024,
      stdio: visible ? "inherit" : ["ignore", "pipe", "pipe"], windowsHide: true,
    }) || "";
  } catch {
    throw new CheckError("Docker command failed: " + label);
  }
}

function compose(args, options = {}) {
  return docker(["compose", "-p", PROJECT, "--project-directory", REPO,
    "-f", path.join(REPO, "compose.yaml"),
    ...(timescale ? ["-f", path.join(REPO, "compose.timescale.yaml")] : []),
    ...args], { label: "compose " + args[0], ...options });
}

async function freePort() {
  const socket = net.createServer();
  await new Promise((resolve, reject) => {
    socket.once("error", reject);
    socket.listen(0, "127.0.0.1", resolve);
  });
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  return port;
}

function ownedResources() {
  return [
    docker(["ps", "-aq", "--filter", LABEL]).trim(),
    docker(["volume", "ls", "-q", "--filter", LABEL]).trim(),
    docker(["network", "ls", "-q", "--filter", LABEL]).trim(),
  ].some(Boolean);
}

function imageExists() {
  return Boolean(docker(["image", "ls", "-q", "--filter", "reference=" + IMAGE]).trim());
}

function verifyLocalEngine() {
  const context = docker(["context", "show"]).trim();
  const endpoint = env.DOCKER_HOST || JSON.parse(docker([
    "context", "inspect", context, "--format", "{{json .Endpoints.docker.Host}}",
  ]));
  verify(typeof endpoint === "string" && /^(unix|npipe):\/\//.test(endpoint),
    "Deployment smoke tests require a local Docker engine with loopback port publishing.");
  verify(docker(["info", "--format", "{{.OSType}}"]).trim() === "linux",
    "Deployment smoke tests require Linux containers.");
}

async function poll(probe, description, { timeout = 90000, ready = false } = {}) {
  const deadline = Date.now() + timeout;
  do {
    verify(!interrupted, "Deployment smoke test interrupted.");
    try {
      const result = await probe();
      if (result) return result;
    } catch (error) {
      if (!ready) throw error; // Only startup probes may fail transiently.
    }
    await pause(500);
  } while (Date.now() < deadline);
  throw new CheckError("Timed out waiting for " + description);
}

async function request(base, route, { token, headers = {}, body, method, status, raw = false } = {}) {
  const outgoing = { ...headers };
  if (token) outgoing.Authorization = "Bearer " + token;
  if (body !== undefined) outgoing["Content-Type"] = Buffer.isBuffer(body) ? "audio/wav" : "application/json";
  const response = await fetch(base + route, {
    method: method || (body === undefined ? "GET" : "POST"), headers: outgoing,
    body: Buffer.isBuffer(body) ? body : JSON.stringify(body),
    signal: AbortSignal.timeout(8000), redirect: "error",
  });
  const expected = status === undefined ? response.ok : response.status === status;
  const safeRoute = route.split("?")[0].replace(/\/[0-9a-f-]{36}(?=\/|$)/g, "/<id>");
  verify(expected, safeRoute + " returned unexpected HTTP " + response.status);
  if (raw) return response;
  if (status !== undefined && status >= 400) {
    await response.arrayBuffer();
    return null;
  }
  if (response.status === 204) return null;
  return response.headers.get("content-type")?.includes("application/json")
    ? response.json() : response.text();
}

async function checkTimeSeries(base, viewer, pump, first, admin) {
  const status = () => request(base, "/api/management/history-storage", { headers: admin });
  const archived = () => Number(compose(["exec", "-T", "timescale", "psql", "-qAt",
    "-U", "postgres", "-d", "edgecloud", "-c",
    "SELECT count(*) FROM edge_history.telemetry WHERE record_id >= 1"]));
  await poll(() => archived() > 0, "first TimescaleDB batch");
  const before = archived();
  compose(["stop", "timescale"]);
  try {
    await poll(async () => {
      const state = await status();
      return !state.available && state.pending >= 4;
    }, "staged samples during archive outage");
    await request(base, "/api/v1/nodes/" + pump + "/telemetry/history", { token: viewer, status: 503 });
  } finally {
    compose(["start", "timescale"]);
  }
  await poll(async () => {
    const state = await status();
    return state.available && state.pending < 4 && archived() >= before + 4;
  }, "archive reconnection", { ready: true });
  const page = await request(base, "/api/v1/nodes/" + pump + "/telemetry/history?limit=1", { token: viewer });
  verify(isDeepStrictEqual(page.events[0], first), "Archived event changed during recovery.");
  pass("TimescaleDB outage stages samples, rejects incomplete history and resumes after restart");
}

function readAccess() {
  const access = JSON.parse(compose(["run", "--rm", "--no-deps", "-T", "provision",
    "python", "-m", "deployment.provision", "--show-access"]));
  verify(["admin_username", "admin_password", "viewer_api_key"]
    .every(key => typeof access[key] === "string" && access[key].length > 0),
  "Provisioned browser and viewer credentials are missing.");
  return access;
}

async function signIn(base, access) {
  const response = await request(base, "/api/management/login", {
    headers: { Origin: base }, body: { username: access.admin_username, password: access.admin_password },
    raw: true,
  });
  const session = await response.json();
  const cookie = response.headers.get("set-cookie")?.split(";")[0];
  verify(session.role === "admin" && session.username === access.admin_username &&
    typeof session.csrf_token === "string" && cookie?.startsWith("edge_management_session="),
  "Browser administrator login did not establish a valid session.");
  const headers = { Origin: base, Cookie: cookie, "X-CSRF-Token": session.csrf_token };
  const identity = await request(base, "/api/management/me", { headers });
  verify(identity.role === "admin" && identity.username === access.admin_username,
    "Administrator session could not be read back.");
  return headers;
}

async function getNodes(base, viewer) {
  const nodes = await request(base, "/api/nodes", { token: viewer });
  const pump = nodes.find(node => node.name.includes("Pump station"));
  const bike = nodes.find(node => node.name.includes("Bicycle gateway"));
  verify(nodes.length === 2 && pump && bike && pump.node_id !== bike.node_id,
    "Expected exactly two distinct provisioned nodes.");
  return { pump: pump.node_id, bike: bike.node_id };
}

async function recent(base, viewer, node) {
  return request(base, "/api/v1/nodes/" + node + "/telemetry?limit=10", { token: viewer });
}

async function verifyTelemetry(base, viewer, nodes) {
  const [pump, bike] = await poll(async () => {
    const records = await Promise.all([recent(base, viewer, nodes.pump), recent(base, viewer, nodes.bike)]);
    return records.every(events => ["1001", "1002"].every(id => events.some(event => event.point_id === id)))
      ? records : null;
  }, "both points of each node");
  verify(pump.some(event => event.point_id === "1001" && event.unit === "°C") &&
    bike.some(event => event.point_id === "1001" && event.unit === "%") &&
    bike.some(event => event.point_id === "1002" && typeof event.value === "boolean"),
  "Pump and bicycle telemetry did not preserve distinct units and value types.");
}

async function verifyPrompt(base, admin, nodes, viewer) {
  const route = "/api/management/nodes/" + nodes.bike + "/files/bike-prompt";
  const state = () => request(base, route, {headers: admin});
  await poll(async () => (await state()).supported, "bicycle file capability");
  const audio = Buffer.alloc(1644);
  audio.write("RIFF");
  audio.writeUInt32LE(audio.length - 8, 4);
  audio.write("WAVEfmt ", 8);
  audio.writeUInt32LE(16, 16);
  audio.writeUInt16LE(1, 20);
  audio.writeUInt16LE(1, 22);
  audio.writeUInt32LE(8000, 24);
  audio.writeUInt32LE(16000, 28);
  audio.writeUInt16LE(2, 32);
  audio.writeUInt16LE(16, 34);
  audio.write("data", 36);
  audio.writeUInt32LE(audio.length - 44, 40);
  randomBytes(16).copy(audio, 44);
  const digest = createHash("sha256").update(audio).digest("hex");
  const target = route + "/" + randomUUID();
  await request(base, target.replace("/management/", "/v1/"), {
    method: "PUT", token: viewer, body: audio, status: 403,
  });
  const job = await request(base, target, {headers: admin, method: "PUT", body: audio});
  verify(job.sha256 === digest && job.status === "PENDING", "Wrong uploaded WAV manifest.");
  await poll(async () => {
    const report = await state();
    return report.installed?.sha256 === digest && report.items[0]?.status === "APPLIED";
  }, "bicycle verified installation");
  const replay = await request(base, target, {headers: admin, method: "PUT", body: audio});
  verify(replay.version === job.version && replay.status === "APPLIED", "Upload retry created a new task.");
  pass("authenticated bicycle sound delivery, verification and idempotent upload");
  return {route, digest};
}

async function verifyStoredPrompt(base, headers, {route, digest}) {
  const report = await request(base, route, {headers});
  const code = [
    "import sqlite3, hashlib",
    "from deployment.common import Paths",
    "db = sqlite3.connect(Paths().bike_state.as_uri() + '?mode=ro', uri=True)",
    "print(hashlib.sha256(db.execute('SELECT audio FROM bike_prompt').fetchone()[0]).hexdigest())",
  ].join("\n");
  const stored = compose(["exec", "-T", "bike", "python", "-c", code]).trim();
  verify(stored === digest && report.installed?.sha256 === digest && report.items.length === 1 &&
    report.items[0].status === "APPLIED", "Bicycle prompt or receipt changed after recreation.");
  pass("cloud delivery history and exact installed bicycle audio survive container recreation");
}

function queuedSamples(kind) {
  const code = [
    "import json, sqlite3, sys",
    "from deployment.common import Paths",
    "path = getattr(Paths(), sys.argv[1] + '_state')",
    "db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)",
    "rows = db.execute('SELECT payload FROM telemetry_outbox ORDER BY sequence LIMIT 32')",
    "print(json.dumps([json.loads(row[0]) for row in rows]))",
  ].join("\n");
  return JSON.parse(compose(["exec", "-T", kind, "python", "-c", code, kind]));
}

async function interruptCloud() {
  const container = compose(["ps", "-q", "cloud"]).trim();
  verify(/^[a-f0-9]{12,64}$/.test(container), "Expected a single isolated cloud container.");
  docker(["pause", container]);
  try {
    const backlog = {};
    for (const kind of ["pump", "bike"]) {
      // Wait for more than one pair so a request in flight at pause cannot satisfy this check.
      backlog[kind] = await poll(() => {
        const samples = queuedSamples(kind);
        return samples.length >= 4 ? samples : null;
      }, kind + " offline readings", { timeout: 45000 });
    }
    compose(["stop", "pump", "bike"]);
    return backlog;
  } finally {
    docker(["unpause", container]);
  }
}

async function verifyReplay(base, viewer, nodes, backlog) {
  for (const [kind, samples] of Object.entries(backlog)) {
    const history = "/api/v1/nodes/" + nodes[kind] + "/telemetry/history?limit=1000";
    await poll(async () => {
      const { events } = await request(base, history, { token: viewer });
      return samples.every(({ sample_id, ...reading }) => {
        const matches = events.filter(event =>
          Object.entries(reading).every(([field, value]) => event[field] === value));
        verify(matches.length <= 1, "Duplicate offline observation after restart.");
        return matches.length === 1;
      });
    }, kind + " offline replay");
    const remaining = queuedSamples(kind);
    verify(samples.every(saved => !remaining.some(row => row.sample_id === saved.sample_id)),
      "Acknowledged telemetry is still queued.");
  }
}

// Only live events after subscription acknowledgement count; no history is replayed.
async function liveStream(base, token, nodes) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(base.replace(/^http/, "ws") + "/api/v1/stream");
    const targets = Object.values(nodes).map(node_id => ({ node_id, device_id: "101", point_id: "1001" }));
    const wanted = new Set(targets.map(target => target.node_id));
    const events = new Map();
    let subscribed = false;
    let finished = false;
    const timer = setTimeout(() => finish("WebSocket telemetry timed out."), 20000);

    function finish(message) {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      try { socket.close(); } catch {}
      if (message) reject(new CheckError(message));
      else resolve(events);
    }

    socket.addEventListener("open", () => {
      socket.send(JSON.stringify({ type: "authenticate", api_key: token }));
      socket.send(JSON.stringify({ type: "subscribe", targets }));
    });
    socket.addEventListener("message", message => {
      try {
        const event = JSON.parse(message.data);
        if (event.type === "subscribed") subscribed = true;
        if (event.type === "error") return finish("WebSocket returned an error frame.");
        if (subscribed && event.type === "telemetry" && wanted.has(event.node_id) &&
            event.device_id === "101" && event.point_id === "1001") {
          events.set(event.node_id, event);
          if (events.size === wanted.size) finish();
        }
      } catch {
        finish("WebSocket returned an invalid message.");
      }
    });
    socket.addEventListener("error", () => finish("WebSocket handshake or connection failed."));
    socket.addEventListener("close", () => finish("WebSocket closed before both live points arrived."));
  });
}

function commandBody(value) {
  return {
    command_id: randomUUID(), kind: "write_tag", collector_id: "101", tag_id: "1001",
    value, ttl_seconds: 60,
  };
}

function commandRoute(node) {
  return "/api/nodes/" + node + "/commands";
}

async function writePump(base, operator, node, value) {
  const body = commandBody(value);
  const route = commandRoute(node);
  const created = await request(base, route, { token: operator, body, status: 201 });
  verify(created.command_id === body.command_id, "The command acknowledgement changed its identifier.");
  const receipt = await poll(async () => {
    const result = await request(base, route + "/" + body.command_id, { token: operator });
    verify(!["FAILED", "UNKNOWN", "EXPIRED", "CANCELLED"].includes(result.status),
      "The simulated pump command did not succeed.");
    return result.status === "SUCCEEDED" ? result : null;
  }, "pump command readback", { timeout: 45000 });
  verify(receipt.result?.observed_value === value && receipt.result?.code === "READBACK_MATCHED",
    "The command did not return a matching device readback.");
  return receipt;
}

async function alarms(base, viewer, node, state) {
  return request(base, "/api/v1/nodes/" + node + "/alarms?device_id=101&point_id=1001&status=" + state,
    { token: viewer });
}

function verifyReport(report) {
  verify(report.windows.length === 97 && report.windows.flatMap(window => window.evidence).length === 291,
    "The seeded maintenance report did not retain the expected 97 windows and 291 point evidence rows.");
  verify(report.quality.reduce((sum, row) => sum + row.raw_count, 0) === 2157 &&
    report.quality.reduce((sum, row) => sum + row.clean_count, 0) === 2112,
  "The maintenance report did not preserve the expected raw and clean counts.");
  verify(report.windows[0].score === 100 && report.windows.at(-1).score === 0 &&
    report.windows.some(window => window.status === "HIGH_RISK"),
  "The seeded health assessment did not show the expected degradation.");
}

async function run() {
  verify(Number(process.versions.node.split(".")[0]) >= 22 && typeof WebSocket === "function",
    "Node.js 22.12+ with built-in WebSocket support is required.");
  verifyLocalEngine();
  env.CLOUD_PORT = String(await freePort());
  do { env.MAINTENANCE_PORT = String(await freePort()); } while (env.MAINTENANCE_PORT === env.CLOUD_PORT);
  const base = "http://127.0.0.1:" + env.CLOUD_PORT;
  const maintenance = "http://127.0.0.1:" + env.MAINTENANCE_PORT;
  console.log("Isolated Compose smoke project: " + PROJECT);
  compose(["config", "--quiet"]);
  verify(!ownedResources() && !imageExists(), "The generated Compose test project already exists.");
  ownsProject = true;
  compose(["up", "-d", "--build"], { visible: true, timeout: 420000 });
  await poll(() => request(base, "/health"), "cloud startup", { ready: true });

  // The runtime image must be usable on its own, without private source or host environments.
  compose(["exec", "-T", "cloud", "python", "-c", [
    "import importlib.util, os",
    "from pathlib import Path",
    "assert os.getuid() == 10001",
    "assert not Path('/app/edge').exists() and not Path('/app/cloud/.env').exists()",
    "assert importlib.util.find_spec('bluebird_sdk') is None",
    "assert Path('/app/sdk/typescript/dist/index.js').is_file()",
  ].join("\n")]);
  pass("fresh image builds; runtime is non-root and independent of BlueBird source");

  const report = await poll(() => request(maintenance, "/api/report"), "maintenance initialization",
    { ready: true, timeout: 240000 });
  verifyReport(report);
  verify((await request(maintenance, "/")).includes('href="/comparison"'), "Comparison link is missing.");
  const comparison = await request(maintenance, "/api/comparison");
  verify(comparison.synthetic === true && comparison.schema === "pump-comparison-v1" &&
    comparison.scenarios.outage.metrics.gap_3.events === comparison.settings.runs &&
    (await request(maintenance, "/comparison")).includes("/comparison.js") &&
    (await request(maintenance, "/comparison.js")).includes("/api/comparison") &&
    (await request(maintenance, "/comparison.css")).length > 100, "Pump comparison assets are missing.");
  pass("independent maintenance analysis and dashboard");

  const access = readAccess();
  const viewer = access.viewer_api_key;
  const initial = await getNodes(base, viewer);
  await verifyTelemetry(base, viewer, initial);
  verify(/<html\b/i.test(await request(base, "/monitor/")), "Live monitor HTML is missing.");
  verify(/<html\b/i.test(await request(base, "/manage/")), "Management HTML is missing.");
  verify((await request(base, "/monitor/sdk/index.js")).length > 100, "Browser SDK is missing.");
  const preStream = await liveStream(base, viewer, initial);
  verify(preStream.size === 2, "Both nodes must produce live data.");
  pass("pump and bicycle protocols, web assets and real WebSocket subscriptions");

  const admin = await signIn(base, access);
  const prompt = await verifyPrompt(base, admin, initial, viewer);
  const storage = await request(base, "/api/management/history-storage", { headers: admin });
  verify(storage.backend === (timescale ? "timescaledb" : "sqlite") && storage.available,
    "The management website reported the wrong history store.");
  const operatorBody = {
    name: "Compose smoke operator", role: "operator",
    grants: [{ node_id: initial.pump, collector_id: "101", tag_id: "1001", can_write: true }],
  };
  await request(base, "/api/management/api-keys", {
    headers: { Origin: base, Cookie: admin.Cookie }, body: operatorBody, status: 403,
  });
  const operator = await request(base, "/api/management/api-keys", {
    headers: admin, body: operatorBody, status: 201,
  });
  verify(typeof operator.api_key === "string" && operator.role === "operator", "Operator key was not created.");
  await request(base, commandRoute(initial.pump), { token: viewer, body: commandBody(31), status: 403 });
  await request(base, commandRoute(initial.bike), { token: operator.api_key, body: commandBody(31), status: 403 });
  const pumpApi = "/api/v1/nodes/" + initial.pump;
  const allowed = await request(base, pumpApi + "/points", { token: operator.api_key });
  verify(allowed.length === 1 && allowed[0].device_id === "101" && allowed[0].point_id === "1001",
    "Monitoring catalog must include only the operator's granted point.");
  await request(base, "/api/v1/nodes/" + initial.bike + "/points", { token: operator.api_key, status: 403 });
  pass("browser login, CSRF verification, scoped operator and read-only viewer authorization");

  const receipt = await writePump(base, operator.api_key, initial.pump, 31);
  const active = await poll(async () => {
    const incidents = await alarms(base, viewer, initial.pump, "ACTIVE");
    return incidents.find(incident => incident.opened_value === 31);
  }, "high-temperature alarm");
  const firstHistory = await request(base, "/api/v1/nodes/" + initial.pump + "/telemetry/history?limit=1",
    { token: viewer });
  verify(firstHistory.events.length === 1, "Persistent history is missing.");
  pass("authorized device write, physical simulator readback and threshold alarm");
  if (timescale) await checkTimeSeries(base, viewer, initial.pump, firstHistory.events[0], admin);

  // Re-create the containers, keeping the original named volumes.
  const backlog = await interruptCloud();
  compose(["down"], { visible: true, timeout: 90000 });
  compose(["up", "-d", "--no-build"], { visible: true, timeout: 180000 });
  await poll(() => request(base, "/health"), "cloud after restart", { ready: true });
  const restoredReport = await poll(() => request(maintenance, "/api/report"), "persisted maintenance report",
    { ready: true });
  verify(isDeepStrictEqual(restoredReport, report), "The completed maintenance report changed after restart.");
  const restoredAccess = readAccess();
  verify(Object.keys(access).every(key => restoredAccess[key] === access[key]),
    "Initial browser/viewer credentials changed after restart.");
  const restored = await getNodes(base, restoredAccess.viewer_api_key);
  verify(restored.pump === initial.pump && restored.bike === initial.bike, "Node identities changed after restart.");
  await verifyReplay(base, viewer, restored, backlog);
  pass("pump and bicycle retain offline samples across recreation and replay each observation once");
  const latest = await request(base, pumpApi + "/telemetry?device_id=101&point_id=1001&order_by=observed_at&limit=1",
    { token: operator.api_key });
  verify(latest.length === 1 && latest[0].value === 31 && latest[0].point_id === "1001",
    "The monitor lost the latest pump observation after replay.");
  pass("scoped point catalog and latest observed value after replay");
  const restoredAdmin = await signIn(base, restoredAccess);
  await verifyStoredPrompt(base, restoredAdmin, prompt);
  const restoredReceipt = await request(base, commandRoute(initial.pump) + "/" + receipt.command_id,
    { token: operator.api_key });
  verify(restoredReceipt.status === "SUCCEEDED" && restoredReceipt.result?.observed_value === 31,
    "The device receipt or operator access was lost after restart.");
  const restoredHistory = await request(base, "/api/v1/nodes/" + initial.pump + "/telemetry/history?limit=1",
    { token: viewer });
  verify(restoredHistory.events[0]?.event_id === firstHistory.events[0].event_id,
    "Historical telemetry changed after restart.");
  const restoredStream = await liveStream(base, viewer, restored);
  verify(restoredStream.get(initial.pump)?.value === 31 && restoredStream.get(initial.bike)?.unit === "%",
    "Persisted pump register or newly emitted bicycle telemetry was lost after restart.");
  const restoredIncidents = await alarms(base, viewer, initial.pump, "ACTIVE");
  verify(restoredIncidents.some(incident => incident.incident_id === active.incident_id),
    "The active alarm was lost after restart.");
  pass("container recreation preserves nodes, keys, report, history, receipts, alarms and simulator state");

  await writePump(base, operator.api_key, initial.pump, 25);
  await poll(async () => {
    const incidents = await alarms(base, viewer, initial.pump, "RESOLVED");
    return incidents.find(incident => incident.incident_id === active.incident_id && incident.resolved_value === 25);
  }, "alarm recovery");
  await request(base, "/api/management/api-keys/" + operator.key_id + "/revoke", {
    headers: restoredAdmin, method: "POST",
  });
  await request(base, "/api/nodes", { token: operator.api_key, status: 401 });
  pass("restarted stack remains controllable; alarm recovery and API-key revocation work");
}

function cleanup() {
  if (!ownsProject) return;
  compose(["down", "--volumes", "--remove-orphans"], { visible: true, timeout: 90000 });
  if (imageExists()) docker(["image", "rm", IMAGE], { visible: true });
  verify(!ownedResources() && !imageExists(), "Some isolated test resources remain.");
  pass("only the generated test project, its volumes, networks and image were removed");
}

async function main() {
  // A normal failure or interactive interrupt attempts scoped cleanup. The
  // CI runner itself is isolated in the event of an unavoidable hard kill.
  const interrupt = () => { interrupted = true; };
  process.on("SIGINT", interrupt);
  process.on("SIGTERM", interrupt);
  let failed = false;
  try {
    await run();
    verify(!interrupted, "Deployment smoke test interrupted.");
  } catch (error) {
    failed = true;
    // Unanticipated exceptions may contain response contents or credentials.
    console.error("FAIL: " + (error instanceof CheckError ? error.message : "Unexpected deployment verification error."));
    if (ownsProject) {
      try { compose(["ps", "-a"], { visible: true }); } catch {}
      // Service startup logs are intentionally credential-free.
      try { compose(["logs", "--tail", "40", "cloud", "provision", "pump", "bike", "maintenance"],
        { visible: true }); } catch {}
    }
  } finally {
    try { cleanup(); }
    catch {
      failed = true;
      console.error("Unable to fully clean isolated project " + PROJECT + "; inspect it before removing resources.");
    }
    process.removeListener("SIGINT", interrupt);
    process.removeListener("SIGTERM", interrupt);
  }
  if (failed) process.exitCode = 1;
  else console.log("All " + checks.length + " deployment checks passed.");
}

main();
