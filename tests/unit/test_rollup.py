"""The daily rollup (record 0009, point 2): the table, the worker writing it, the reads."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from qbt_rules.state import SCHEMA_VERSION, StateDB
from qbt_rules.worker import Worker


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    return db


def _result(**extra: Any) -> dict[str, Any]:
    return {
        "torrents_processed": 4,
        "actions_executed": 3,
        "actions_skipped": 1,
        "by_rule": {
            "a": {"matched": 2, "actions_executed": 2, "actions_skipped": 0, "errors": 0},
            "b": {"matched": 1, "actions_executed": 1, "actions_skipped": 1, "errors": 1},
            "idle": {"matched": 0, "actions_executed": 0, "actions_skipped": 0, "errors": 0},
        },
        **extra,
    }


def test_the_migration_adds_the_rollup_tables(db: StateDB) -> None:
    assert SCHEMA_VERSION >= 2
    with closing(sqlite3.connect(db.path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"daily_rollup", "daily_rule_rollup"} <= tables


def test_jobs_add_up_by_day_and_context(db: StateDB) -> None:
    db.record_job(day="2026-12-01", context="x", failed=False, seconds=1.5, result=_result())
    db.record_job(day="2026-12-01", context="x", failed=True, seconds=0.5, result=None)
    db.record_job(day="2026-12-02", context=None, failed=False, seconds=2, result=_result())
    by_day = db.daily_stats("2026-12-01", "2026-12-02")
    assert by_day == [
        {
            "day": "2026-12-01",
            "jobs": 2,
            "failures": 1,
            "run_seconds": 2.0,
            "torrents_processed": 4,
            "actions_executed": 3,
            "actions_skipped": 1,
        },
        {
            "day": "2026-12-02",
            "jobs": 1,
            "failures": 0,
            "run_seconds": 2.0,
            "torrents_processed": 4,
            "actions_executed": 3,
            "actions_skipped": 1,
        },
    ]
    by_context = db.daily_stats("2026-12-01", "2026-12-02", "context")
    assert [(r["context"], r["jobs"]) for r in by_context] == [(None, 1), ("x", 2)]


def test_matches_by_rule_and_context_skip_idle_rules(db: StateDB) -> None:
    db.record_job(day="2026-12-01", context="x", failed=False, seconds=1, result=_result())
    db.record_job(day="2026-12-01", context="y", failed=False, seconds=1, result=_result())
    rows = db.daily_stats("2026-12-01", "2026-12-01", "rule")
    assert [r["rule"] for r in rows] == ["a", "b"]
    assert rows[0]["matched"] == 4
    only_x = db.daily_stats("2026-12-01", "2026-12-01", "rule", context="x")
    assert only_x[0]["matched"] == 2
    assert only_x[1]["errors"] == 1


def test_the_range_is_inclusive_and_by_is_checked(db: StateDB) -> None:
    db.record_job(day="2026-12-05", context=None, failed=False, seconds=1, result=None)
    assert len(db.daily_stats("2026-12-05", "2026-12-05")) == 1
    assert db.daily_stats("2026-12-06", "2026-12-07") == []
    with pytest.raises(ValueError, match="by must be one of"):
        db.daily_stats("2026-12-05", "2026-12-05", "year")


# -- the worker writes it where a job completes ---------------------------------------------


@pytest.fixture
def worker(mocker: Any, db: StateDB) -> Worker:
    queue = mocker.MagicMock()
    config = mocker.MagicMock()
    return Worker(queue, mocker.MagicMock(), config, state=db)


def _job(context: str | None = "x") -> dict[str, Any]:
    return {"job_id": "j1", "context": context, "hash": None, "dry_run": False}


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def test_a_completed_job_updates_the_rollup(worker: Worker, db: StateDB, mocker: Any) -> None:
    mocker.patch.object(worker, "_execute_job", return_value=_result())
    worker._process_job(_job())
    [row] = db.daily_stats(_today(), _today())
    assert (row["jobs"], row["failures"], row["actions_executed"]) == (1, 0, 3)
    assert db.daily_stats(_today(), _today(), "rule")[0]["rule"] == "a"


def test_a_failed_job_counts_as_a_failure(worker: Worker, db: StateDB, mocker: Any) -> None:
    mocker.patch.object(worker, "_execute_job", side_effect=RuntimeError("boom"))
    worker._process_job(_job())
    [row] = db.daily_stats(_today(), _today())
    assert (row["jobs"], row["failures"], row["actions_executed"]) == (1, 1, 0)


def test_a_rollup_failure_does_not_fail_the_job(worker: Worker, mocker: Any) -> None:
    from qbt_rules.queue_manager import JobStatus

    mocker.patch.object(worker, "_execute_job", return_value=_result())
    mocker.patch.object(worker.state, "record_job", side_effect=sqlite3.OperationalError("x"))
    worker._process_job(_job())
    update = cast(Any, worker.queue.update_status)
    statuses = [c.kwargs["status"] for c in update.call_args_list]
    assert statuses == [JobStatus.COMPLETED]


def test_a_worker_without_a_state_database_still_runs(mocker: Any) -> None:
    worker = Worker(mocker.MagicMock(), mocker.MagicMock(), mocker.MagicMock())
    mocker.patch.object(worker, "_execute_job", return_value=_result())
    worker._process_job(_job())  # no error


def test_a_dry_run_counts_as_a_job_but_not_its_actions(
    worker: Worker, db: StateDB, mocker: Any
) -> None:
    mocker.patch.object(worker, "_execute_job", return_value=_result(dry_run=True))
    worker._process_job(_job())
    [row] = db.daily_stats(_today(), _today())
    assert (row["jobs"], row["actions_executed"]) == (1, 0)
    assert db.daily_stats(_today(), _today(), "rule") == []


def test_the_rollup_survives_the_queues_cleanup_after(tmp_path: Path, db: StateDB) -> None:
    from qbt_rules.queue_backends.sqlite_queue import SQLiteQueue
    from qbt_rules.queue_manager import JobStatus

    queue = SQLiteQueue(db_path=str(tmp_path / "queue.db"))
    try:
        job_id = queue.enqueue(context="x")
        done = datetime.now(UTC)
        queue.update_status(
            job_id, JobStatus.COMPLETED, started_at=done, completed_at=done, result=_result()
        )
        db.record_job(
            day=done.date().isoformat(), context="x", failed=False, seconds=1, result=_result()
        )
        # a retention of -1 second puts the finished job past it
        assert queue.cleanup_old_jobs(-1) == 1
        assert queue.get_job(job_id) is None
    finally:
        queue.close()
    [row] = db.daily_stats(done.date().isoformat(), done.date().isoformat())
    assert (row["jobs"], row["actions_executed"]) == (1, 3)
