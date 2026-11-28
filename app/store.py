"""SQLite persistence for submissions, sheets, events and results."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

DEFAULT_DB_PATH = os.environ.get("CHECK_DB_PATH", "/data/check.db")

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


class Store:
    """Thread-safe SQLite store.

    A single connection guarded by a lock is plenty for a demo API and keeps
    transaction handling simple.  ``check_same_thread=False`` is required
    because FastAPI runs synchronous handlers in a thread pool.
    """

    def __init__(self, path: str = DEFAULT_DB_PATH):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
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
        with self._tx() as conn:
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
            self._write_events(conn, submission_id, events)
        return submission_id

    def _write_events(
        self, conn: sqlite3.Connection, submission_id: str, events: list[dict[str, Any]]
    ) -> None:
        conn.execute("DELETE FROM events WHERE submission_id = ?", (submission_id,))
        for position, event in enumerate(events):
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
        """Validate and apply a confirmation inside one locked transaction.

        ``solve(row, events)`` runs the solver and returns ``(status, result)``;
        it may raise :class:`app.solver.InfeasibleError` to abort.  The whole
        read-check-solve-write cycle holds the store lock, so a second
        confirmation of the same entry cannot slip in between.

        Returns ``(outcome, payload)`` where outcome is ``"updated"`` with the
        freshly stored row, or an error outcome with a ``(status_code, message)``
        tuple.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                return "missing", (404, "提交记录不存在")
            events = self._conn.execute(
                "SELECT * FROM events WHERE submission_id = ? ORDER BY position",
                (submission_id,),
            ).fetchall()
            full = self._row_to_dict(row, events)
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
            status, result = solve(full, records)
            with self._tx() as conn:
                self._write_events(conn, submission_id, records)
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
            fresh = self.get_submission_unlocked(submission_id)
            return "updated", fresh

    def get_submission_unlocked(self, submission_id: str) -> dict[str, Any] | None:
        """Read one submission; caller must already hold the lock/txn."""
        row = self._conn.execute(
            "SELECT * FROM submissions WHERE id = ?", (submission_id,)
        ).fetchone()
        if row is None:
            return None
        events = self._conn.execute(
            "SELECT * FROM events WHERE submission_id = ? ORDER BY position",
            (submission_id,),
        ).fetchall()
        return self._row_to_dict(row, events)

    # -- reads ----------------------------------------------------------

    def get_submission(self, submission_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM submissions WHERE id = ?", (submission_id,)
            ).fetchone()
            if row is None:
                return None
            events = self._conn.execute(
                "SELECT * FROM events WHERE submission_id = ? ORDER BY position",
                (submission_id,),
            ).fetchall()
        return self._row_to_dict(row, events)

    def list_submissions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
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
