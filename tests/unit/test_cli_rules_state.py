"""`qbt-rules rules export` and `rules import`: YAML in and out of the state database."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from qbt_rules.cli import app
from qbt_rules.state import SCHEMA_VERSION, StateDB

runner = CliRunner()

RULES = """\
refs:
  conditions:
    hd: {field: info.name, operator: contains, value: 1080p}
rules:
  - id: tag-hd
    conditions:
      all:
        - $ref: conditions.hd
    actions:
      - {type: add_tag, params: {tags: [hd]}}
"""

INVALID = (
    "rules:\n  - id: broken\n    conditions: {all: []}\n    actions: [{type: no_such_action}]\n"
)


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    return tmp_path


def _db(state_dir: Path) -> StateDB:
    return StateDB(state_dir / "state.db")


def test_import_stores_one_revision_and_export_round_trips(state_dir: Path) -> None:
    source = state_dir / "in.yml"
    source.write_text(RULES, encoding="utf-8")
    result = runner.invoke(app, ["rules", "import", str(source)])
    assert result.exit_code == 0, result.output
    assert "revision 1" in result.output
    db = _db(state_dir)
    assert db.revision() == 1
    assert db.revisions()[0]["source"] == "cli"
    assert db.revision_text(1) == RULES

    out = state_dir / "out.yml"
    result = runner.invoke(app, ["rules", "export", str(out)])
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(out.read_text(encoding="utf-8")) == yaml.safe_load(RULES)

    result = runner.invoke(app, ["rules", "import", str(out)])
    assert result.exit_code == 0, result.output
    assert db.revision() == 2
    assert db.load() == yaml.safe_load(RULES)


def test_export_to_stdout(state_dir: Path) -> None:
    db = _db(state_dir)
    db.migrate()
    db.replace(yaml.safe_load(RULES), actor="test", source="test")
    result = runner.invoke(app, ["rules", "export"])
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.stdout) == yaml.safe_load(RULES)


def test_export_of_an_empty_database_fails(state_dir: Path) -> None:
    result = runner.invoke(app, ["rules", "export"])
    assert result.exit_code == 1
    assert "no rules" in result.output


def test_an_import_that_fails_validation_exits_2_with_one_line_and_changes_nothing(
    state_dir: Path,
) -> None:
    db = _db(state_dir)
    db.migrate()
    db.replace(yaml.safe_load(RULES), actor="test", source="test")
    source = state_dir / "bad.yml"
    source.write_text(INVALID, encoding="utf-8")
    result = runner.invoke(app, ["rules", "import", str(source)])
    assert result.exit_code == 2
    assert len(result.output.strip().splitlines()) == 1
    assert db.revision() == 1
    assert db.load() == yaml.safe_load(RULES)


def test_a_newer_schema_exits_2_with_one_line(state_dir: Path) -> None:
    with closing(sqlite3.connect(state_dir / "state.db")) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    source = state_dir / "in.yml"
    source.write_text(RULES, encoding="utf-8")
    for args in (["rules", "import", str(source)], ["rules", "export"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, args
        assert len(result.output.strip().splitlines()) == 1
        assert "newer" in result.output


def test_import_of_a_missing_file_exits_2(state_dir: Path) -> None:
    result = runner.invoke(app, ["rules", "import", str(state_dir / "nope.yml")])
    assert result.exit_code == 2


def test_export_of_an_unmigrated_database_says_no_rules(state_dir: Path) -> None:
    (state_dir / "state.db").write_bytes(b"")
    result = runner.invoke(app, ["rules", "export"])
    assert result.exit_code == 1
    assert "no rules" in result.output


def test_an_import_refused_at_storage_creates_no_database(state_dir: Path) -> None:
    source = state_dir / "in.yml"
    source.write_text(
        "rules:\n  - {id: a, conditions: {all: []}, actions: [{type: stop}], x: 2024-01-01}\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["rules", "import", str(source)])
    assert result.exit_code == 2
    assert not (state_dir / "state.db").exists()
