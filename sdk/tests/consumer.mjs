// Peer for test_consumer_sdks.py; all fixture credentials arrive via stdin.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { EdgeCloudClient, CloudError } from "../typescript/dist/index.js";

const { url, operatorKey, nodeToken, target, command } = JSON.parse(readFileSync(0, "utf8"));
const client = new EdgeCloudClient(url, operatorKey);
const { node_id, device_id, point_id } = target;
assert.deepEqual((await client.listNodes()).map(node => node.node_id), [node_id]);

await assert.rejects(
  client.createCommand(node_id, { ...command, point_id: "42" }),
  error => error instanceof CloudError && error.status === 403,
);
assert.equal((await client.createCommand(node_id, command)).command_id, command.command_id);
assert.equal((await client.getCommand(node_id, command.command_id)).status, "PENDING");
await assert.rejects(
  client.subscribe([{ ...target, point_id: "42" }], () => {}, () => {}),
  error => error instanceof CloudError && error.code === "ACCESS_DENIED",
);

const received = Promise.withResolvers();
// Observe early callback failures even if upload has not returned yet.
received.promise.catch(() => {});
const stream = await client.subscribe([target], received.resolve, received.reject);
try {
  // Simulate the edge via its own identity, only after both consumers are subscribed.
  const upload = await fetch(`${url}/api/v1/nodes/${node_id}/telemetry`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${nodeToken}` },
    body: JSON.stringify({
      spec_version: "1.0", device_id, point_id, name: "motor temperature",
      value: 31.25, quality: "NORMAL", unit: "degC", observed_at: new Date().toISOString(),
    }),
  });
  assert.equal(upload.status, 201);
  const event = await received.promise;
  assert.deepEqual(event, await upload.json());
  assert.deepEqual(await client.getTelemetry(node_id, { device_id, point_id, limit: 1 }), [event]);
  assert.deepEqual(await client.getTelemetry(node_id, { device_id, point_id, order_by: "observed_at" }), [event]);
  assert.deepEqual(await client.listPoints(node_id), [{device_id, point_id, name: event.name, unit: event.unit}]);
  process.stdout.write(JSON.stringify(event));
} finally {
  stream.close();
}
