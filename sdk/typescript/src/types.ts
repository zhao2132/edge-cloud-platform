export type Scalar = string | number | boolean;

export interface NodeView {
  node_id: string;
  name: string;
  created_at: string;
  last_seen_at: string | null;
  is_online: boolean;
}

export interface PointTarget {
  node_id: string;
  device_id: string;
  point_id: string;
}

export interface PointView {
  device_id: string;
  point_id: string;
  name: string | null;
  unit: string | null;
}

export interface RecentTelemetryQuery extends TelemetryQuery {
  /** Observation time requires both device and point identifiers. */
  order_by?: "event_id" | "observed_at";
}

export interface TelemetryEvent extends PointTarget {
  type: "telemetry";
  spec_version: "1.0";
  event_id: string;
  name: string;
  value: Scalar;
  quality: "NORMAL" | "ERROR" | "LOST";
  unit?: string | null;
  observed_at: string;
  received_at: string;
}

export interface TelemetryQuery {
  device_id?: string;
  point_id?: string;
  limit?: number;
}

export interface TelemetryHistoryQuery extends TelemetryQuery {
  /** Exclusive record cursor. Use the same node, scope and observation filters. */
  after?: string;
  /** Inclusive snapshot bound returned on page one. Omit for a fresh snapshot. */
  through?: string;
  observed_from?: string | Date;
  observed_before?: string | Date;
}

export interface TelemetryHistoryPage {
  events: TelemetryEvent[];
  /** Persist after processing and committing this page. */
  next_cursor: string;
  through: string;
  has_more: boolean;
}

export type AlarmStatus = "ACTIVE" | "RESOLVED";

export interface AlarmRule extends PointTarget {
  high: number;
  recovery: number;
  unit: string;
}

export interface AlarmIncident extends AlarmRule {
  incident_id: string;
  status: AlarmStatus;
  opened_at: string;
  opened_value: number;
  resolved_at: string | null;
  resolved_value: number | null;
}

export interface AlarmQuery extends TelemetryQuery {
  status?: AlarmStatus;
}

export interface WriteCommand {
  command_id: string;
  device_id: string;
  point_id: string;
  value: Scalar;
  ttl_seconds?: number;
}

export interface CommandView {
  node_id: string;
  command_id: string;
  kind: "write_tag";
  collector_id: string;
  tag_id: string;
  value: Scalar;
  ttl_seconds: number;
  status: "PENDING" | "CLAIMED" | "SUCCEEDED" | "FAILED" | "UNKNOWN" | "EXPIRED" | "CANCELLED";
  created_at: string;
  expires_at: string;
  claimed_at: string | null;
  result_due_at: string | null;
  result: {
    status: "SUCCEEDED" | "FAILED" | "UNKNOWN";
    code: "READBACK_MATCHED" | "TARGET_NOT_ALLOWED" | "VALUE_NOT_ALLOWED" | "COMMAND_EXPIRED"
      | "WRITE_REJECTED" | "WRITE_OUTCOME_UNKNOWN" | "READBACK_UNCONFIRMED" | "EXECUTION_INTERRUPTED";
    observed_value?: Scalar | null;
    finished_at: string;
  } | null;
  result_received_at: string | null;
  released_at: string | null;
  release_note: string | null;
  cancellation_reason?: "KEY_REVOKED" | "KEY_EXPIRED" | null;
}

export interface Subscription {
  close(): void;
}

export interface PointCommandState {
  /** Permission under this key's grants, independent of an unresolved write. */
  can_write: boolean;
  blocked_by: string | null;
  commands: CommandView[];
}

/** HTTP status or stream protocol code, without request headers or error payloads. */
export class CloudError extends Error {
  constructor(readonly code: string, message: string, readonly status?: number) {
    super(message);
    this.name = "CloudError";
  }
}
