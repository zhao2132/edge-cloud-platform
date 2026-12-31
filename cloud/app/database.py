"""SQLite persistence / 保存节点和采集数据，进程重启后仍然保留。"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def open_connection(path: Path) -> sqlite3.Connection:
    """Open a configured connection owned by its calling thread."""
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        connection.close()
        raise
    return connection


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_connection(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


COMMAND_COLUMNS = (
    "command_id", "node_id", "collector_id", "tag_id", "request_json", "status",
    "created_at", "expires_at", "claimed_at", "result_due_at", "result_json",
    "result_received_at", "released_at", "release_note", "created_by_key_id", "cancellation_reason",
)


def command_table_sql(table: str) -> str:
    # Only these internal names are accepted; identifiers never come from API input.
    if table not in {"commands", "commands_stage4_migration"}:
        raise ValueError("Unsupported internal migration table")
    return f"""CREATE TABLE {table} (
        command_id TEXT PRIMARY KEY,
        node_id TEXT NOT NULL REFERENCES nodes(node_id),
        collector_id TEXT NOT NULL,
        tag_id TEXT NOT NULL,
        request_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN
            ('PENDING', 'CLAIMED', 'SUCCEEDED', 'FAILED', 'UNKNOWN', 'EXPIRED', 'CANCELLED')),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        claimed_at TEXT,
        result_due_at TEXT,
        result_json TEXT,
        result_received_at TEXT,
        released_at TEXT,
        release_note TEXT,
        created_by_key_id TEXT,
        cancellation_reason TEXT CHECK(cancellation_reason IN ('KEY_REVOKED', 'KEY_EXPIRED'))
    )"""


def migrate_commands(connection: sqlite3.Connection) -> None:
    schema = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='commands'").fetchone()
    if schema is None:
        connection.execute(command_table_sql("commands"))
        return
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(commands)")}
    if set(COMMAND_COLUMNS) <= columns and "CANCELLED" in schema["sql"].upper():
        return
    # Refuse unfamiliar schemas instead of silently dropping extra application data.
    if columns - set(COMMAND_COLUMNS) or not set(COMMAND_COLUMNS[:-2]) <= columns:
        raise RuntimeError("Unexpected commands schema; migration requires review")
    if any(row["origin"] == "u" for row in connection.execute("PRAGMA index_list(commands)")):
        raise RuntimeError("Unexpected commands unique constraint; migration requires review")
    for table in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        quoted = '"' + table["name"].replace('"', '""') + '"'
        if any(row["table"] == "commands" for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")):
            raise RuntimeError("Commands has dependent foreign keys; migration requires review")
    # Preserve existing explicit indexes and triggers, including local extensions.
    dependent_sql = [row["sql"] for row in connection.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='commands' AND type IN ('index','trigger') "
        "AND sql IS NOT NULL ORDER BY type, name")]
    connection.execute(command_table_sql("commands_stage4_migration"))
    names = ", ".join('"' + name + '"' for name in COMMAND_COLUMNS)
    values = ", ".join('"' + name + '"' if name in columns else "NULL" for name in COMMAND_COLUMNS)
    # Preserve rowid as well: queue ordering breaks ties using its original value.
    connection.execute(f"INSERT INTO commands_stage4_migration(rowid, {names}) SELECT rowid, {values} FROM commands")
    old_count = connection.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
    new_count = connection.execute("SELECT COUNT(*) FROM commands_stage4_migration").fetchone()[0]
    if old_count != new_count:
        raise RuntimeError("Commands migration row count mismatch")
    connection.execute("DROP TABLE commands")
    connection.execute("ALTER TABLE commands_stage4_migration RENAME TO commands")
    for statement in dependent_sql:
        connection.execute(statement)
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("Foreign key violation after commands migration")


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        # Do not use executescript here: its implicit commit would break rollback.
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            last_seen_at TEXT
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS telemetry (
            record_id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id TEXT NOT NULL REFERENCES nodes(node_id),
            collector_id TEXT NOT NULL,
            tag_id TEXT NOT NULL,
            name TEXT NOT NULL,
            value_json TEXT NOT NULL,
            quality TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            received_at TEXT NOT NULL
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS telemetry_node_recent ON telemetry(node_id, record_id DESC)")
        migrate_commands(connection)
        connection.execute("""CREATE TABLE IF NOT EXISTS command_release_actors (
            command_id TEXT PRIMARY KEY REFERENCES commands(command_id) ON DELETE CASCADE,
            source TEXT NOT NULL CHECK(source IN ('browser', 'admin_api')),
            username TEXT,
            CHECK ((source = 'browser' AND username IS NOT NULL)
                OR (source = 'admin_api' AND username IS NULL))
        )""")
        connection.execute("""CREATE INDEX IF NOT EXISTS commands_unreleased_unknown
            ON commands(node_id, created_at, command_id) WHERE status = 'UNKNOWN' AND released_at IS NULL""")
        connection.execute("""CREATE INDEX IF NOT EXISTS commands_manual_releases
            ON commands(node_id, released_at, command_id) WHERE released_at IS NOT NULL""")
        connection.execute("CREATE INDEX IF NOT EXISTS commands_node_queue ON commands(node_id, status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS commands_target "
                           "ON commands(node_id, collector_id, tag_id, status)")
        connection.execute("CREATE INDEX IF NOT EXISTS commands_owner_pending ON commands(created_by_key_id, status)")
        # Additive telemetry migration / 保留已有数据和旧接口。
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(telemetry)")}
        if "unit" not in columns:
            connection.execute("ALTER TABLE telemetry ADD COLUMN unit TEXT")
        if "sample_id" not in columns:
            connection.execute("ALTER TABLE telemetry ADD COLUMN sample_id TEXT")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS telemetry_node_sample "
                           "ON telemetry(node_id, sample_id) WHERE sample_id IS NOT NULL")
        connection.execute("CREATE INDEX IF NOT EXISTS telemetry_target_recent "
                           "ON telemetry(node_id, collector_id, tag_id, record_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS telemetry_target_observed "
                           "ON telemetry(node_id, collector_id, tag_id, observed_at DESC, record_id DESC)")
        # A row in history_state binds this control database to one archive.
        # With no binding the original standalone SQLite path is unchanged.
        connection.execute("""CREATE TABLE IF NOT EXISTS history_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), store_id TEXT NOT NULL,
            archived_through INTEGER NOT NULL DEFAULT 0, trimmed_through INTEGER NOT NULL DEFAULT 0,
            pending INTEGER NOT NULL CHECK(pending >= 0))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS history_receipts (
            node_id TEXT NOT NULL, sample_id TEXT NOT NULL, record_id INTEGER NOT NULL,
            received_at TEXT NOT NULL, fingerprint BLOB NOT NULL, PRIMARY KEY(node_id,sample_id))
            WITHOUT ROWID""")
        connection.execute("""CREATE TABLE IF NOT EXISTS history_points (
            node_id TEXT NOT NULL, collector_id TEXT NOT NULL, tag_id TEXT NOT NULL,
            record_id INTEGER NOT NULL, name TEXT NOT NULL, unit TEXT,
            PRIMARY KEY(node_id,collector_id,tag_id)) WITHOUT ROWID""")
        connection.execute("""CREATE TABLE IF NOT EXISTS history_numeric (
            node_id TEXT NOT NULL, collector_id TEXT NOT NULL, tag_id TEXT NOT NULL,
            unit TEXT NOT NULL, observed_at TEXT NOT NULL,
            PRIMARY KEY(node_id,collector_id,tag_id,unit)) WITHOUT ROWID""")
