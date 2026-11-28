"""SQLite persistence for submissions, sheets, events and results.

The database may be shared by several API processes (see ``docker-compose.yml``).
All correctness therefore relies on SQLite transactions rather than on the
in-process lock:

* Writes use ``BEGIN IMMEDIATE``.  That takes the database write lock up front,
  so the read-check-solve-write cycle of a confirmation is serialized across
  processes.  A confirmation always sees every confirmation committed before
  it and can never overwrite one with a stale copy of the event list.
* Reads use a deferred ``BEGIN`` and read the submission row and its events
  inside that single read transaction.  In WAL mode this yields one committed
  snapshot, so the events, result and revision in a detail response always
  belong to the same version.
* Readers use a separate connection and SQLite's WAL snapshot isolation, so a
  detail query keeps working (and sees the last committed version) while
  another process is still recomputing a confirmation.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

DEFAULT_DB_PATH = os.environ.get("CHECK_DB_PATH", "/data/check.db")

#: How long a writer waits for another process' write lock before failing.
BUSY_TIMEOUT_MS = 30_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions (
    id                  TEXT PRIMARY KEY,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    status              TEXT NOT NULL,
    total_seconds       INTEGER NOT NULL,
    target_player       TEXT NOT NULL,
    required_seconds    INTEGER NOT NULL,
    roster_json         TEXT NOT NULL,
    starters_json       TEXT NOT NULL,
    result_json         TEXT NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    submission_id       TEXT NOT NULL REFERENCES submissions(id),
    position            INTEGER NOT NULL,
    kind                TEXT NOT NULL,
    time                INTEGER NOT NULL,
    scorer              TEXT,
    selected_option     INTEGER,
    pairs_json          TEXT NOT NULL,
    PRIMARY KEY (submission_id, position)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_locked(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


class Store:
    """Thread-safe SQLite store usable by several processes at once.

    ``check_same_thread=False`` is required because FastAPI runs synchronous
    handlers in a thread pool.  The write connection and the read connection
    are kept separate so a long recomputation never blocks a detail query.
    """

    def __init__(self, path: str = DEFAULT_DB_PATH):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._connect(path)
        if path == ":memory:":
            # A second connection would see a different in-memory database.
            self._read_conn = self._conn
            self._read_lock = self._lock
        else:
            self._read_conn = self._connect(path)
            self._read_lock = threading.RLock()
        self._init_schema()

    @staticmethod
    def _connect(path: str) -> sqlite3.Connection:
        conn = sqlite3.connect(
            path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            check_same_thread=False,
            isolation_level=None,  # explicit BEGIN/COMMIT below
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL keeps readers independent from the writer; it is a database-wide,
        # persistent setting, so a concurrent instance simply reuses it.
        for attempt in range(50):
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                if not _is_locked(exc) or attempt == 49:
                    raise
                time.sleep(0.05)
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            for attempt in range(50):
                try:
                    self._conn.executescript(_SCHEMA)
                    return
                except sqlite3.OperationalError as exc:
                    if not _is_locked(exc) or attempt == 49:
                        raise
                    time.sleep(0.05)

    def close(self) -> None:
        with self._lock:
            if self._read_conn is not self._conn:
                with self._read_lock:
                    self._read_conn.close()
            self._conn.close()

    # -- transactions ---------------------------------------------------

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Exclusive write transaction, serialized across processes."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    # SQLite may already have rolled the transaction back.
                    pass
                raise

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        """One consistent committed snapshot, without blocking the writer."""
        with self._read_lock:
            self._read_conn.execute("BEGIN")
            try:
                yield self._read_conn
                self._read_conn.execute("COMMIT")
            except BaseException:
                try:
                    self._read_conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise

    # -- writes ---------------------------------------------------------

    def insert_submission(
        self,
        *,
        roster: list[str],
        starters: list[str],
        total_seconds: int,
        target_player: str,
        required_seconds: int,
        events: list[dict[str, Any]],
        status: str,
        result: dict[str, Any],
    ) -> str:
        submission_id = uuid.uuid4().hex
        now = _now()
        with self._write_tx() as conn:
            conn.execute(
                "INSERT INTO submissions (id, created_at, updated_at, status, "
                "total_seconds, target_player, required_seconds, roster_json, "
                "starters_json, result_json, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    submission_id,
                    now,
                    now,
                    status,
                    total_seconds,
                    target_player,
                    required_seconds,
                    json.dumps(roster, ensure_ascii=False),
                    json.dumps(starters, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False),
                ),
            )
            for position, event in enumerate(events):
                self._insert_event(conn, submission_id, position, event)
        return submission_id

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        submission_id: str,
        position: int,
        event: dict[str, Any],
    ) -> None:
        conn.execute(
            "INSERT INTO events (submission_id, position, kind, time, scorer, "
            "selected_option, pairs_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                submission_id,
                position,
                event["kind"],
                event["time"],
                event.get("scorer"),
                event.get("selected_option"),
                json.dumps(event["pairs"], ensure_ascii=False),
            ),
        )

    def prepare_confirmation(
        self,
        submission_id: str,
        event_index: int,
        option: int,
        solve: Callable[[dict[str, Any], list[dict[str, Any]]], tuple[str, dict[str, Any]]],
    ) -> tuple[str, Any]:
        """Validate and apply a confirmation inside one exclusive transaction.

        ``BEGIN IMMEDIATE`` is taken *before* reading, so two processes
        confirming different substitutions cannot both work from the same
        stale event list: the second waits, then re-reads the first one's
        committed confirmation and adds its own on top.  ``solve(row, events)``
        may raise :class:`app.solver.InfeasibleError`; the transaction is then
        rolled back, leaving the stored row, result and revision untouched.

        Returns ``(outcome, payload)`` where outcome is ``"updated"`` with the
        snapshot written by *this* transaction, or an error outcome with a
        ``(status_code, message)`` tuple.
        """
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                return "missing", (404, "提交记录不存在")
            event_rows = conn.execute(
                "SELECT * FROM events WHERE submission_id = ? ORDER BY position",
                (submission_id,),
            ).fetchall()
            full = self._row_to_dict(row, event_rows)
            records = [dict(event) for event in full["events"]]

            if not 0 <= event_index < len(records):
                return "invalid", (422, "event_index 超出事件范围")
            target = records[event_index]
            if target["kind"] != "substitution":
                return "invalid", (422, "只能补记换人事件")
            if len(target["pairs"]) < 2:
                return "invalid", (422, "该笔换人只有一对候选，无需补记")
            if not 1 <= option <= len(target["pairs"]):
                return "invalid", (
                    422,
                    f"该笔换人只有 {len(target['pairs'])} 对候选，"
                    f"选项 {option} 不存在",
                )
            if target["selected_option"] is not None:
                return "conflict", (
                    409,
                    f"该笔换人已补记为选项 {target['selected_option']}，不能重复补记",
                )

            target["selected_option"] = option
            # Solving inside the write transaction is intentional: the result
            # stored below is derived from exactly the events in this version.
            status, result = solve(full, records)

            # Only the confirmed entry changes; other confirmations committed
            # by another process stay intact.
            conn.execute(
                "UPDATE events SET selected_option = ? "
                "WHERE submission_id = ? AND position = ?",
                (option, submission_id, event_index),
            )
            conn.execute(
                "UPDATE submissions SET updated_at = ?, status = ?, "
                "result_json = ?, revision = revision + 1 WHERE id = ?",
                (
                    _now(),
                    status,
                    json.dumps(result, ensure_ascii=False),
                    submission_id,
                ),
            )
            # Read the version written by this transaction, not whatever a
            # concurrent process may commit after us.
            fresh = self._load(conn, submission_id)
            assert fresh is not None
        return "updated", fresh

    # -- reads ----------------------------------------------------------

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        with self._read_tx() as conn:
            return self._load(conn, submission_id)

    def list_submissions(self) -> list[dict[str, Any]]:
        with self._read_tx() as conn:
            rows = conn.execute(
                "SELECT * FROM submissions ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        result = []
        for row in rows:
            item = self._row_to_dict(row, [])
            result.append(
                {
                    "id": item["id"],
                    "created_at": item["created_at"],
                    "updated_at": item["updated_at"],
                    "status": item["status"],
                    "total_seconds": item["total_seconds"],
                    "target_player": item["target_player"],
                    "required_seconds": item["required_seconds"],
                    "revision": item["revision"],
                }
            )
        return result

    def _load(
        self, conn: sqlite3.Connection, submission_id: str
    ) -> dict[str, Any] | None:
        """Load the row and its events from one connection/snapshot."""
        row = conn.execute(
            "SELECT * FROM submissions WHERE id = ?", (submission_id,)
        ).fetchone()
        if row is None:
            return None
        events = conn.execute(
            "SELECT * FROM events WHERE submission_id = ? ORDER BY position",
            (submission_id,),
        ).fetchall()
        return self._row_to_dict(row, events)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, events: list[sqlite3.Row]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "status": row["status"],
            "total_seconds": row["total_seconds"],
            "target_player": row["target_player"],
            "required_seconds": row["required_seconds"],
            "roster": json.loads(row["roster_json"]),
            "starters": json.loads(row["starters_json"]),
            "result": json.loads(row["result_json"]),
            "revision": row["revision"],
            "events": [
                {
                    "position": e["position"],
                    "kind": e["kind"],
                    "time": e["time"],
                    "scorer": e["scorer"],
                    "selected_option": e["selected_option"],
                    "pairs": json.loads(e["pairs_json"]),
                }
                for e in events
            ],
        }
