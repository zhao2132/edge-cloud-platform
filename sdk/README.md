# Cloud consumer SDKs

Use the Python or TypeScript client to read nodes and telemetry, subscribe to new readings, or submit a scoped write to the cloud. Use a consumer API key with the node and point grants your application needs. A viewer can read and subscribe. An operator also needs a write grant to create commands.

For language-independent message examples, credential roles, delivery guarantees and the edge command lifecycle, see the [edge–cloud protocol 1.0](../docs/protocol-v1.md).

## Python

With Python 3.11 or newer, install from the repository root into your application's virtual environment:

```sh
python -m pip install ./sdk/python
```

```python
import os
from edge_node_cloud import CloudClient

client = CloudClient(os.environ["CLOUD_URL"], os.environ["CLOUD_CONSUMER_KEY"])
node = os.environ["CLOUD_NODE_ID"]
target = {"node_id": node, "device_id": "101", "point_id": "1001"}
recent = client.query_telemetry(node, device_id="101", point_id="1001", limit=5)
with client.subscribe([target]) as stream:
    for reading in stream:
        print(reading["observed_at"], reading["value"], reading["quality"])
```

## TypeScript

Build with Node 22.12+ and npm from the repository root. Install the resulting tarball into your consumer application with `npm install /path/to/edge-node-cloud-client-0.4.0.tgz`.

```sh
cd sdk/typescript
npm ci
npm pack
```

```ts
import { EdgeCloudClient } from "edge-node-cloud-client";

export async function watchTemperature(apiKey: string, nodeId: string) {
  const cloud = new EdgeCloudClient(window.location.origin, apiKey);
  const target = { node_id: nodeId, device_id: "101", point_id: "1001" };
  return cloud.subscribe([target],
    event => console.log(event.observed_at, event.value, event.quality),
    error => console.error(error.code));
}
```

Pass a scoped key at runtime and keep it in memory. Serve the browser app and the cloud API under the same origin, for example through a reverse proxy. Include that exact origin in the server's `CLOUD_STREAM_ALLOWED_ORIGINS`. Use HTTPS outside loopback. Call `close()` on the returned subscription when leaving the view.

## API and delivery

| Operation | Python | TypeScript |
| --- | --- | --- |
| List visible nodes | `list_nodes` | `listNodes` |
| Discover authorized points, including idle or archived points and configured alarm targets | `list_points` | `listPoints` |
| Read 1–100 recent events in commit order, or set `order_by` to `observed_at` for one device and point | `query_telemetry` | `getTelemetry` |
| Read a chronological snapshot or resume stored telemetry (1–1000 per page in record order) | `get_history_page` | `getHistoryPage` |
| Subscribe to 1–20 specific points | `subscribe` | `subscribe` |
| Submit a write with a caller-supplied UUID | `create_command` | `createCommand` |
| Read command state or result by UUID | `get_command` | `getCommand` |
| Check write permission, the unresolved blocker and recent commands for a point | `get_command_state` | `getCommandState` |

Subscription setup completes when the server acknowledges it. Each subscription receives newly committed records. Reconnecting starts a new live subscription. To catch up on events already persisted by the cloud, use the cursor-based history API below. Device, point and event IDs are strings in both clients. TypeScript numeric readings use JavaScript `number` precision.

For a write, persist the command UUID before submitting it. If the HTTP response is lost, look up that UUID. `PENDING` means queued. `UNKNOWN` requires confirmation before any further write to the target. Both clients send a write once per method call. Their `CloudError` objects expose `code` and, when available, HTTP `status`. A 401 means the credential was rejected and a 403 means the requested operation exceeds its grants.

## History processing and recovery · 历史数据处理与续读

Both SDKs return a page containing `events`, `next_cursor`, `through` and
`has_more`. Start from a persisted cursor or `"0"`. The first page captures
the current upper event ID (`through`) within your authorized node and point
scope. Keep that bound and the same filters for the rest of the snapshot.
Observation-time filters use the interval [observed_from, observed_before)
and timezone-aware ISO timestamps. Events are ordered by assigned record ID,
so a late observation can follow a more recent observation time. A final page
advances the cursor to the snapshot bound even when its event list is empty.

```python
def catch_up(client, node_id, after, commit_page):
    through = None
    while True:
        page = client.get_history_page(node_id, device_id="101", point_id="1001",
                                       after=after, through=through, limit=1000)
        # Your transaction stores these events and the matching checkpoint.
        commit_page(page["events"], page["next_cursor"])
        after, through = page["next_cursor"], page["through"]
        if not page["has_more"]:
            return after
```

```ts
import type { EdgeCloudClient, TelemetryEvent } from "edge-node-cloud-client";

export async function catchUp(client: EdgeCloudClient, nodeId: string, after: string,
                              commitPage: (events: TelemetryEvent[], cursor: string) => Promise<void>) {
  let through: string | undefined;
  while (true) {
    const page = await client.getHistoryPage(nodeId, {
      device_id: "101", point_id: "1001", after, through, limit: 1000,
    });
    await commitPage(page.events, page.next_cursor);
    after = page.next_cursor;
    through = page.through;
    if (!page.has_more) return after;
  }
}
```

Save the checkpoint only after the page is durably processed. Key any local
deduplication and checkpoint by cloud database, node, authorization scope and
filters. IDs may have gaps because of other nodes and filters. Store event
cursors as decimal strings to preserve all bits. Starting a later catch-up
without `through` captures newly stored events. This recovery covers data
already accepted by the cloud. Edge readings lost before ingestion require an
edge-side buffering strategy. When changing your scope or filters, use a
separate checkpoint.

## Alarm transitions

Python consumers can read persisted alarm transitions in ascending order with
`client.list_alarm_events(node_id, after="0", limit=100)`. The exclusive cursor
is the last processed `transition_id` for that cloud database and node. IDs are
decimal strings and gaps are expected. The same viewer grants govern telemetry
and alarm reads. After installing the SDK, set `CLOUD_URL` and
`CLOUD_CONSUMER_KEY` and run the independent consumer from the repository root:

```sh
python consumers/alarm_log.py --node "$CLOUD_NODE_ID" --after 0 --follow
```

Output is one JSON object per transition. After a restart, pass the last
successfully processed cursor to resume. Omit `--follow` to fetch a snapshot of
the available feed and exit.

## Integration check

From the repository root with the cloud development environment active and Node on PATH:

```sh
python -m pip install ./sdk/python
npm --prefix sdk/typescript ci
npm --prefix sdk/typescript test
PYTHONPATH=cloud python -m pytest -q sdk/python/tests sdk/tests
```

The cross-language test starts a loopback cloud with a temporary database, creates scoped keys and a simulated node, and verifies both clients against the same event and command.
