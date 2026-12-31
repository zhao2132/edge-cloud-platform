"""One authorized catalog for the management website and consumer clients."""
from pydantic import BaseModel

from app.alarm_api import authorized_points
from app.database import connect
from app.models import DeviceId


class PointView(BaseModel):
    device_id: DeviceId
    point_id: DeviceId
    name: str | None
    unit: str | None


def point_catalog(path, principal, node_id):
    with connect(path) as db:
        db.execute("BEGIN")
        scope, args = authorized_points(db, principal, node_id, None, None)
        node = str(node_id)
        # All local rows are newer in commit order than the compacted summaries.
        # Reduce to one key per local point before loading any metadata.
        rows = db.execute(f"""
            WITH recent AS (
                SELECT collector_id, tag_id, MAX(record_id) AS record_id
                FROM telemetry WHERE node_id=? AND ({scope}) GROUP BY collector_id, tag_id
            ), archived AS (
                SELECT collector_id,tag_id,name,unit FROM history_points
                WHERE node_id=? AND ({scope})
            ), configured AS (
                SELECT collector_id,tag_id,unit FROM alarm_rules WHERE node_id=? AND ({scope})
            ), known AS (
                SELECT collector_id,tag_id FROM recent UNION SELECT collector_id,tag_id FROM archived
                UNION SELECT collector_id,tag_id FROM configured
            )
            SELECT k.collector_id AS device_id, k.tag_id AS point_id, COALESCE(t.name, a.name) AS name,
                   COALESCE(CASE WHEN t.record_id IS NULL THEN a.unit ELSE t.unit END, c.unit) AS unit
            FROM known k LEFT JOIN recent r USING(collector_id,tag_id)
            LEFT JOIN telemetry t ON t.record_id=r.record_id
            LEFT JOIN archived a ON a.collector_id=k.collector_id AND a.tag_id=k.tag_id
            LEFT JOIN configured c ON c.collector_id=k.collector_id AND c.tag_id=k.tag_id
            ORDER BY length(k.collector_id),k.collector_id,length(k.tag_id),k.tag_id
            """, (node, *args, node, *args, node, *args))
        return [dict(row) for row in rows]
