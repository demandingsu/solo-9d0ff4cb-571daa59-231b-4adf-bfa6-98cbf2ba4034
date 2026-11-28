"""Cross-process concurrency tests: two API instances on one SQLite file.

The real deployment runs two containers that share the database volume, so a
process-local lock cannot protect confirmations.  These tests exercise the
same situation with independent ``Store`` objects in separate processes.
"""

from __future__ import annotations

import multiprocessing as mp
import time


from app import service
from app.solver import InfeasibleError
from app.store import Store

SHEET = {
    "roster": ["A", "B", "C", "D", "E", "F", "G", "H"],
    "starters": ["A", "B", "C", "D", "E"],
    "total_seconds": 1000,
    "target_player": "B",
    "required_seconds": 750,
    "events": [
        {
            "kind": "substitution",
            "time": 100,
            "pairs": [
                {"off_player": "C", "on_player": "F"},
                {"off_player": "B", "on_player": "F"},
            ],
        },
        {
            "kind": "substitution",
            "time": 500,
            "pairs": [
                {"off_player": "B", "on_player": "H"},
                {"off_player": "E", "on_player": "G"},
            ],
        },
    ],
}


def _solve(row, records):
    analysis, result = service.solve_records(
        roster=row["roster"],
        starters=row["starters"],
        total_seconds=row["total_seconds"],
        target_player=row["target_player"],
        required_seconds=row["required_seconds"],
        records=records,
    )
    return analysis.status, result


def _confirm(
    db: str,
    sid: str,
    index: int,
    option: int,
    queue,
    entered=None,
    release=None,
    attempt=None,
) -> None:
    """Confirm one entry in its own process; optionally pause mid-transaction."""

    def solve(row, records):
        if entered is not None:
            entered.set()
        if release is not None:
            release.wait(10)
        return _solve(row, records)

    store = Store(db)
    try:
        if attempt is not None:
            attempt.set()
        outcome, value = store.prepare_confirmation(sid, index, option, solve)
        if outcome == "updated":
            queue.put(("updated", value["revision"], [
                e["selected_option"] for e in value["events"]
            ]))
        else:
            queue.put((outcome, value))
    except InfeasibleError as exc:
        queue.put(("infeasible", list(exc.reasons)))
    finally:
        store.close()


def _create(db: str) -> dict:
    store = Store(db)
    try:
        status, result, records = service.result_from_create(
            service.SubmissionCreate(**SHEET)
        )
        sid = store.insert_submission(
            roster=SHEET["roster"],
            starters=SHEET["starters"],
            total_seconds=SHEET["total_seconds"],
            target_player=SHEET["target_player"],
            required_seconds=SHEET["required_seconds"],
            events=records,
            status=status,
            result=result,
        )
        return store.get_submission(sid)
    finally:
        store.close()


def test_interleaved_confirmations_both_commit(tmp_path):
    db = str(tmp_path / "shared.db")
    created = _create(db)
    sid = created["id"]
    assert created["revision"] == 0

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    entered = ctx.Event()
    release = ctx.Event()
    attempt = ctx.Event()
    # Instance A starts confirming entry 0 and stalls inside its transaction.
    # Instance B confirms entry 1 while A is still open.  B must wait for A
    # (BEGIN IMMEDIATE) and then add its confirmation on top of A's committed
    # event list instead of overwriting it with a stale copy.
    a = ctx.Process(
        target=_confirm, args=(db, sid, 0, 1, queue, entered, release)
    )
    b = ctx.Process(
        target=_confirm,
        args=(db, sid, 1, 2, queue, None, None, attempt),
    )
    a.start()
    assert entered.wait(10), "instance A never entered its transaction"
    b.start()
    assert attempt.wait(10), "instance B never started"
    # Give B enough time to finish if it is *not* serialized (old behaviour);
    # then let A commit.  With a cross-process write lock B is still waiting.
    time.sleep(1.0)
    release.set()
    a.join(15)
    b.join(15)
    assert a.exitcode == 0 and b.exitcode == 0

    results = [queue.get(timeout=5), queue.get(timeout=5)]
    assert all(item[0] == "updated" for item in results), results
    assert sorted(item[1] for item in results) == [1, 2]

    store = Store(db)
    try:
        row = store.get_submission(sid)
    finally:
        store.close()
    assert row["revision"] == 2
    assert [e["selected_option"] for e in row["events"]] == [1, 2]
    assert row["status"] == "passed"
    assert row["result"]["status"] == "passed"


def test_interleaved_same_entry_second_is_409(tmp_path):
    db = str(tmp_path / "shared.db")
    sid = _create(db)["id"]

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    entered = ctx.Event()
    release = ctx.Event()
    a = ctx.Process(
        target=_confirm, args=(db, sid, 0, 1, queue, entered, release)
    )
    b = ctx.Process(target=_confirm, args=(db, sid, 0, 2, queue))
    a.start()
    assert entered.wait(10)
    b.start()
    time.sleep(0.3)
    release.set()
    a.join(15)
    b.join(15)

    results = [queue.get(timeout=5), queue.get(timeout=5)]
    kinds = sorted(item[0] for item in results)
    assert kinds == ["conflict", "updated"], results

    store = Store(db)
    try:
        row = store.get_submission(sid)
    finally:
        store.close()
    assert row["revision"] == 1
    assert row["events"][0]["selected_option"] in (1, 2)


def test_interleaved_infeasible_combination_is_422_and_unchanged(tmp_path):
    db = str(tmp_path / "shared.db")
    sid = _create(db)["id"]

    store = Store(db)
    try:
        outcome, row = store.prepare_confirmation(sid, 0, 2, _solve)
        assert outcome == "updated"
        before = store.get_submission(sid)
    finally:
        store.close()
    assert before["revision"] == 1
    assert before["events"][0]["selected_option"] == 2

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    # (entry 0 = option 2, entry 1 = option 1) is an infeasible combination.
    process = ctx.Process(target=_confirm, args=(db, sid, 1, 1, queue))
    process.start()
    process.join(15)
    assert process.exitcode == 0
    assert queue.get(timeout=5)[0] == "infeasible"

    store = Store(db)
    try:
        after = store.get_submission(sid)
    finally:
        store.close()
    assert after == before


def test_detail_readable_and_consistent_during_recompute(tmp_path):
    db = str(tmp_path / "shared.db")
    sid = _create(db)["id"]

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    entered = ctx.Event()
    release = ctx.Event()
    writer = ctx.Process(
        target=_confirm, args=(db, sid, 0, 1, queue, entered, release)
    )
    writer.start()
    assert entered.wait(10), "writer never started recomputing"

    # While the other instance is still recomputing inside its write
    # transaction, a detail query must return promptly and consistently: the
    # last committed revision, with its own event selections and result.
    store = Store(db)
    try:
        started = time.monotonic()
        row = store.get_submission(sid)
        elapsed = time.monotonic() - started
    finally:
        store.close()
    assert elapsed < 5, elapsed
    assert row is not None
    assert row["revision"] == 0
    assert [e["selected_option"] for e in row["events"]] == [None, None]
    assert row["result"]["counts"]["unresolved_ambiguous_substitutions"] == 2

    release.set()
    writer.join(15)
    assert writer.exitcode == 0
    assert queue.get(timeout=5)[0] == "updated"


def test_detail_snapshot_never_mixes_versions(tmp_path):
    """Repeated reads during a concurrent confirmation must be self-consistent.

    The stored events and result must always describe the same revision: a
    confirmed option with a result recomputed before that confirmation (the
    original bug) must never be observable.
    """
    db = str(tmp_path / "shared.db")
    sid = _create(db)["id"]

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    writer = ctx.Process(target=_confirm, args=(db, sid, 0, 1, queue))
    store = Store(db)
    try:
        writer.start()
        deadline = time.monotonic() + 5
        seen = set()
        while time.monotonic() < deadline:
            row = store.get_submission(sid)
            assert row is not None
            revisions = {row["revision"]}
            seen |= revisions
            selected = [e["selected_option"] for e in row["events"]]
            # The result must match the event version: before the confirmation
            # both entries are open, afterwards entry 0 is fixed.
            if row["revision"] == 0:
                assert selected == [None, None]
                assert row["result"]["counts"][
                    "unresolved_ambiguous_substitutions"
                ] == 2
            else:
                assert selected[0] == 1
                assert row["result"]["counts"][
                    "unresolved_ambiguous_substitutions"
                ] == 1
                break
        writer.join(15)
        assert writer.exitcode == 0
        assert queue.get(timeout=5)[0] == "updated"
        assert 0 in seen
    finally:
        store.close()


def test_simultaneous_start_both_succeed(tmp_path):
    """Two instances starting at once still merge both confirmations."""
    db = str(tmp_path / "shared.db")
    sid = _create(db)["id"]

    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    processes = [
        ctx.Process(target=_confirm, args=(db, sid, 0, 1, queue)),
        ctx.Process(target=_confirm, args=(db, sid, 1, 2, queue)),
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(15)
        assert process.exitcode == 0

    results = [queue.get(timeout=5), queue.get(timeout=5)]
    assert sorted(item[0] for item in results) == ["updated", "updated"]
    store = Store(db)
    try:
        row = store.get_submission(sid)
    finally:
        store.close()
    assert row["revision"] == 2
    assert [e["selected_option"] for e in row["events"]] == [1, 2]
