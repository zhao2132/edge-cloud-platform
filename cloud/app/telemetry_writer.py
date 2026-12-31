"""Bounded, FIFO group commits for concurrent telemetry requests."""

from concurrent.futures import Future
from contextlib import closing
from dataclasses import dataclass
import logging
import math
from queue import Empty, Full, Queue
import sqlite3
from threading import Lock, Thread
from time import monotonic

from app.database import open_connection
from app.telemetry_store import SampleConflict, insert_reading, prepare_reading


logger = logging.getLogger(__name__)
_STOP = object()


class TelemetryUnavailable(RuntimeError):
    """The writer cannot accept or durably acknowledge this sample."""


@dataclass(frozen=True)
class _Pending:
    reading: dict
    result: Future


def _safe_error(error):
    # Do not include SQL errors or telemetry values in the client response.
    if isinstance(error, SampleConflict):
        return SampleConflict()
    if isinstance(error, sqlite3.OperationalError):
        return TelemetryUnavailable("Telemetry storage is temporarily unavailable.")
    return RuntimeError("Telemetry write failed.")


class TelemetryWriter:
    """Own a SQLite connection in a single thread for the application's lifetime.

    A bounded queue admits prepared samples in FIFO order. A request waits for
    its transaction to commit before it receives a result. Rows in one group
    have independent savepoints, but share the final durable commit.
    """

    def __init__(self, path, *, queue_capacity=256, batch_size=32, batch_wait_seconds=0.002):
        if type(queue_capacity) is not int or queue_capacity < 1:
            raise ValueError("queue_capacity must be a positive integer.")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer.")
        if (type(batch_wait_seconds) not in (float, int)
                or not 0 <= batch_wait_seconds <= 1
                or not math.isfinite(batch_wait_seconds)):
            raise ValueError("batch_wait_seconds must be between zero and one.")
        self._path = path
        self._batch_size = batch_size
        self._batch_wait_seconds = batch_wait_seconds
        self._queue = Queue(maxsize=queue_capacity)
        self._lock = Lock()
        self._started = False
        self._closed = False
        self._accepting = False
        self._ready = Future()
        self._thread = Thread(target=self._run, name="telemetry-writer", daemon=True)

    def __enter__(self):
        with self._lock:
            if self._started or self._closed:
                raise RuntimeError("Telemetry writer cannot be restarted.")
            self._accepting = True
            try:
                self._thread.start()
            except BaseException:
                self._accepting = False
                self._closed = True
                raise
            self._started = True
        try:
            self._ready.result()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def store(self, node_id, body, *, sample_id=None):
        """Await a durable first write or the original receipt for a keyed retry."""
        try:
            reading = prepare_reading(node_id, body, sample_id=sample_id)
        except Exception:
            raise RuntimeError("Unable to prepare telemetry.") from None
        pending = _Pending(reading, Future())
        with self._lock:
            if not self._accepting:
                raise TelemetryUnavailable("Telemetry writer is not accepting requests.")
            try:
                self._queue.put_nowait(pending)
            except Full:
                raise TelemetryUnavailable("Telemetry writer queue is full.") from None
        # No client-side wait timeout: a timed-out future would leave the caller
        # uncertain whether its queued sample was subsequently committed.
        return pending.result.result()

    def close(self):
        """Stop admission and drain all accepted work before closing SQLite."""
        with self._lock:
            self._closed = True
            if self._accepting:
                self._accepting = False
                try:
                    self._queue.put_nowait(_STOP)
                except Full:
                    # A full queue already wakes the worker. It exits when
                    # admission is closed and the queue becomes empty.
                    pass
            started = self._started
        if started:
            self._thread.join()

    def _collect_batch(self, batch):
        with self._lock:
            if not self._accepting and self._queue.empty():
                return
        item = self._queue.get()
        if item is _STOP:
            return
        batch.append(item)
        deadline = monotonic() + self._batch_wait_seconds
        while len(batch) < self._batch_size:
            try:
                item = self._queue.get_nowait()
            except Empty:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return
                try:
                    item = self._queue.get(timeout=remaining)
                except Empty:
                    return
            if item is _STOP:
                return
            batch.append(item)

    @staticmethod
    def _commit_batch(db, batch):
        outcomes = []
        try:
            db.execute("BEGIN IMMEDIATE")
            for pending in batch:
                db.execute("SAVEPOINT telemetry_item")
                try:
                    result = insert_reading(db, pending.reading)
                except Exception as error:
                    db.execute("ROLLBACK TO SAVEPOINT telemetry_item")
                    outcomes.append((pending, None, _safe_error(error)))
                else:
                    outcomes.append((pending, result, None))
                db.execute("RELEASE SAVEPOINT telemetry_item")
            db.commit()
        except Exception as error:
            # A failed commit or transaction-wide error invalidates every
            # provisional success. Never send an acknowledgement or retry.
            try:
                db.rollback()
            except Exception:
                # The connection can no longer be trusted. The worker's
                # finally block rejects this batch and all queued work.
                raise TelemetryUnavailable("Telemetry transaction recovery failed.") from None
            for pending in batch:
                pending.result.set_exception(_safe_error(error))
            return

        for pending, result, error in outcomes:
            if error is None:
                pending.result.set_result(result)
            else:
                pending.result.set_exception(error)

    def _run(self):
        batch = []
        try:
            with closing(open_connection(self._path)) as db:
                self._ready.set_result(None)
                while True:
                    self._collect_batch(batch)
                    if not batch:
                        break
                    self._commit_batch(db, batch)
                    batch.clear()
        except BaseException:
            logger.error("Telemetry writer stopped unexpectedly.")
            if not self._ready.done():
                self._ready.set_exception(TelemetryUnavailable("Telemetry writer could not start."))
        finally:
            # Serialize closing admission with enqueueing. An accepted future
            # is always either completed by a batch or rejected here.
            with self._lock:
                self._accepting = False
            while True:
                try:
                    item = self._queue.get_nowait()
                except Empty:
                    break
                if item is not _STOP:
                    batch.append(item)
            for pending in batch:
                if not pending.result.done():
                    pending.result.set_exception(TelemetryUnavailable("Telemetry writer stopped."))
