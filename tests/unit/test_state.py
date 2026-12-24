"""state: the state database (record 0009): migrations, ruleset revisions, the one-time import."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from qbt_rules import config as settings_module
from qbt_rules import state
from qbt_rules.config import load_config
from qbt_rules.config_loader import Config
from qbt_rules.state import (
    SCHEMA_VERSION,
    RevisionConflictError,
    RulesImportError,
    StateDB,
    StateSchemaError,
    export_yaml,
    open_state,
)

RULES = """\
# a comment the first revision keeps
version: 1
refs:
  vars:
    min_ratio: 2
  conditions:
    seeded:
      field: info.ratio
      operator: ">="
      value: "${vars.min_ratio}"
  actions:
    tag-done:
      type: add_tag
      params: {tags: [done]}
instances:
  main: {}
rules:
  - id: tag-seeded
    context: hourly
    conditions:
      all:
        - $ref: conditions.seeded
    actions:
      - $ref: actions.tag-done
  - id: stop-stalled
    enabled: false
    stop_on_match: true
    meta: {description: Stop stalled torrents}
    conditions:
      all:
        - {field: info.state, operator: ==, value: stalledDL}
    actions:
      - type: stop
"""

INVALID = (
    "rules:\n  - id: broken\n    conditions: {all: []}\n    actions: [{type: no_such_action}]\n"
)


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    database = StateDB(tmp_path / "state.db")
    database.migrate()
    return database


def _parsed(text: str = RULES) -> dict[str, object]:
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data


# -- migrations --------------------------------------------------------------------------------


def test_migrate_creates_the_tables_and_sets_the_schema_version(db: StateDB) -> None:
    assert db.schema_version() == SCHEMA_VERSION
    with closing(sqlite3.connect(db.path)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"rules", "refs", "ruleset_revisions"} <= tables


def test_migrate_twice_is_a_no_op(db: StateDB) -> None:
    db.replace(_parsed(), actor="test", source="test")
    db.migrate()
    assert db.revision() == 1


def test_a_newer_schema_is_refused_and_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    before = path.read_bytes()
    with pytest.raises(StateSchemaError, match="newer"):
        StateDB(path).migrate()
    assert path.read_bytes() == before


# -- the ruleset and its revisions -------------------------------------------------------------


def test_an_empty_database_has_no_revision_and_no_rules(db: StateDB) -> None:
    assert db.is_empty()
    assert db.revision() == 0
    assert db.load() == {}


def test_replace_then_load_gives_the_same_ruleset(db: StateDB) -> None:
    revision = db.replace(_parsed(), actor="test", source="test")
    assert revision == 1
    assert db.load() == _parsed()
    assert not db.is_empty()


def test_rows_are_the_records_tables(db: StateDB) -> None:
    db.replace(_parsed(), actor="test", source="test")
    with closing(sqlite3.connect(db.path)) as conn:
        rules = conn.execute("SELECT id, position, enabled FROM rules ORDER BY position").fetchall()
        refs = conn.execute("SELECT kind, name FROM refs ORDER BY kind, name").fetchall()
        variables = conn.execute("SELECT name FROM vars").fetchall()
    assert rules == [("tag-seeded", 0, None), ("stop-stalled", 1, 0)]
    # The vars have their own table since schema 4
    assert refs == [("actions", "tag-done"), ("conditions", "seeded")]
    assert variables == [("min_ratio",)]


def test_each_replace_is_a_revision_with_a_snapshot(db: StateDB) -> None:
    first = _parsed()
    db.replace(first, actor="alice", source="import", original_text=RULES)
    second = _parsed()
    second["rules"] = second["rules"][:1]  # type: ignore[index]  # a list in RULES
    assert db.replace(second, actor="bob", source="cli") == 2
    assert db.revision() == 2
    history = db.revisions()
    assert [(r["revision"], r["actor"], r["source"]) for r in history] == [
        (2, "bob", "cli"),
        (1, "alice", "import"),
    ]
    assert db.revision_snapshot(1) == first
    assert db.revision_snapshot(2) == second
    assert db.revision_text(1) == RULES
    assert db.revision_text(2) is None
    assert db.revision_snapshot(9) is None


def test_replace_with_a_stale_revision_is_refused(db: StateDB) -> None:
    db.replace(_parsed(), actor="test", source="test")
    with pytest.raises(RevisionConflictError) as caught:
        db.replace({"rules": []}, actor="test", source="test", if_revision=0)
    assert caught.value.current == 1
    assert db.load() == _parsed()


def test_replace_refuses_what_the_loader_refuses(db: StateDB) -> None:
    with pytest.raises(RulesImportError, match="missing required field"):
        db.replace({"rules": [{"conditions": {}}]}, actor="test", source="test")
    assert db.is_empty()


def test_replace_refuses_a_value_json_cannot_hold(db: StateDB) -> None:
    raw = _parsed(
        "rules:\n  - {id: a, conditions: {all: []}, actions: [{type: stop}], x: 2024-01-01}\n"
    )
    with pytest.raises(RulesImportError, match="quote"):
        db.replace(raw, actor="test", source="test")
    assert db.is_empty()


def test_export_round_trips(db: StateDB) -> None:
    db.replace(_parsed(), actor="test", source="test")
    exported = export_yaml(db.load())
    assert yaml.safe_load(exported) == _parsed()
    db.replace(yaml.safe_load(exported), actor="test", source="test")
    assert export_yaml(db.load()) == exported


# -- the one-time import at start --------------------------------------------------------------


def test_first_start_imports_rules_yml_once_and_leaves_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(RULES, encoding="utf-8")
    before = rules_file.stat()
    with caplog.at_level(logging.INFO, logger="qbt_rules.state"):
        db = open_state(tmp_path / "state.db", rules_file)
    assert db.load() == _parsed()
    assert db.revisions()[0]["source"] == "import"
    assert db.revision_text(1) == RULES
    assert any("Imported" in r.message and r.levelno == logging.INFO for r in caplog.records)
    assert rules_file.read_text(encoding="utf-8") == RULES
    assert rules_file.stat().st_mtime_ns == before.st_mtime_ns

    # Never read again: a changed file is not imported over the database
    rules_file.write_text("rules: []\n", encoding="utf-8")
    again = open_state(tmp_path / "state.db", rules_file)
    assert again.revision() == 1
    assert again.load() == _parsed()


def test_no_rules_yml_leaves_an_empty_database(tmp_path: Path) -> None:
    db = open_state(tmp_path / "state.db", tmp_path / "rules.yml")
    assert db.is_empty()


def test_an_empty_database_with_a_file_imported_before_imports_again_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(RULES, encoding="utf-8")
    open_state(tmp_path / "state.db", rules_file)
    (tmp_path / "state.db").unlink()  # the container recreated without its state volume
    with caplog.at_level(logging.INFO, logger="qbt_rules.state"):
        db = open_state(tmp_path / "state.db", rules_file)
    assert db.load() == _parsed()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert "not in" in warnings[0].message


def test_an_import_that_fails_validation_changes_nothing(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(INVALID, encoding="utf-8")
    with pytest.raises(RulesImportError) as caught:
        open_state(tmp_path / "state.db", rules_file)
    assert "\n" not in str(caught.value)
    assert str(rules_file) in str(caught.value)
    assert not (tmp_path / "state.db").exists()
    assert rules_file.read_text(encoding="utf-8") == INVALID


def test_an_import_that_fails_yaml_parsing_changes_nothing(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text("rules: [\n", encoding="utf-8")
    with pytest.raises(RulesImportError):
        open_state(tmp_path / "state.db", rules_file)
    assert not (tmp_path / "state.db").exists()


def test_open_state_refuses_a_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(StateSchemaError) as caught:
        open_state(path, tmp_path / "rules.yml")
    assert "\n" not in str(caught.value)


# -- Config on the database: the same dicts, hot reload by revision -----------------------------


def _settings(tmp_path: Path) -> settings_module.Config:
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    return load_config(tmp_path / "config.yaml", environ={"QBT_RULES_STATE_DIR": str(tmp_path)})


def test_state_path_defaults_to_state_db_in_the_state_directory(tmp_path: Path) -> None:
    settings = load_config(tmp_path / "config.yaml", environ={"QBT_RULES_STATE_DIR": str(tmp_path)})
    assert settings.state_path == tmp_path / "state.db"
    moved = load_config(
        tmp_path / "config.yaml",
        environ={"QBT_RULES_STATE_DIR": str(tmp_path), "QBT_RULES_STATE_PATH": "other.db"},
    )
    assert moved.state_path == tmp_path / "other.db"


def test_config_from_the_database_gives_the_files_rules(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    db.replace(_parsed(), actor="test", source="test")
    from_db = Config(_settings(tmp_path), state=db)
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    from_file = Config(_settings(tmp_path))
    assert from_db.get_rules() == from_file.get_rules()
    assert from_db.get_rules(resolved=False) == from_file.get_rules(resolved=False)
    assert from_db.revision == 1


def test_config_reloads_when_the_revision_changes(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    db.replace(_parsed(), actor="test", source="test")
    config = Config(_settings(tmp_path), state=db)
    assert [r["id"] for r in config.get_rules()] == ["tag-seeded", "stop-stalled"]
    assert config.reload_rules() is False

    changed = _parsed()
    changed["rules"] = changed["rules"][1:]  # type: ignore[index]  # a list in RULES
    db.replace(changed, actor="test", source="test")
    assert [r["id"] for r in config.get_rules()] == ["stop-stalled"]
    assert config.revision == 2


def test_config_from_the_database_never_reads_rules_yml(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    db.migrate()
    (tmp_path / "rules.yml").write_text(RULES, encoding="utf-8")
    config = Config(_settings(tmp_path), state=db)
    assert config.get_rules() == []


def test_module_exports() -> None:
    assert state.SCHEMA_VERSION >= 1


# -- review fixes ------------------------------------------------------------------------------


def test_an_empty_rules_yml_imports_as_no_rules(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text("  \n", encoding="utf-8")
    db = open_state(tmp_path / "state.db", rules_file)
    assert db.load() == {"rules": []}


def test_an_enabled_left_empty_stays_falsy(db: StateDB) -> None:
    raw = _parsed(
        "rules:\n  - id: a\n    enabled:\n    conditions: {all: []}\n    actions: [{type: stop}]\n"
    )
    db.replace(raw, actor="test", source="test")
    assert db.load()["rules"][0]["enabled"] is None


def test_reading_a_missing_database_does_not_create_it(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    with pytest.raises(sqlite3.Error):
        db.revision()
    assert not db.path.exists()


def test_a_mapping_key_that_is_not_a_string_is_refused(db: StateDB) -> None:
    raw = _parsed("refs:\n  vars:\n    1: x\nrules: []\n")
    with pytest.raises(RulesImportError, match="not a string"):
        db.replace(raw, actor="test", source="test")
    assert db.is_empty()


def test_an_import_refused_at_storage_creates_no_database(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(
        "rules:\n  - {id: a, conditions: {all: []}, actions: [{type: stop}], x: 2024-01-01}\n",
        encoding="utf-8",
    )
    with pytest.raises(RulesImportError, match="date"):
        open_state(tmp_path / "state.db", rules_file)
    assert not (tmp_path / "state.db").exists()


def test_a_nan_is_refused_without_a_date_hint(db: StateDB) -> None:
    raw = _parsed("refs:\n  vars:\n    x: .nan\nrules: []\n")
    with pytest.raises(RulesImportError) as caught:
        db.replace(raw, actor="test", source="test")
    assert "date" not in str(caught.value)


def test_preflight_raises_what_open_state_would_and_writes_nothing(tmp_path: Path) -> None:
    rules_file = tmp_path / "rules.yml"
    rules_file.write_text(INVALID, encoding="utf-8")
    with pytest.raises(RulesImportError):
        state.preflight_state(tmp_path / "state.db", rules_file)
    rules_file.write_text(RULES, encoding="utf-8")
    state.preflight_state(tmp_path / "state.db", rules_file)
    assert not (tmp_path / "state.db").exists()
