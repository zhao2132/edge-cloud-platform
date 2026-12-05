"""Durable execution journal / 写入前记账，恢复时不重复执行。"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from app.command_models import CommandCreate, CommandResult, CommandView
from bridge.config import BridgeError


def immutable_command(command: CommandView) -> str:
    keys = set(CommandCreate.model_fields) | {"node_id", "created_at", "expires_at", "claimed_at", "result_due_at"}
    return json.dumps(command.model_dump(mode="json", include=keys), sort_keys=True, separators=(",", ":"))


class CommandJournal:
    def __init__(self, path: Path, node_id):
        self.path = Path(path)
        self.node_id = str(node_id)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise BridgeError("Unsafe journal path / 执行日志不能使用符号链接。")
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(descriptor)
            self.path.chmod(0o600)
            with self.connection() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("""CREATE TABLE IF NOT EXISTS command_journal (
                    node_id TEXT NOT NULL, command_id TEXT NOT NULL,
                    command_hash TEXT NOT NULL, command_json TEXT NOT NULL,
                    state TEXT NOT NULL, result_json TEXT, reported INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (node_id, command_id)
                )""")
        except (OSError, sqlite3.Error) as error:
            raise BridgeError("Cannot initialize command journal / 无法创建执行日志，禁止写入。") from error

    @contextmanager
    def connection(self):
        try:
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA synchronous = FULL")
            try:
                with connection:
                    yield connection
            finally:
                connection.close()
        except (sqlite3.Error, OSError) as error:
            raise BridgeError("Command journal unavailable / 执行日志不可用，禁止继续写入。") from error

    @contextmanager
    def exclusive(self):
        # The complete cycle is locked, including the gap after STARTED commits.
        # A second worker must not mistake a live STARTED entry for a crashed one.
        try:
            import fcntl
        except ImportError as error:
            raise BridgeError("Command execution requires Linux/WSL file locking / 请在 Ubuntu 中运行指令执行。") from error
        lock_path = self.path.with_name(self.path.name + ".lock")
        descriptor = None
        acquired = False
        try:
            if lock_path.is_symlink():
                raise BridgeError("Unsafe journal lock path / 执行锁不能使用符号链接。")
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise BridgeError("Command worker already active / 另一个进程正在执行指令。") from error
            acquired = True
            yield
        except OSError as error:
            raise BridgeError("Command lock unavailable / 无法取得执行锁，禁止写入。") from error
        finally:
            if descriptor is not None:
                if acquired:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    def recover_interrupted(self):
        result = CommandResult(status="UNKNOWN", code="EXECUTION_INTERRUPTED",
                               finished_at=datetime.now(timezone.utc)).model_dump_json()
        with self.connection() as connection:
            connection.execute(
                "UPDATE command_journal SET state='FINISHED', result_json=? WHERE node_id=? AND state='STARTED'",
                (result, self.node_id),
            )

    def reserve(self, command: CommandView) -> bool:
        if str(command.node_id) != self.node_id:
            raise BridgeError("Command node mismatch / 指令不属于当前节点。")
        digest = hashlib.sha256(immutable_command(command).encode()).hexdigest()
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT command_hash FROM command_journal WHERE node_id=? AND command_id=?",
                (self.node_id, str(command.command_id)),
            ).fetchone()
            if previous:
                if previous["command_hash"] != digest:
                    raise BridgeError("Command identity conflict / 同一指令编号的内容发生变化，拒绝执行。")
                return False
            connection.execute(
                """INSERT INTO command_journal(node_id,command_id,command_hash,command_json,state)
                VALUES (?,?,?,?,'STARTED')""",
                (self.node_id, str(command.command_id), digest, command.model_dump_json()),
            )
        # Returning occurs only after commit, before any device write.
        return True

    def finish(self, command_id, result: CommandResult):
        with self.connection() as connection:
            changed = connection.execute(
                """UPDATE command_journal SET state='FINISHED',result_json=?
                WHERE node_id=? AND command_id=? AND state='STARTED'""",
                (result.model_dump_json(), self.node_id, str(command_id)),
            ).rowcount
            if changed != 1:
                raise BridgeError("Invalid command journal transition / 执行日志状态异常。")

    def pending_results(self):
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT command_json,result_json FROM command_journal
                WHERE node_id=? AND state='FINISHED' AND reported=0 ORDER BY rowid""",
                (self.node_id,),
            ).fetchall()
        try:
            return [(CommandView.model_validate_json(row["command_json"]),
                     CommandResult.model_validate_json(row["result_json"])) for row in rows]
        except (ValueError, TypeError) as error:
            raise BridgeError("Corrupt command journal / 执行日志损坏，禁止继续写入。") from error

    def acknowledge(self, command_id):
        with self.connection() as connection:
            changed = connection.execute(
                "UPDATE command_journal SET reported=1 WHERE node_id=? AND command_id=? AND state='FINISHED'",
                (self.node_id, str(command_id)),
            ).rowcount
            if changed != 1:
                raise BridgeError("Unknown local command result / 找不到可确认的本地执行结果。")
