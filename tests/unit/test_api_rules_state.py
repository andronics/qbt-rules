"""The rules editor's routes on the state database (record 0009, point 4).

`PUT /api/rules/source` replaces the whole ruleset from YAML text as one revision, with the
same request and response as before; the ETag is the revision number. `GET` returns the YAML
export, and the history routes read the database's revisions. A Config built without a state
database (an embedding caller, the older tests in test_api_routes.py) keeps editing rules.yml.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx2
import pytest
import yaml
from fastapi.testclient import TestClient
from interpose.secret import Secret

from qbt_rules.config import load_config
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.state import StateDB, export_yaml, open_state
from tests.unit.test_api_routes import API_KEY, KEY, StubWorker, _client, _json

RULES = "rules:\n  - id: a  # keep this comment\n    conditions: []\n    actions: [{type: stop}]\n"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    (tmp_path / "config.yaml").write_text("qbittorrent:\n  host: http://localhost:8080\n")
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "rules.yml").write_text(RULES)
    return directory


@pytest.fixture
def db(state_dir: Path) -> StateDB:
    return open_state(state_dir / "state.db", state_dir / "rules.yml")


@pytest.fixture
def rules(state_dir: Path, db: StateDB) -> RulesConfig:
    settings = load_config(
        state_dir.parent / "config.yaml", {"QBT_RULES_STATE_DIR": str(state_dir)}
    )
    return RulesConfig(dataclasses.replace(settings, api_key=Secret(API_KEY)), state=db)


@pytest.fixture
def client(rules: RulesConfig, queue: MagicMock) -> TestClient:
    return _client(rules.settings, queue, StubWorker(), rules=rules)


@pytest.fixture
def queue() -> MagicMock:
    queue = MagicMock()
    queue.__class__.__name__ = "SQLiteQueue"
    return queue


def _put(client: TestClient, content: str, etag: str) -> httpx2.Response:
    return client.put(
        "/api/rules/source", json={"content": content}, headers={**KEY, "If-Match": f'"{etag}"'}
    )


def _source(client: TestClient) -> dict[str, Any]:
    return _json(client.get("/api/rules/source", headers=KEY))


def test_source_is_the_export_with_the_revision_as_etag(
    client: TestClient, db: StateDB, state_dir: Path
) -> None:
    response = client.get("/api/rules/source", headers=KEY)
    data = _json(response)
    assert data["content"] == export_yaml(db.load())
    assert data["etag"] == "1"
    assert response.headers["ETag"] == '"1"'
    assert response.headers["Cache-Control"] == "no-store"
    assert data["path"] == str(state_dir / "state.db")
    assert data["editable"] is True
    assert data["modified_at"]
    assert data["size"] == len(data["content"].encode("utf-8"))


def test_save_is_one_revision_reloads_and_leaves_rules_yml(
    client: TestClient, rules: RulesConfig, db: StateDB, state_dir: Path
) -> None:
    new = RULES.replace("id: a", "id: renamed")
    response = _put(client, new, "1")
    data = _json(response)
    assert response.status_code == 200
    assert data["saved"] is True
    assert data["etag"] == "2"
    assert response.headers["ETag"] == '"2"'
    assert db.revision() == 2
    assert db.revision_text(2) == new
    assert rules.get_rules()[0]["id"] == "renamed"
    assert (state_dir / "rules.yml").read_text() == RULES


def test_history_lists_the_earlier_revisions_with_their_text(client: TestClient) -> None:
    _put(client, RULES.replace("id: a", "id: b"), "1")
    versions = _json(client.get("/api/rules/history", headers=KEY))["versions"]
    assert [v["id"] for v in versions] == ["1"]
    assert versions[0]["size"] == len(RULES.encode("utf-8"))
    old = _json(client.get("/api/rules/history/1", headers=KEY))
    assert old == {"id": "1", "content": RULES}


def test_history_of_a_revision_without_text_is_its_export(client: TestClient, db: StateDB) -> None:
    db.replace(yaml.safe_load(RULES.replace("id: a", "id: c")), actor="t", source="t")
    db.replace(yaml.safe_load(RULES), actor="t", source="t")
    content = _json(client.get("/api/rules/history/2", headers=KEY))["content"]
    assert yaml.safe_load(content)["rules"][0]["id"] == "c"


@pytest.mark.parametrize("version", ["99", "abc", "0"])
def test_history_version_not_found(client: TestClient, version: str) -> None:
    assert client.get(f"/api/rules/history/{version}", headers=KEY).status_code == 404


def test_unchanged_content_is_not_a_revision(client: TestClient, db: StateDB) -> None:
    response = _put(client, RULES + "\n", "1")
    assert _json(response)["saved"] is False
    assert _json(response)["etag"] == "1"
    assert db.revision() == 1


@pytest.mark.parametrize("etag", ["0", "abc", "2"])
def test_a_stale_etag_is_412_with_the_current_export(
    client: TestClient, db: StateDB, etag: str
) -> None:
    response = _put(client, RULES.replace("id: a", "id: b"), etag)
    assert response.status_code == 412
    current = _json(response)["current"]
    assert current["etag"] == "1"
    assert current["content"] == export_yaml(db.load())
    assert db.revision() == 1


def test_no_if_match_is_428(client: TestClient) -> None:
    response = client.put("/api/rules/source", json={"content": RULES}, headers=KEY)
    assert response.status_code == 428


def test_invalid_is_422_and_not_stored(client: TestClient, db: StateDB) -> None:
    bad = "rules:\n  - id: a\n    conditions: []\n    actions: [{type: no_such_action}]\n"
    response = _put(client, bad, "1")
    assert response.status_code == 422
    assert _json(response)["validation"]["counts"]["error"] >= 1
    assert db.revision() == 1


def test_a_value_the_database_cannot_hold_is_422(client: TestClient, db: StateDB) -> None:
    dated = "rules:\n  - {id: a, conditions: [], actions: [{type: stop}], when: 2024-01-01}\n"
    response = _put(client, dated, "1")
    assert response.status_code == 422
    assert "quote it" in _json(response)["message"]
    assert db.revision() == 1


def test_editor_disabled_is_read_only(rules: RulesConfig, queue: MagicMock, db: StateDB) -> None:
    client = _client(rules.settings, queue, StubWorker(), rules=rules, editor_enabled=False)
    source = _source(client)
    assert source["editable"] is False
    assert _put(client, RULES.replace("id: a", "id: b"), "1").status_code == 403
    assert db.revision() == 1


def test_an_empty_database_reads_as_empty_at_revision_0(tmp_path: Path, queue: MagicMock) -> None:
    db = open_state(tmp_path / "state.db", tmp_path / "rules.yml")
    settings = load_config(tmp_path / "missing.yaml", {"QBT_RULES_STATE_DIR": str(tmp_path)})
    rules = RulesConfig(dataclasses.replace(settings, api_key=Secret(API_KEY)), state=db)
    client = _client(rules.settings, queue, StubWorker(), rules=rules)
    source = _source(client)
    assert (source["content"], source["etag"], source["modified_at"]) == ("", "0", None)
    assert _put(client, RULES, "0").status_code == 200
    assert db.revision() == 1
    assert _json(client.get("/api/rules/history", headers=KEY))["versions"] == []


# -- review fixes ------------------------------------------------------------------------------


@pytest.mark.parametrize("etag", ["²", "①", "\u0661"])
def test_a_unicode_digit_etag_is_412_not_500(client: TestClient, etag: str) -> None:
    response = client.put("/api/rules/source", json={"content": RULES, "etag": etag}, headers=KEY)
    assert response.status_code == 412


@pytest.mark.parametrize("version", ["²", "①"])
def test_a_unicode_digit_history_id_is_404(client: TestClient, version: str) -> None:
    assert client.get(f"/api/rules/history/{version}", headers=KEY).status_code == 404


def test_text_that_parses_to_the_same_rules_is_not_a_revision(
    client: TestClient, db: StateDB
) -> None:
    same = "refs: {}\n" + RULES
    response = _put(client, same, "1")
    assert _json(response)["saved"] is False
    assert db.revision() == 1


def test_a_locked_database_is_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    def locked(*args: Any, **kwargs: Any) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(StateDB, "replace", locked)
    response = _put(client, RULES.replace("id: a", "id: b"), "1")
    assert response.status_code == 503


@pytest.mark.parametrize("version", ["9" * 19, "9" * 30, "9" * 5000])
def test_an_oversized_history_id_is_404_not_500(client: TestClient, version: str) -> None:
    assert client.get(f"/api/rules/history/{version}", headers=KEY).status_code == 404


def test_an_oversized_etag_is_412_not_500(client: TestClient) -> None:
    response = _put(client, RULES.replace("id: a", "id: b"), "9" * 30)
    assert response.status_code == 412


def test_the_save_reply_etag_is_the_revision_it_made(
    client: TestClient, db: StateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another save lands right after this one: the reply must still name this one's revision
    real = StateDB.replace

    def replace_then_another(self: StateDB, raw: dict[str, Any], **kwargs: Any) -> int:
        made = real(self, raw, **kwargs)
        other = yaml.safe_load(RULES.replace("id: a", "id: other"))
        real(self, other, actor="someone", source="editor")
        return made

    monkeypatch.setattr(StateDB, "replace", replace_then_another)
    response = _put(client, RULES.replace("id: a", "id: b"), "1")
    data = _json(response)
    assert data["saved"] is True
    assert data["etag"] == "2"
    assert response.headers["ETag"] == '"2"'
    assert db.revision() == 3
    assert data["modified_at"] == db.revision_created_at(2)
    assert data["size"] == len(export_yaml(db.revision_snapshot(2) or {}).encode("utf-8"))
