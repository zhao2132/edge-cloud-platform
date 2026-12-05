import { CloudError } from "./types.js";
import type { PointTarget, Subscription, TelemetryEvent } from "./types.js";

function isTelemetry(msg: Record<string, unknown>): msg is Record<string, unknown> & TelemetryEvent {
  return msg.type === "telemetry" && msg.spec_version === "1.0" &&
    typeof msg.event_id === "string" && typeof msg.node_id === "string" &&
    typeof msg.device_id === "string" && typeof msg.point_id === "string" &&
    typeof msg.name === "string" && (msg.unit === undefined || msg.unit === null || typeof msg.unit === "string") &&
    (msg.quality === "NORMAL" || msg.quality === "ERROR" || msg.quality === "LOST") &&
    (typeof msg.value === "number" || typeof msg.value === "boolean" || typeof msg.value === "string") &&
    typeof msg.observed_at === "string" && typeof msg.received_at === "string";
}

export function openStream(url: URL, apiKey: string, targets: PointTarget[],
                           onEvent: (event: TelemetryEvent) => void, onError: (error: CloudError) => void,
                           signal?: AbortSignal): Promise<Subscription> {
  return new Promise((resolve, reject) => {
    const cancelled = new CloudError("CANCELLED", "Subscription cancelled.");
    if (signal?.aborted) {
      reject(cancelled);
      return;
    }
    let socket: WebSocket;
    try {
      socket = new WebSocket(url);
    } catch {
      reject(new CloudError("TRANSPORT_ERROR", "Could not open the WebSocket."));
      return;
    }
    let ready = false;
    let ended = false;
    const timer = setTimeout(() => end(new CloudError("HANDSHAKE_TIMEOUT", "Subscription timed out.")), 15000);
    const cancel = () => end(ready ? undefined : cancelled);
    function end(error?: CloudError): void {
      if (ended) return;
      ended = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
      socket.onmessage = socket.onclose = socket.onerror = socket.onopen = null;
      if (socket.readyState < WebSocket.CLOSING) socket.close();
      if (!ready) reject(error);
      else if (error) onError(error);
    }
    signal?.addEventListener("abort", cancel, { once: true });
    socket.onopen = () => {
      try {
        socket.send(JSON.stringify({ type: "authenticate", api_key: apiKey }));
        socket.send(JSON.stringify({ type: "subscribe", targets }));
      } catch {
        end(new CloudError("TRANSPORT_ERROR", "Could not send subscription handshake."));
      }
    };
    socket.onerror = () => end(new CloudError("TRANSPORT_ERROR", "WebSocket connection failed."));
    socket.onclose = event => end(new CloudError("STREAM_CLOSED", "WebSocket closed (code " + event.code + ")."));
    socket.onmessage = event => {
      const invalid = new CloudError("INVALID_RESPONSE", "Unexpected cloud stream message.");
      let msg: Record<string, unknown>;
      try {
        msg = JSON.parse(event.data);
        if (!msg || typeof msg !== "object" || Array.isArray(msg)) throw invalid;
      } catch {
        end(invalid);
        return;
      }
      if (msg.type === "error") {
        const code = typeof msg.code === "string" && /^[A-Z_]{1,64}$/.test(msg.code) ? msg.code : "STREAM_ERROR";
        end(new CloudError(code, "Cloud stream error: " + code));
      } else if (!ready && msg.type === "subscribed" && msg.spec_version === "1.0" && msg.mode === "live") {
        if (!Array.isArray(msg.targets) || msg.targets.length !== targets.length ||
            !msg.targets.every((t, i) => t?.node_id === targets[i].node_id &&
              t.device_id === targets[i].device_id && t.point_id === targets[i].point_id)) {
          end(invalid);
          return;
        }
        ready = true;
        clearTimeout(timer);
        resolve({ close: cancel });
      } else if (ready && isTelemetry(msg)) {
        try {
          onEvent(msg);
        } catch {
          end(new CloudError("CALLBACK_ERROR", "Telemetry handler threw an exception."));
        }
      } else {
        end(invalid);
      }
    };
  });
}
