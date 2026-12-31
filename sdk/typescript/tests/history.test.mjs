import { test } from "node:test";
import assert from "node:assert/strict";
import { EdgeCloudClient } from "../dist/index.js";

const node = "0c4427f7-5d9b-4f4b-a88e-70a28ddbf5c1";
const device = "18446744073709551615", point = "1001";
const after = "9007199254740993", last = "9007199254740995", through = "9223372036854775807";
const event = (id, changes = {}) => ({
  node_id: node, device_id: device, point_id: point, type: "telemetry", spec_version: "1.0",
  event_id: id, name: "vibration", value: 2.4, quality: "NORMAL", unit: "mm/s",
  observed_at: "2026-12-03T10:00:00Z", received_at: "2026-12-03T10:00:01Z", ...changes,
});

test("history paging preserves exact cursor, observation time and authentication", async t => {
  const calls = [];
  const initial = { events: [event(last)], next_cursor: last, through, has_more: true };
  const final = { events: [], next_cursor: through, through, has_more: false };
  const previous = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    calls.push({url: new URL(url), options});
    return Response.json(calls.length === 1 ? initial : final);
  };
  t.after(() => { globalThis.fetch = previous; });
  const client = new EdgeCloudClient("http://127.0.0.1", "test-key");
  const filters = { device_id: device, point_id: "01001", observed_from: "2026-12-03T03:00:00.123456-06:00",
    observed_before: new Date("2026-12-04T00:00:00Z"), limit: 1000 };
  assert.deepEqual(await client.getHistoryPage(node, {...filters, after}), initial);
  assert.deepEqual(await client.getHistoryPage(node, {...filters, after: last, through}), final);
  assert.equal(calls.length, 2);
  for (const {url, options} of calls) {
    assert.equal(url.pathname, "/api/v1/nodes/" + node + "/telemetry/history");
    assert.equal(url.searchParams.get("device_id"), device);
    assert.equal(url.searchParams.get("point_id"), point);
    assert.equal(url.searchParams.get("observed_from"), "2026-12-03T09:00:00.123456Z");
    assert.equal(url.searchParams.get("observed_before"), "2026-12-04T00:00:00.000000Z");
    assert.equal(url.searchParams.get("limit"), "1000");
    assert.equal(options.headers.Authorization, "Bearer test-key");
    assert.equal(options.method, "GET");
  }
  assert.equal(calls[0].url.searchParams.get("after"), after);
  assert.ok(!calls[0].url.searchParams.has("through"));
  assert.equal(calls[1].url.searchParams.get("after"), last);
  assert.equal(calls[1].url.searchParams.get("through"), through);
});

test("invalid history inputs and an inconsistent page cannot advance a checkpoint", async t => {
  const original = globalThis.fetch;
  let response, requests = 0;
  globalThis.fetch = async () => {
    requests++;
    return Response.json(response);
  };
  t.after(() => { globalThis.fetch = original; });
  const client = new EdgeCloudClient("http://127.0.0.1", "test-key");
  for (const query of [
    {after: 1}, {after: "-1"}, {after: "9223372036854775808"}, {after: "2", through: "1"},
    {limit: 1001}, {limit: true}, {device_id: "101"}, {observed_from: "2026-12-03T09:00:00"},
    {observed_from: "2026-02-30T09:00:00Z"}, {observed_from: new Date(NaN)},
    {observed_from: "2026-12-03T09:00:00.123457Z", observed_before: "2026-12-03T09:00:00.123456Z"},
  ]) assert.throws(() => client.getHistoryPage(node, query), { code: "INVALID_ARGUMENT" });
  assert.equal(requests, 0);
  for (const changes of [
    {through: "9223372036854775806"}, {next_cursor: last}, {has_more: true, events: []},
    {events: [event(last, {value: null})]}, {events: [event(last, {quality: "bad"})]},
    {events: [event(last, {observed_at: "invalid"})]},
    {has_more: "false"}, {events: [event(last), event("9007199254740994")]},
    {events: [event(after)]}, {events: [event(last, {node_id: "not-requested"})]},
    {events: [event(last, {point_id: "1002"})]},
  ]) {
    response = {events: [event(last)], through, next_cursor: through, has_more: false, ...changes};
    await assert.rejects(client.getHistoryPage(node, {after, through, device_id: device, point_id: point}),
      {code: "INVALID_RESPONSE"});
  }
});
