import { CloudError } from "./types.js";
import type { AlarmIncident, AlarmQuery, AlarmRule, CommandView, NodeView, PointCommandState, PointTarget, Subscription, TelemetryEvent, TelemetryHistoryPage, TelemetryHistoryQuery, TelemetryQuery, WriteCommand } from "./types.js";
import type { PointView, RecentTelemetryQuery } from "./types.js";
import { isTelemetry, openStream } from "./stream.js";
export * from "./types.js";

function uuid(value: string): string {
  if (typeof value !== "string" || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(value)) {
    throw new CloudError("INVALID_ARGUMENT", "Expected a hyphenated UUID.");
  }
  return value.toLowerCase();
}

function deviceId(value: string): string {
  if (typeof value !== "string" || !/^[0-9]{1,20}$/.test(value) || BigInt(value) > 18446744073709551615n) {
    throw new CloudError("INVALID_ARGUMENT", "Device and point IDs must be uint64 decimal strings.");
  }
  return BigInt(value).toString();
}

function historyCursor(value: unknown): string {
  if (typeof value !== "string" || !/^[0-9]{1,19}$/.test(value) || BigInt(value) > 9223372036854775807n) {
    throw new CloudError("INVALID_ARGUMENT", "Expected a nonnegative decimal event cursor.");
  }
  return BigInt(value).toString();
}

function historyTime(value: string | Date): string {
  if (value instanceof Date && Number.isFinite(value.getTime())) value = value.toISOString();
  const match = typeof value === "string"
    ? /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$/.exec(value) : null;
  if (match) {
    const [, calendar, fraction = "", offset] = match;
    const local = new Date(calendar + "Z"), instant = new Date(calendar + offset);
    if (Number.isFinite(local.getTime()) && Number.isFinite(instant.getTime()) &&
        local.toISOString().slice(0, 19) === calendar && instant.getUTCFullYear() >= 1 &&
        instant.getUTCFullYear() <= 9999) {
      // Retain microseconds from string timestamps rather than truncating to Date precision.
      return instant.toISOString().slice(0, 19) + "." + fraction.padEnd(6, "0") + "Z";
    }
  }
  throw new CloudError("INVALID_ARGUMENT", "Expected a timezone-aware ISO 8601 timestamp or Date.");
}

function validateHistoryPage(page: TelemetryHistoryPage, nodeId: string, after: string, through: string | undefined,
                             device: string | undefined, point: string | undefined, limit: number): TelemetryHistoryPage {
  const invalid = new CloudError("INVALID_RESPONSE", "Inconsistent history page.");
  try {
    const upper = historyCursor(page?.through), next = historyCursor(page?.next_cursor);
    if (page.through !== upper || page.next_cursor !== next || (through !== undefined && through !== upper) ||
        BigInt(upper) < BigInt(after) || typeof page.has_more !== "boolean" ||
        !Array.isArray(page.events) || page.events.length > limit) throw invalid;
    let previous = BigInt(after);
    for (const event of page.events) {
      const id = historyCursor(event?.event_id);
      if (!isTelemetry(event) || id !== event.event_id || BigInt(id) <= previous || BigInt(id) > BigInt(upper) ||
          event.type !== "telemetry" || event.spec_version !== "1.0" || event.node_id !== nodeId ||
          (device !== undefined && (event.device_id !== device || event.point_id !== point))) throw invalid;
      previous = BigInt(id);
    }
    if (page.has_more) {
      if (page.events.length === 0 || BigInt(next) !== previous || previous >= BigInt(upper)) throw invalid;
    } else if (next !== upper) throw invalid;
  } catch {
    throw invalid;
  }
  return page;
}

export class EdgeCloudClient {
  readonly #origin: string;
  readonly #apiKey: string;

  constructor(baseUrl: string, apiKey: string) {
    let url: URL;
    try {
      url = new URL(baseUrl);
    } catch {
      throw new CloudError("INVALID_ARGUMENT", "Invalid cloud origin.");
    }
    const loopback = url.hostname === "localhost" || url.hostname === "[::1]" || /^127(?:\.\d{1,3}){3}$/.test(url.hostname);
    if ((url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) ||
        url.username || url.password || url.href !== url.origin + "/") {
      throw new CloudError("INVALID_ARGUMENT", "Use an HTTPS origin (HTTP is allowed on loopback).");
    }
    if (typeof apiKey !== "string" || !apiKey.trim() || /\s/.test(apiKey)) {
      throw new CloudError("INVALID_ARGUMENT", "A consumer API key is required.");
    }
    this.#origin = url.origin;
    this.#apiKey = apiKey;
  }

  async #request<T>(path: string, payload?: object, signal?: AbortSignal): Promise<T> {
    const headers = { Authorization: "Bearer " + this.#apiKey, ...(payload && { "Content-Type": "application/json" }) };
    let response: Response;
    try {
      const timeout = AbortSignal.timeout(15000);
      response = await fetch(this.#origin + path, {
        method: payload ? "POST" : "GET", headers, redirect: "error", credentials: "omit", cache: "no-store",
        signal: signal ? AbortSignal.any([timeout, signal]) : timeout, body: payload ? JSON.stringify(payload) : undefined,
      });
    } catch {
      if (signal?.aborted) throw new CloudError("CANCELLED", "Request cancelled.");
      throw new CloudError("TRANSPORT_ERROR", "Cloud request did not return a response.");
    }
    if (!response.ok) {
      throw new CloudError("HTTP_ERROR", "Cloud returned HTTP " + response.status + ".", response.status);
    }
    try {
      return await response.json() as T;
    } catch {
      if (signal?.aborted) throw new CloudError("CANCELLED", "Request cancelled.");
      throw new CloudError("INVALID_RESPONSE", "Could not read the cloud JSON response.");
    }
  }

  listNodes(): Promise<NodeView[]> {
    return this.#request("/api/nodes");
  }

  #pointQuery(nodeId: string, resource: string, query: TelemetryQuery, status?: string): string {
    const filters = new URLSearchParams();
    if (query.limit !== undefined) {
      if (!Number.isInteger(query.limit) || query.limit < 1 || query.limit > 100) {
        throw new CloudError("INVALID_ARGUMENT", "limit must be an integer from 1 to 100.");
      }
      filters.set("limit", String(query.limit));
    }
    if (query.device_id !== undefined || query.point_id !== undefined) {
      if (query.device_id === undefined || query.point_id === undefined) {
        throw new CloudError("INVALID_ARGUMENT", "Supply both device_id and point_id.");
      }
      filters.set("device_id", deviceId(query.device_id));
      filters.set("point_id", deviceId(query.point_id));
    }
    if (status !== undefined) {
      if (status !== "ACTIVE" && status !== "RESOLVED") {
        throw new CloudError("INVALID_ARGUMENT", "Unknown alarm status.");
      }
      filters.set("status", status);
    }
    return "/api/v1/nodes/" + uuid(nodeId) + "/" + resource + (filters.size ? "?" + filters : "");
  }

  listPoints(nodeId: string): Promise<PointView[]> {
    return this.#request("/api/v1/nodes/" + uuid(nodeId) + "/points");
  }

  getTelemetry(nodeId: string, query: RecentTelemetryQuery = {}): Promise<TelemetryEvent[]> {
    const node = uuid(nodeId), limit = query.limit ?? 20;
    let path = this.#pointQuery(node, "telemetry", query);
    const device = query.device_id === undefined ? undefined : deviceId(query.device_id);
    const point = query.point_id === undefined ? undefined : deviceId(query.point_id);
    if (query.order_by !== undefined && query.order_by !== "event_id") {
      if (query.order_by !== "observed_at" || device === undefined) {
        throw new CloudError("INVALID_ARGUMENT", "Observation order requires a specific point.");
      }
      path += "&order_by=observed_at";
    }
    return this.#request<TelemetryEvent[]>(path).then(events => {
      if (!Array.isArray(events) || events.length > limit || events.some(event =>
          !isTelemetry(event) || event.node_id !== node ||
          (device !== undefined && (event.device_id !== device || event.point_id !== point)))) {
        throw new CloudError("INVALID_RESPONSE", "Inconsistent telemetry response.");
      }
      return events;
    });
  }

  /** Read one ascending page. Persist its cursor only after committing the events. */
  getHistoryPage(nodeId: string, query: TelemetryHistoryQuery = {}, signal?: AbortSignal): Promise<TelemetryHistoryPage> {
    const node = uuid(nodeId);
    const after = historyCursor(query.after === undefined ? "0" : query.after);
    const through = query.through === undefined ? undefined : historyCursor(query.through);
    const limit = query.limit === undefined ? 100 : query.limit;
    if (through !== undefined && BigInt(after) > BigInt(through)) {
      throw new CloudError("INVALID_ARGUMENT", "after must not exceed through.");
    }
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) {
      throw new CloudError("INVALID_ARGUMENT", "limit must be an integer from 1 to 1000.");
    }
    if ((query.device_id === undefined) !== (query.point_id === undefined)) {
      throw new CloudError("INVALID_ARGUMENT", "Supply both device_id and point_id.");
    }
    const device = query.device_id === undefined ? undefined : deviceId(query.device_id);
    const point = query.point_id === undefined ? undefined : deviceId(query.point_id);
    const start = query.observed_from === undefined ? undefined : historyTime(query.observed_from);
    const end = query.observed_before === undefined ? undefined : historyTime(query.observed_before);
    if (start !== undefined && end !== undefined && start >= end) {
      throw new CloudError("INVALID_ARGUMENT", "observed_from must be earlier than observed_before.");
    }
    const filters = new URLSearchParams({ after, limit: String(limit) });
    if (through !== undefined) filters.set("through", through);
    if (device !== undefined && point !== undefined) {
      filters.set("device_id", device);
      filters.set("point_id", point);
    }
    if (start !== undefined) filters.set("observed_from", start);
    if (end !== undefined) filters.set("observed_before", end);
    return this.#request<TelemetryHistoryPage>("/api/v1/nodes/" + node + "/telemetry/history?" + filters, undefined, signal)
      .then(page => validateHistoryPage(page, node, after, through, device, point, limit));
  }

  getAlarmRules(nodeId: string, query: TelemetryQuery = {}, signal?: AbortSignal): Promise<AlarmRule[]> {
    return this.#request(this.#pointQuery(nodeId, "alarm-rules", query), undefined, signal);
  }

  getAlarms(nodeId: string, query: AlarmQuery = {}, signal?: AbortSignal): Promise<AlarmIncident[]> {
    return this.#request(this.#pointQuery(nodeId, "alarms", query, query.status), undefined, signal);
  }

  createCommand(nodeId: string, command: WriteCommand): Promise<CommandView> {
    const { value, ttl_seconds } = command;
    if (!(typeof value === "boolean" || typeof value === "string" || (typeof value === "number" && Number.isFinite(value)))) {
      throw new CloudError("INVALID_ARGUMENT", "Write value must be a finite number, string or boolean.");
    }
    if (typeof value === "number" && Number.isInteger(value) && !Number.isSafeInteger(value)) {
      throw new CloudError("INVALID_ARGUMENT", "Integer writes must be representable exactly in JavaScript.");
    }
    if (ttl_seconds !== undefined && (!Number.isInteger(ttl_seconds) || ttl_seconds < 5 || ttl_seconds > 3600)) {
      throw new CloudError("INVALID_ARGUMENT", "ttl_seconds must be an integer from 5 to 3600.");
    }
    return this.#request("/api/nodes/" + uuid(nodeId) + "/commands", {
      command_id: uuid(command.command_id), kind: "write_tag", collector_id: deviceId(command.device_id),
      tag_id: deviceId(command.point_id), value, ttl_seconds,
    });
  }

  getCommand(nodeId: string, commandId: string): Promise<CommandView> {
    return this.#request("/api/nodes/" + uuid(nodeId) + "/commands/" + uuid(commandId));
  }

  getCommandState(nodeId: string, device: string, point: string, signal?: AbortSignal): Promise<PointCommandState> {
    const path = "/api/v1/nodes/" + uuid(nodeId) + "/devices/" + deviceId(device)
      + "/points/" + deviceId(point) + "/command-state";
    return this.#request(path, undefined, signal);
  }

  /** Resolves on server acknowledgement. AbortSignal can also cancel the handshake. */
  subscribe(targets: readonly PointTarget[], onEvent: (event: TelemetryEvent) => void,
            onError: (error: CloudError) => void, signal?: AbortSignal): Promise<Subscription> {
    if (!Array.isArray(targets) || targets.length < 1 || targets.length > 20) {
      throw new CloudError("INVALID_ARGUMENT", "Subscribe to between 1 and 20 targets.");
    }
    const points = targets.map(t => ({
      node_id: uuid(t.node_id), device_id: deviceId(t.device_id), point_id: deviceId(t.point_id),
    }));
    if (new Set(points.map(p => JSON.stringify(p))).size !== points.length) {
      throw new CloudError("INVALID_ARGUMENT", "Subscription targets must be distinct.");
    }
    const url = new URL("/api/v1/stream", this.#origin);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return openStream(url, this.#apiKey, points, onEvent, onError, signal);
  }
}
