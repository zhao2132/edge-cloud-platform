import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { CloudError, EdgeCloudClient } from "../dist/index.js";

const node = "0c4427f7-5d9b-4f4b-a88e-70a28ddbf5c1";
const point = { node_id: node, device_id: "18446744073709551615", point_id: "1001" };
const key = "local-test-only-credential";

test("requires an origin and secure transport outside loopback", () => {
  for (const origin of ["http://example.com", "http://127.0.0.1.example.com", "https://a.test?key=x",
                        "https://user@a.test", "https://a.test/subpath"]) {
    assert.throws(() => new EdgeCloudClient(origin, key), { code: "INVALID_ARGUMENT" });
  }
  new EdgeCloudClient("http://[::1]:18000", key);
  new EdgeCloudClient("https://factory.example", key);
});

test("a failed write is neither retried nor redirected and preserves resource IDs", async t => {
  const seen = [];
  const server = createServer(async (req, res) => {
    let text = "";
    for await (const chunk of req) text += chunk;
    seen.push({ method: req.method, path: req.url, body: text, key: req.headers.authorization });
    res.writeHead(307, { Location: "/unexpected" });
    res.end();
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => new Promise(resolve => server.close(resolve)));
  const client = new EdgeCloudClient("http://127.0.0.1:" + server.address().port, key);
  const command = { command_id: crypto.randomUUID(), device_id: point.device_id, point_id: point.point_id, value: 30 };
  assert.throws(() => client.createCommand(node, { ...command, value: 2 ** 53 }), { code: "INVALID_ARGUMENT" });
  assert.throws(() => client.createCommand(node, { ...command, command_id: undefined }), { code: "INVALID_ARGUMENT" });
  await assert.rejects(client.createCommand(node, command), { code: "TRANSPORT_ERROR" });
  assert.equal(seen.length, 1);
  assert.equal(seen[0].key, "Bearer " + key);
  assert.equal(seen[0].path, "/api/nodes/" + node + "/commands");
  assert.deepEqual(JSON.parse(seen[0].body), {
    command_id: command.command_id, kind: "write_tag", collector_id: point.device_id, tag_id: point.point_id, value: 30,
  });
});

test("abort during handshake and revocation after acknowledgement settle different consumers", async t => {
  const sockets = [];
  class FakeSocket {
    static CLOSING = 2;
    readyState = 1;
    sent = [];
    constructor(url) { this.url = String(url); sockets.push(this); }
    send(message) { this.sent.push(JSON.parse(message)); }
    close() { this.readyState = 3; }
    receive(packet) { this.onmessage({ data: JSON.stringify(packet) }); }
  }
  const original = globalThis.WebSocket;
  globalThis.WebSocket = FakeSocket;
  t.after(() => { globalThis.WebSocket = original; });
  const client = new EdgeCloudClient("http://127.0.0.1", key);
  const abort = new AbortController();
  const pending = client.subscribe([point], assert.fail, assert.fail, abort.signal);
  abort.abort();
  await assert.rejects(pending, { code: "CANCELLED" });
  assert.equal(sockets[0].readyState, 3);

  const errors = [];
  const subscribed = client.subscribe([point], assert.fail, e => errors.push(e));
  const socket = sockets[1];
  socket.onopen();
  assert.equal(socket.url, "ws://127.0.0.1/api/v1/stream");
  assert.deepEqual(socket.sent, [{ type: "authenticate", api_key: key }, { type: "subscribe", targets: [point] }]);
  socket.receive({ type: "subscribed", spec_version: "1.0", mode: "live", targets: [point] });
  const sub = await subscribed;
  socket.receive({ type: "error", code: "AUTHENTICATION_FAILED", message: "Revoked" });
  sub.close();
  assert.equal(errors.length, 1);
  assert.ok(errors[0] instanceof CloudError);
  assert.equal(errors[0].code, "AUTHENTICATION_FAILED");
  assert.equal(socket.readyState, 3);
});

test("reject mismatched responses before updating the monitor", async t => {
  const client = new EdgeCloudClient("http://127.0.0.1", key);
  const previous = {fetch: globalThis.fetch, WebSocket: globalThis.WebSocket};
  t.after(() => Object.assign(globalThis, previous));
  const wrong = { ...point, point_id: "42", event_id: "1", type: "telemetry", spec_version: "1.0",
    name: "speed", value: 7, quality: "NORMAL", observed_at: "2026-12-30T10:00:00Z", received_at: "2026-12-30T10:00:01Z" };
  globalThis.fetch = async () => Response.json([wrong]);
  assert.throws(() => client.getTelemetry(node, { order_by: "observed_at" }), { code: "INVALID_ARGUMENT" });
  await assert.rejects(client.getTelemetry(node, point), { code: "INVALID_RESPONSE" });
  assert.throws(() => client.subscribe([point, {...point, point_id:"01001"}], assert.fail, assert.fail),
    { code: "INVALID_ARGUMENT" });
  let socket;
  globalThis.WebSocket = class {
    static CLOSING = 2;
    readyState = 1;
    constructor() { socket = this; }
    send() {}
    close() { this.readyState = 3; }
    receive(packet) { this.onmessage({ data: JSON.stringify(packet) }); }
  };
  const errors = [], events = [];
  const subscribed = client.subscribe([point], event => events.push(event), error => errors.push(error));
  socket.onopen();
  socket.receive({ type:"subscribed", spec_version:"1.0", mode:"live", targets:[point] });
  await subscribed;
  socket.receive(wrong);
  assert.equal(socket.readyState, 3);
  assert.equal(errors[0].code, "INVALID_RESPONSE");
  assert.deepEqual(events, []);
});
