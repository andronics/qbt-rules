"""Vars and the schedule in the state database (record 0009): their tables, the one-time import
of config.yaml's schedule, export/import round trips, and a schedule edit reaching the running
scheduler without a restart."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import sqlite3
import tarfile
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
import yaml
from typer.testing import CliRunner

from qbt_rules import api, web
from qbt_rules.backup import checked_archive, create_backup, restore_backup
from qbt_rules.cli import app
from qbt_rules.config import load_config
from qbt_rules.config_loader import Config, file_schedule
from qbt_rules.queue_manager import QueueManager
from qbt_rules.rules_validation import check_rules_structure, validate_rules_text
from qbt_rules.scheduler import Scheduler
from qbt_rules.state import (
    MIGRATIONS,
    SCHEMA_VERSION,
    RulesImportError,
    StateDB,
    open_state,
)

runner = CliRunner()

RULES = """\
refs:
  vars:
    min_ratio: 2
    label: done
  conditions:
    seeded: {field: info.ratio, operator: ">=", value: "${vars.min_ratio}"}
rules:
  - id: tag-seeded
    context: hourly
    conditions: {all: [{$ref: conditions.seeded}]}
    actions: [{type: add_tag, params: {tags: ["${vars.label}"]}}]
"""
SCHEDULE = [
    {"cron": "*/30 * * * *", "context": "hourly"},
    {"cron": "0 3 * * *", "context": "nightly"},
]
CONFIG = (
    "schedule:\n"
    "  - {cron: '*/30 * * * *', context: hourly}\n"
    "  - {cron: '0 3 * * *', context: nightly}\n"
)
LIMIT = 64 * 1024 * 1024


def _parsed(text: str = RULES, schedule: list[dict[str, str]] | None = None) -> dict[str, Any]:
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    if schedule is not None:
        data["schedule"] = schedule
    return data


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    database = StateDB(tmp_path / "state.db")
    database.migrate()
    return database


def _settings(tmp_path: Path, config: str = "", **env: str) -> Any:
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    return load_config(
        tmp_path / "config.yaml", environ={"QBT_RULES_STATE_DIR": str(tmp_path), **env}
    )


def _v3_database(path: Path) -> StateDB:
    """A database as the release before this one left it: vars in refs, no schedule"""
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        for step in MIGRATIONS[:3]:
            for statement in step:
                conn.execute(statement)
        conn.execute("PRAGMA user_version = 3")
    old = StateDB(path)
    old.replace(_parsed(), actor="old", source="import")
    return old


# -- the tables ---------------------------------------------------------------------------------


def test_the_vars_and_schedule_tables_hold_their_rows(db: StateDB) -> None:
    assert SCHEMA_VERSION == 4
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    with closing(sqlite3.connect(db.path)) as conn:
        variables = conn.execute("SELECT name, body FROM vars ORDER BY rowid").fetchall()
        schedule = conn.execute(
            "SELECT position, cron, context FROM schedule ORDER BY position"
        ).fetchall()
        kinds = {r[0] for r in conn.execute("SELECT kind FROM refs")}
    assert variables == [("min_ratio", "2"), ("label", '"done"')]
    assert schedule == [(0, "*/30 * * * *", "hourly"), (1, "0 3 * * *", "nightly")]
    assert kinds == {"conditions"}  # vars are no longer refs rows
    assert db.load() == _parsed(schedule=SCHEDULE)


def test_no_schedule_key_round_trips_without_one(db: StateDB) -> None:
    db.replace(_parsed(), actor="test", source="test")
    assert "schedule" not in db.load()


def test_migrating_moves_the_vars_out_of_refs(tmp_path: Path) -> None:
    old = _v3_database(tmp_path / "state.db")
    old.migrate()
    assert old.schema_version() == SCHEMA_VERSION
    with closing(sqlite3.connect(old.path)) as conn:
        assert conn.execute("SELECT name FROM vars ORDER BY rowid").fetchall() == [
            ("min_ratio",),
            ("label",),
        ]
        assert conn.execute("SELECT COUNT(*) FROM refs WHERE kind = 'vars'").fetchone() == (0,)
    assert old.load() == _parsed()


@pytest.mark.parametrize(
    ("schedule", "message"),
    [
        ("hourly", "'schedule' must be a list"),
        (["x"], "Schedule entry #1 must be a mapping"),
        ([{"cron": "not cron", "context": "a"}], "not a cron expression"),
        ([{"cron": "* * * * *"}], "missing required field: 'context'"),
        ([{"cron": "* * * * *", "context": ""}], "'context' must be a non-empty string"),
        ([{"cron": "* * * * *", "context": "a", "when": 1}], "unknown field 'when'"),
    ],
)
def test_a_bad_schedule_is_refused(db: StateDB, schedule: Any, message: str) -> None:
    raw = _parsed(schedule=schedule)
    assert message in check_rules_structure(raw)[0].message
    with pytest.raises(RulesImportError, match=message):
        db.replace(raw, actor="test", source="test")
    assert db.revision() == 0


def test_schedule_is_a_known_top_level_key_with_located_errors() -> None:
    text = RULES + "schedule:\n  - {cron: '*/30 * * * *', context: hourly}\n"
    assert not [i for i in validate_rules_text(text)["issues"] if "schedule" in i["message"]]
    bad = RULES + "schedule:\n  - {cron: 'nope', context: hourly}\n"
    issue = validate_rules_text(bad)["issues"][0]
    assert issue["severity"] == "error"
    assert issue["line"] == RULES.count("\n") + 2


# -- Config: vars and the schedule from the database ---------------------------------------------


def test_config_gives_the_databases_schedule_as_plain_dicts(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    assert config.schedule == SCHEDULE
    rule = config.get_rules()[0]
    assert rule["conditions"]["all"][0]["value"] == 2  # ${vars.min_ratio}, from the vars table
    assert rule["actions"][0]["params"]["tags"] == ["done"]


def test_the_database_schedule_wins_over_config_yaml(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE[:1]), actor="test", source="test")
    config = Config(_settings(tmp_path, CONFIG), state=db)
    assert config.schedule == SCHEDULE[:1]


def test_schedule_variables_still_replace_the_list(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    env = {"QBT_RULES_SCHEDULE_0_CRON": "5 * * * *", "QBT_RULES_SCHEDULE_0_CONTEXT": "env"}
    settings = _settings(tmp_path, **env)
    config = Config(settings, state=db)
    assert config.schedule == [{"cron": "5 * * * *", "context": "env"}]
    db.replace(_parsed(schedule=SCHEDULE[:1]), actor="test", source="test")
    assert config.schedule == [{"cron": "5 * * * *", "context": "env"}]
    assert file_schedule(settings) == []  # never imported while the variables replace it


def test_the_schedule_follows_the_revision(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    db.replace(_parsed(schedule=SCHEDULE[1:]), actor="test", source="test")
    assert config.schedule == SCHEDULE[1:]


# -- the one-time import ------------------------------------------------------------------------


def _open(tmp_path: Path, config: str = CONFIG) -> StateDB:
    settings = _settings(tmp_path, config)
    return open_state(
        settings.state_path,
        settings.rules_file,
        schedule=file_schedule(settings),
        config_file=settings.config_file,
    )


def test_first_start_imports_rules_yml_and_config_yamls_schedule_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="qbt_rules.state"):
        db = _open(tmp_path)
    assert db.revision() == 1
    assert db.load() == _parsed(schedule=SCHEDULE)
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == CONFIG
    assert [e["action"] for e in db.audit_entries()] == ["import.schedule"]
    assert "Imported the schedule" in caplog.text

    # Once: config.yaml's schedule is not read again, an edit there changes nothing
    again = _open(tmp_path, "schedule:\n  - {cron: '1 1 * * *', context: other}\n")
    assert again.revision() == 1
    assert again.load()["schedule"] == SCHEDULE


def test_an_upgrade_imports_the_schedule_into_the_existing_rules(tmp_path: Path) -> None:
    _v3_database(tmp_path / "state.db")
    db = _open(tmp_path)
    assert db.revision() == 2
    assert db.load() == _parsed(schedule=SCHEDULE)
    assert db.revisions()[0]["source"] == "import"


def test_without_rules_yml_the_schedule_is_not_imported_and_the_file_serves(
    tmp_path: Path,
) -> None:
    db = _open(tmp_path)
    assert db.is_empty()
    assert db.audit_entries() == []
    settings = _settings(tmp_path, CONFIG)
    assert Config(settings).schedule == SCHEDULE


def test_a_rules_yml_added_on_a_later_start_is_imported_with_the_schedule(
    tmp_path: Path,
) -> None:
    assert _open(tmp_path).is_empty()
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    db = _open(tmp_path)
    assert db.revision() == 1
    assert db.load() == _parsed(schedule=SCHEDULE)
    assert [e["action"] for e in db.audit_entries()] == ["import.schedule"]


def test_rules_yml_with_its_own_schedule_keeps_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    own = "schedule:\n  - {cron: '5 5 * * *', context: own}\n"
    (tmp_path / "rules.yml").write_text(RULES + own, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="qbt_rules.state"):
        db = _open(tmp_path)
    assert db.load()["schedule"] == [{"cron": "5 5 * * *", "context": "own"}]
    assert "config.yaml" in caplog.text and "not imported" in caplog.text


def test_a_cleared_schedule_is_not_imported_again(tmp_path: Path) -> None:
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    db = _open(tmp_path)
    db.replace(_parsed(), actor="editor", source="editor")
    again = _open(tmp_path)
    assert "schedule" not in again.load()
    assert again.revision() == 2


def test_a_lost_database_imports_the_schedule_again_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    _open(tmp_path)
    (tmp_path / "state.db").unlink()
    with caplog.at_level(logging.WARNING, logger="qbt_rules.state"):
        db = _open(tmp_path)
    assert db.load()["schedule"] == SCHEDULE
    assert "imported before" in caplog.text


def test_no_schedule_anywhere_imports_nothing(tmp_path: Path) -> None:
    db = _open(tmp_path, "")
    assert db.is_empty()


# -- export and import --------------------------------------------------------------------------


def test_rules_export_and_import_round_trip_vars_and_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    source = tmp_path / "in.yml"
    source.write_text(RULES + "schedule:\n  - {cron: '0 3 * * *', context: nightly}\n", "utf-8")
    assert runner.invoke(app, ["rules", "import", str(source)]).exit_code == 0
    out = tmp_path / "out.yml"
    result = runner.invoke(app, ["rules", "export", str(out)])
    assert result.exit_code == 0, result.output
    exported = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert exported == _parsed(schedule=SCHEDULE[1:])

    db = StateDB(tmp_path / "state.db")
    db.replace({"rules": []}, actor="test", source="test")
    assert runner.invoke(app, ["rules", "import", str(out)]).exit_code == 0
    assert db.load() == exported


def test_rules_import_without_a_schedule_key_keeps_the_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record 0011: only an explicit empty schedule clears it"""
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    source = tmp_path / "in.yml"
    source.write_text(RULES + "schedule:\n  - {cron: '0 3 * * *', context: nightly}\n", "utf-8")
    assert runner.invoke(app, ["rules", "import", str(source)]).exit_code == 0
    db = StateDB(tmp_path / "state.db")
    source.write_text(RULES, "utf-8")
    assert runner.invoke(app, ["rules", "import", str(source)]).exit_code == 0
    assert db.load()["schedule"] == SCHEDULE[1:]
    assert db.revision_text(db.revision()) is None  # the file no longer holds what is stored
    source.write_text(RULES + "schedule: []\n", "utf-8")
    assert runner.invoke(app, ["rules", "import", str(source)]).exit_code == 0
    assert "schedule" not in db.load()


def test_config_command_shows_the_databases_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    db.replace(_parsed(schedule=SCHEDULE[1:]), actor="test", source="test")
    result = runner.invoke(app, ["config"])
    assert result.exit_code == 0, result.output
    assert f"schedule[0] = 0 3 * * * -> nightly  (state database {db.path})" in result.stdout
    assert "-> hourly" not in result.stdout


# -- live: no restart ---------------------------------------------------------------------------


def test_a_schedule_edit_reaches_the_running_scheduler_without_a_restart(
    tmp_path: Path, db: StateDB
) -> None:
    db.replace(_parsed(schedule=SCHEDULE[:1]), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    queue = MagicMock()
    scheduler = Scheduler(
        queue=queue, entries=config.schedule, poll_interval=0.01, source=lambda: config.schedule
    )
    assert scheduler.live
    stop = threading.Event()
    thread = threading.Thread(target=scheduler.run, args=(stop,))
    thread.start()
    try:
        kept = scheduler._entries[0]["next_fire"]
        db.replace(
            _parsed(schedule=[*SCHEDULE[:1], {"cron": "* * * * *", "context": "new"}]),
            actor="editor",
            source="editor",
        )
        deadline = time.monotonic() + 5
        while len(scheduler._entries) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert [e["context"] for e in scheduler._entries] == ["hourly", "new"]
        assert scheduler._entries[0]["next_fire"] == kept  # an unchanged entry keeps its time

        db.replace(_parsed(), actor="editor", source="editor")
        deadline = time.monotonic() + 5
        while scheduler._entries and time.monotonic() < deadline:
            time.sleep(0.01)
        assert scheduler._entries == []
    finally:
        stop.set()
        thread.join(5)


def test_a_live_scheduler_runs_even_with_no_entries_yet(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    services = api.build_services(settings)
    try:
        scheduler = cast(Scheduler, services.scheduler)
        assert not scheduler.has_entries
        assert scheduler.live
    finally:
        if services.close:
            services.close()


def test_schedule_variables_make_the_scheduler_fixed(tmp_path: Path) -> None:
    env = {"QBT_RULES_SCHEDULE_0_CRON": "5 * * * *", "QBT_RULES_SCHEDULE_0_CONTEXT": "env"}
    services = api.build_services(_settings(tmp_path, **env))
    try:
        assert not cast(Scheduler, services.scheduler).live
    finally:
        if services.close:
            services.close()


def test_start_job_contexts_come_from_the_database(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE[:1]), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    found = api.Services(queue=cast(QueueManager, MagicMock()), worker=MagicMock(), rules=config)
    assert web.configured_contexts(found) == ["hourly"]
    db.replace(
        _parsed(schedule=[{"cron": "0 3 * * *", "context": "nightly"}]),
        actor="editor",
        source="editor",
    )
    assert web.configured_contexts(found) == ["hourly", "nightly"]  # hourly: the rule's own


# -- backup and restore -------------------------------------------------------------------------


def test_a_rules_restore_brings_back_vars_and_schedule(tmp_path: Path, db: StateDB) -> None:
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    (tmp_path / "backups").mkdir()
    archive = create_backup(db, tmp_path / "backups")
    saved = db.load()
    db.replace({"rules": []}, actor="test", source="test")
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        done = restore_backup(
            db,
            checked,
            scope="rules",
            actor="cli",
            backup_dir=tmp_path / "backups",
            source_name="a",
        )
    assert db.load() == saved
    assert {"vars", "schedule"} <= set(done.tables)


def test_restoring_an_archive_from_before_the_schedule_keeps_the_current_one(
    tmp_path: Path, db: StateDB
) -> None:
    old = _v3_database(tmp_path / "old.db")
    data = old.path.read_bytes()
    manifest = {
        "format": 1,
        "app_version": "old",
        "schema_version": 3,
        "created": "2026-12-24T03:00:00+00:00",
        "contents": {"sha256": hashlib.sha256(data).hexdigest()},
    }
    archive = tmp_path / "old.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, body in (("manifest.json", json.dumps(manifest).encode()), ("state.db", data)):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        restore_backup(
            db, checked, scope="rules", actor="cli", backup_dir=tmp_path / "b", source_name="o"
        )
    assert db.load() == _parsed(schedule=SCHEDULE)


# -- review fixes -------------------------------------------------------------------------------


def test_a_merged_import_keeps_no_text_so_its_history_shows_the_schedule(tmp_path: Path) -> None:
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    db = _open(tmp_path)
    assert db.revision_text(1) is None
    assert db.revision_snapshot(1) == _parsed(schedule=SCHEDULE)


def test_a_schedule_already_in_the_database_marks_config_yamls_done(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    db.replace(_parsed(schedule=SCHEDULE[1:]), actor="cli", source="cli")
    db = _open(tmp_path)
    assert db.load()["schedule"] == SCHEDULE[1:]
    assert [e["action"] for e in db.audit_entries()] == ["import.schedule"]
    # Cleared later, it stays cleared: config.yaml's never comes back
    db.replace(_parsed(), actor="editor", source="editor")
    config = Config(_settings(tmp_path, CONFIG), state=db)
    assert config.schedule == []
    assert "schedule" not in _open(tmp_path).load()


def test_a_write_racing_the_schedule_import_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _v3_database(tmp_path / "state.db")
    real = StateDB.replace
    calls = {"n": 0}

    def racing(self: StateDB, raw: dict[str, Any], **kwargs: Any) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            real(self, _parsed(), actor="cli", source="cli")  # lands between read and write
        return real(self, raw, **kwargs)

    monkeypatch.setattr(StateDB, "replace", racing)
    db = _open(tmp_path)
    assert db.load() == _parsed(schedule=SCHEDULE)
    assert db.revision() == 3


def test_a_failing_schedule_reload_warns_once_per_revision(
    tmp_path: Path, db: StateDB, caplog: pytest.LogCaptureFixture
) -> None:
    db.replace(_parsed(schedule=SCHEDULE), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    with closing(sqlite3.connect(db.path, isolation_level=None)) as conn:
        conn.execute(
            "INSERT INTO ruleset_revisions (created_at, actor, source, snapshot) "
            "VALUES ('x', 't', 't', '{}')"
        )
        conn.execute("UPDATE rules SET body = 'not json'")
    with caplog.at_level(logging.WARNING, logger="qbt_rules.config_loader"):
        for _ in range(3):
            assert config.schedule == SCHEDULE
    assert caplog.text.count("Failed to reload the schedule") == 1


def test_config_command_shows_config_yamls_schedule_before_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    db.replace(_parsed(), actor="cli", source="cli")
    result = runner.invoke(app, ["config"])
    assert "schedule[0] = */30 * * * * -> hourly  (file)" in result.stdout
