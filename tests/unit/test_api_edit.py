"""The Studio's write routes (api_edit.py, record 0011): rules and refs, reorder, rename,
extract and inline, revisions, export and import."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient
from interpose.secret import Secret
from starlette.routing import Route

from qbt_rules import analysis
from qbt_rules.config import load_config
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.state import StateDB, open_state
from tests.unit.test_api_routes import API_KEY, KEY, StubWorker, _client, _json
from tests.unit.test_api_routes import queue as queue

RULES = """\
version: 1
refs:
  vars:
    ratio: 2
  conditions:
    seeded: {field: info.ratio, operator: ">=", value: "${vars.ratio}"}
    unused: {field: info.name, operator: "==", value: u}
  actions:
    stop-it: [{type: stop}]
rules:
  - id: first
    context: weekly
    conditions: {all: [{$ref: conditions.seeded}]}
    actions: [{$ref: actions.stop-it}]
  - id: second
    conditions:
      all:
        - {field: info.name, operator: "==", value: x}
        - {field: info.ratio, operator: ">=", value: "${vars.ratio}"}
    actions: [{type: stop}, {type: add_tag, params: {tags: [done]}}]
"""

SCHEDULE = [{"cron": "0 3 * * *", "context": "nightly"}]

NEW_RULE = {
    "id": "third",
    "conditions": {"all": [{"field": "info.name", "operator": "==", "value": "y"}]},
    "actions": [{"type": "stop"}],
}


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    (tmp_path / "config.yaml").write_text("qbittorrent:\n  host: http://localhost:8080\n")
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "rules.yml").write_text(RULES)
    return directory


@pytest.fixture
def db(state_dir: Path) -> StateDB:
    return open_state(state_dir / "state.db", state_dir / "rules.yml", SCHEDULE)


def _make(state_dir: Path, db: StateDB, queue: MagicMock, **changes: Any) -> TestClient:
    settings = load_config(
        state_dir.parent / "config.yaml", {"QBT_RULES_STATE_DIR": str(state_dir)}
    )
    settings = dataclasses.replace(settings, api_key=Secret(API_KEY), **changes)
    rules = RulesConfig(settings, state=db)
    return _client(rules.settings, queue, StubWorker(), rules=rules)


@pytest.fixture
def client(state_dir: Path, db: StateDB, queue: MagicMock) -> TestClient:
    return _make(state_dir, db, queue)


def at(revision: int) -> dict[str, str]:
    return {**KEY, "If-Match": f'"{revision}"'}


def ids(db: StateDB) -> list[str]:
    return [r["id"] for r in db.load()["rules"]]


def last_audit(db: StateDB) -> dict[str, Any]:
    return db.audit_entries(limit=1)[0]


# -- every write: If-Match, validation, one revision, an audit entry -------------------------------

# (method, path, a valid body against RULES at revision 1, a body the validator refuses)
WRITES: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
    (
        "POST",
        "/api/rules",
        {"rule": NEW_RULE},
        {"rule": {**NEW_RULE, "actions": [{"type": "no_such_action"}]}},
    ),
    (
        "PUT",
        "/api/rules/second",
        {"rule": {**NEW_RULE, "id": "second"}},
        {"rule": {**NEW_RULE, "id": "second", "actions": [{"type": "no_such_action"}]}},
    ),
    ("DELETE", "/api/rules/second", {}, {}),
    (
        "POST",
        "/api/rules/reorder",
        {"order": ["second", "first"]},
        {"order": ["second"]},
    ),
    (
        "POST",
        "/api/refs",
        {
            "kind": "conditions",
            "name": "named",
            "body": {"field": "info.name", "operator": "==", "value": "z"},
        },
        {"kind": "conditions", "name": "named", "body": {"field": "info.name", "operator": "?"}},
    ),
    (
        "PUT",
        "/api/refs/conditions/seeded",
        {"body": {"field": "info.ratio", "operator": ">", "value": 1}},
        {"body": {"field": "info.ratio", "operator": "?", "value": 1}},
    ),
    ("DELETE", "/api/refs/conditions/unused", {}, {}),
    (
        "POST",
        "/api/refs/conditions/seeded/rename",
        {"name": "ripe"},
        {"name": ""},
    ),
    (
        "POST",
        "/api/refactor/extract",
        {"rule": "second", "path": "conditions.all[0]", "name": "named-x"},
        {"rule": "second", "path": "conditions.all[9]", "name": "named-x"},
    ),
    (
        "POST",
        "/api/refactor/inline",
        {"kind": "actions", "name": "stop-it"},
        {},
    ),
    ("POST", "/api/rules/revisions/1/restore", {}, {}),
    (
        "POST",
        "/api/rules/import",
        {"content": RULES.replace("value: x", "value: xx")},
        {"content": "rules:\n  - {id: a, actions: [{type: no_such_action}]}\n"},
    ),
]


@pytest.mark.parametrize(("method", "path", "body", "_bad"), WRITES)
def test_every_write_refuses_a_stale_if_match_with_the_current_revision(
    client: TestClient, db: StateDB, method: str, path: str, body: dict[str, Any], _bad: Any
) -> None:
    db.replace(db.load(), actor="test", source="test")  # revision 2
    response = client.request(method, path, json=body, headers=at(1))
    assert response.status_code == 412, response.text
    data = _json(response)
    assert data["revision"] == 2
    assert db.revision() == 2


@pytest.mark.parametrize(("method", "path", "body", "_bad"), WRITES)
def test_every_write_needs_if_match(
    client: TestClient, db: StateDB, method: str, path: str, body: dict[str, Any], _bad: Any
) -> None:
    response = client.request(method, path, json=body, headers=KEY)
    assert response.status_code == 428, response.text
    assert db.revision() == 1


@pytest.mark.parametrize(("method", "path", "body", "_bad"), WRITES)
def test_every_write_audits_its_success_with_the_new_revision(
    client: TestClient, db: StateDB, method: str, path: str, body: dict[str, Any], _bad: Any
) -> None:
    if path.endswith("/restore"):
        db.replace({"rules": []}, actor="test", source="test")
        response = client.request(method, path, json=body, headers=at(2))
    else:
        response = client.request(method, path, json=body, headers=at(1))
    assert response.status_code in (200, 201), response.text
    data = _json(response)
    revision = db.revision()
    assert data["revision"] == revision
    assert response.headers["ETag"] == f'"{revision}"'
    entry = last_audit(db)
    assert entry["actor"] == "api-key:api-key"
    assert entry["target"].startswith(method)
    assert entry["detail"]["revision"] == revision
    assert entry["detail"]["role"] == "admin"
    assert entry["action"].startswith(("rules.", "refs."))


@pytest.mark.parametrize(
    ("method", "path", "_body", "bad"), [w for w in WRITES if w[3] and "revisions" not in w[1]]
)
def test_every_write_refuses_an_invalid_result_with_the_issues(
    client: TestClient, db: StateDB, method: str, path: str, _body: Any, bad: dict[str, Any]
) -> None:
    before = db.audit_count()
    response = client.request(method, path, json=bad, headers=at(1))
    assert response.status_code == 422, response.text
    data = _json(response)
    assert data["error"] == "Unprocessable Entity"
    assert db.revision() == 1
    assert db.audit_count() == before  # a refused write writes nothing


def test_deleting_a_ref_still_in_use_is_refused(client: TestClient, db: StateDB) -> None:
    response = client.delete("/api/refs/conditions/seeded", headers=at(1))
    assert response.status_code == 422
    assert "rule first" in _json(response)["message"]
    assert db.revision() == 1


def test_deleting_a_ref_only_another_ref_uses_is_refused(client: TestClient, db: StateDB) -> None:
    response = client.delete("/api/refs/vars/ratio", headers=at(1))
    assert response.status_code == 422
    assert "conditions.seeded" in _json(response)["message"]
    assert db.revision() == 1


def test_a_var_name_must_be_one_a_token_can_hold(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/refs/vars/ratio/rename", json={"name": "min-ratio"}, headers=at(1))
    assert response.status_code == 422
    body = {"kind": "vars", "name": "a-b", "body": 1}
    assert client.post("/api/refs", json=body, headers=at(1)).status_code == 422
    assert db.revision() == 1


def test_renaming_to_the_same_name_changes_nothing(client: TestClient, db: StateDB) -> None:
    response = client.post(
        "/api/refs/conditions/seeded/rename", json={"name": "seeded"}, headers=at(1)
    )
    assert (response.status_code, _json(response)["changed"]) == (200, False)
    assert db.revision() == 1


def test_var_rename_and_delete_follow_the_instances(client: TestClient, db: StateDB) -> None:
    raw = db.load()
    raw["instances"] = {"box": {"refs": {"vars": {"ratio": 4}}}, "empty": {"refs": None}}
    db.replace(raw, actor="test", source="test")
    response = client.post("/api/refs/vars/ratio/rename", json={"name": "floor"}, headers=at(2))
    assert response.status_code == 200, response.text
    assert db.load()["instances"]["box"]["refs"]["vars"] == {"floor": 4}


def test_a_huge_revisions_offset_is_400_not_500(client: TestClient) -> None:
    response = client.get("/api/rules/revisions?offset=99999999999999999999", headers=KEY)
    assert response.status_code == 400


def test_writes_are_refused_while_saving_is_turned_off(
    state_dir: Path, db: StateDB, queue: MagicMock
) -> None:
    client = _make(state_dir, db, queue, editor_enabled=False)
    response = client.post("/api/rules", json={"rule": NEW_RULE}, headers=at(1))
    assert response.status_code == 403
    assert "editor_enabled" in _json(response)["message"]


def test_a_body_that_is_not_the_shape_is_400(client: TestClient) -> None:
    response = client.post("/api/rules", json={"rule": "nope"}, headers=at(1))
    assert response.status_code == 400
    response = client.post("/api/rules/reorder", content=b"not json", headers=at(1))
    assert response.status_code == 400


# -- rules ----------------------------------------------------------------------------------------


def test_create_a_rule_at_the_end_or_a_position(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/rules", json={"rule": NEW_RULE}, headers=at(1))
    assert response.status_code == 201
    data = _json(response)
    assert (data["rule"]["id"], data["rule"]["position"]) == ("third", 2)
    assert ids(db) == ["first", "second", "third"]
    fourth = {**NEW_RULE, "id": "fourth"}
    response = client.post("/api/rules", json={"rule": fourth, "position": 0}, headers=at(2))
    assert _json(response)["rule"]["position"] == 0
    assert ids(db) == ["fourth", "first", "second", "third"]
    assert last_audit(db)["action"] == "rules.create"


def test_create_refuses_a_taken_or_unaddressable_id(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/rules", json={"rule": {**NEW_RULE, "id": "first"}}, headers=at(1))
    assert response.status_code == 409
    for bad in ("a/b", "export", "revisions"):
        response = client.post("/api/rules", json={"rule": {**NEW_RULE, "id": bad}}, headers=at(1))
        assert response.status_code == 422, bad
    assert db.revision() == 1


def test_replace_a_rule_keeps_its_place(client: TestClient, db: StateDB) -> None:
    rule = {k: v for k, v in NEW_RULE.items() if k != "id"}
    response = client.put("/api/rules/first", json={"rule": rule}, headers=at(1))
    assert response.status_code == 200
    assert _json(response)["rule"]["raw"]["conditions"] == NEW_RULE["conditions"]
    assert ids(db) == ["first", "second"]
    assert last_audit(db)["action"] == "rules.replace"


def test_replace_refuses_another_id_and_an_unknown_rule(client: TestClient) -> None:
    response = client.put("/api/rules/first", json={"rule": NEW_RULE}, headers=at(1))
    assert response.status_code == 422
    response = client.put("/api/rules/nope", json={"rule": NEW_RULE}, headers=at(1))
    assert response.status_code == 404


def test_an_unchanged_replace_makes_no_revision(client: TestClient, db: StateDB) -> None:
    rule = db.load()["rules"][1]
    response = client.put("/api/rules/second", json={"rule": rule}, headers=at(1))
    assert response.status_code == 200
    assert (_json(response)["revision"], _json(response)["changed"]) == (1, False)
    assert db.revision() == 1


def test_delete_a_rule(client: TestClient, db: StateDB) -> None:
    response = client.delete("/api/rules/second", headers=at(1))
    assert _json(response)["deleted"] == "second"
    assert ids(db) == ["first"]
    assert client.delete("/api/rules/second", headers=at(2)).status_code == 404


def test_reorder(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/rules/reorder", json={"order": ["second", "first"]}, headers=at(1))
    assert _json(response)["order"] == ["second", "first"]
    assert ids(db) == ["second", "first"]
    for bad in (["first"], ["first", "first"], ["first", "second", "x"]):
        response = client.post("/api/rules/reorder", json={"order": bad}, headers=at(2))
        assert response.status_code == 422, bad
    assert db.revision() == 2


def test_a_write_applies_without_a_restart(client: TestClient, db: StateDB) -> None:
    client.post("/api/rules", json={"rule": NEW_RULE}, headers=at(1))
    rules = client.app.state.services.rules  # type: ignore[attr-defined]  # TestClient's app
    assert [r["id"] for r in rules.get_rules(resolved=False)] == ["first", "second", "third"]


# -- refs -----------------------------------------------------------------------------------------


def test_create_replace_and_delete_a_ref(client: TestClient, db: StateDB) -> None:
    body = {"field": "info.name", "operator": "==", "value": "z"}
    response = client.post(
        "/api/refs", json={"kind": "conditions", "name": "named", "body": body}, headers=at(1)
    )
    assert response.status_code == 201
    assert _json(response)["ref"]["raw"] == body
    assert db.load()["refs"]["conditions"]["named"] == body
    response = client.post(
        "/api/refs", json={"kind": "conditions", "name": "named", "body": body}, headers=at(2)
    )
    assert response.status_code == 409
    response = client.put("/api/refs/vars/ratio", json={"body": 5}, headers=at(2))
    assert _json(response)["ref"]["resolved"] == 5
    response = client.delete("/api/refs/conditions/named", headers=at(3))
    assert response.status_code == 200
    assert "named" not in db.load()["refs"]["conditions"]
    assert client.put("/api/refs/vars/nope", json={"body": 1}, headers=at(4)).status_code == 404
    assert client.delete("/api/refs/vars/nope", headers=at(4)).status_code == 404


def test_a_ref_kind_must_be_known(client: TestClient) -> None:
    response = client.post(
        "/api/refs", json={"kind": "other", "name": "x", "body": 1}, headers=at(1)
    )
    assert response.status_code == 422


def test_rename_a_condition_rewrites_every_ref(client: TestClient, db: StateDB) -> None:
    response = client.post(
        "/api/refs/conditions/seeded/rename", json={"name": "ripe"}, headers=at(1)
    )
    assert response.status_code == 200
    data = _json(response)
    assert data["changed_rules"] == ["first"]
    assert data["ref"]["name"] == "ripe"
    raw = db.load()
    assert raw["rules"][0]["conditions"] == {"all": [{"$ref": "conditions.ripe"}]}
    assert "seeded" not in raw["refs"]["conditions"]
    assert analysis.undefined(raw) == []
    assert last_audit(db)["action"] == "refs.rename"


def test_rename_a_var_rewrites_every_token(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/refs/vars/ratio/rename", json={"name": "floor"}, headers=at(1))
    data = _json(response)
    assert data["changed_rules"] == ["second"]
    assert data["changed_refs"] == ["conditions.seeded"]
    raw = db.load()
    assert raw["refs"]["conditions"]["seeded"]["value"] == "${vars.floor}"
    assert raw["rules"][1]["conditions"]["all"][1]["value"] == "${vars.floor}"
    assert analysis.undefined(raw) == []


def test_rename_refuses_a_taken_name_and_an_unknown_ref(client: TestClient) -> None:
    client.post(
        "/api/refs",
        json={
            "kind": "conditions",
            "name": "other",
            "body": {"field": "info.name", "operator": "==", "value": "q"},
        },
        headers=at(1),
    )
    response = client.post(
        "/api/refs/conditions/seeded/rename", json={"name": "other"}, headers=at(2)
    )
    assert response.status_code == 409
    response = client.post("/api/refs/conditions/nope/rename", json={"name": "x"}, headers=at(2))
    assert response.status_code == 404


# -- extract and inline ---------------------------------------------------------------------------


def test_extract_a_condition_previews_then_applies(client: TestClient, db: StateDB) -> None:
    body = {"rule": "second", "path": "conditions.all[0]", "name": "named-x", "dry_run": True}
    response = client.post("/api/refactor/extract", json=body, headers=KEY)
    assert response.status_code == 200
    preview = _json(response)
    assert preview["dry_run"] is True
    assert preview["revision"] == 1
    assert preview["ref"] == {
        "kind": "conditions",
        "name": "named-x",
        "body": {"field": "info.name", "operator": "==", "value": "x"},
    }
    (change,) = preview["changes"]
    assert change["rule"] == "second"
    assert change["after"]["conditions"]["all"][0] == {"$ref": "conditions.named-x"}
    assert db.revision() == 1

    body["dry_run"] = False
    data = _json(client.post("/api/refactor/extract", json=body, headers=at(1)))
    assert data["revision"] == 2
    raw = db.load()
    assert raw["rules"][1] == change["after"]
    assert raw["refs"]["conditions"]["named-x"] == preview["ref"]["body"]
    assert last_audit(db)["action"] == "refs.extract"


def test_extract_a_run_of_actions_and_every_copy(client: TestClient, db: StateDB) -> None:
    # The same two actions in a new rule, so replace_copies has a copy to replace
    rule = {
        **NEW_RULE,
        "actions": [{"type": "stop"}, {"type": "add_tag", "params": {"tags": ["done"]}}],
    }
    client.post("/api/rules", json={"rule": rule}, headers=at(1))
    body = {"rule": "second", "path": "actions", "name": "finish", "replace_copies": True}
    data = _json(client.post("/api/refactor/extract", json=body, headers=at(2)))
    assert sorted(c["rule"] for c in data["changes"]) == ["second", "third"]
    raw = db.load()
    assert raw["rules"][1]["actions"] == [{"$ref": "actions.finish"}]
    assert raw["rules"][2]["actions"] == [{"$ref": "actions.finish"}]
    assert raw["refs"]["actions"]["finish"] == rule["actions"]

    span = {"rule": "first", "path": "actions[0:1]", "name": "x", "dry_run": True}
    response = client.post("/api/refactor/extract", json=span, headers=KEY)
    assert response.status_code == 200  # a span is a list of actions


def test_extract_lists_a_rule_with_two_copies_once(client: TestClient) -> None:
    block = {"field": "info.name", "operator": "==", "value": "x"}
    rule = {**NEW_RULE, "conditions": {"all": [block, {"none": [block]}]}}
    client.post("/api/rules", json={"rule": rule}, headers=at(1))
    body = {"rule": "third", "path": "conditions.all[0]", "name": "nx", "replace_copies": True}
    data = _json(client.post("/api/refactor/extract", json={**body, "dry_run": True}, headers=KEY))
    assert sorted(c["rule"] for c in data["changes"]) == ["second", "third"]
    (third,) = [c for c in data["changes"] if c["rule"] == "third"]
    assert third["after"]["conditions"]["all"][1] == {"none": [{"$ref": "conditions.nx"}]}


def test_extract_refuses_a_bad_path(client: TestClient) -> None:
    for path in ("conditions.all[9]", "context", "nope", "conditions.all[0"):
        body = {"rule": "second", "path": path, "name": "y", "dry_run": True}
        response = client.post("/api/refactor/extract", json=body, headers=KEY)
        assert response.status_code == 422, path
    body = {"rule": "nope", "path": "conditions", "name": "y", "dry_run": True}
    assert client.post("/api/refactor/extract", json=body, headers=KEY).status_code == 404


def test_inline_previews_then_applies_and_drops_the_ref(client: TestClient, db: StateDB) -> None:
    body = {"kind": "actions", "name": "stop-it", "dry_run": True}
    preview = _json(client.post("/api/refactor/inline", json=body, headers=KEY))
    (change,) = preview["changes"]
    assert change["after"]["actions"] == [{"type": "stop"}]  # a list block is spliced in
    assert db.revision() == 1
    body["dry_run"] = False
    data = _json(client.post("/api/refactor/inline", json=body, headers=at(1)))
    assert data["revision"] == 2
    raw = db.load()
    assert raw["rules"][0]["actions"] == [{"type": "stop"}]
    assert "actions" not in raw.get("refs", {}) or "stop-it" not in raw["refs"]["actions"]


def test_inline_can_keep_the_ref(client: TestClient, db: StateDB) -> None:
    body = {"kind": "conditions", "name": "seeded", "keep": True}
    client.post("/api/refactor/inline", json=body, headers=at(1))
    raw = db.load()
    assert "seeded" in raw["refs"]["conditions"]
    assert raw["rules"][0]["conditions"]["all"][0]["field"] == "info.ratio"


# -- revisions ------------------------------------------------------------------------------------


def test_revisions_are_paged_newest_first(client: TestClient, db: StateDB) -> None:
    for _ in range(3):
        db.replace(db.load(), actor="test", source="test")
    data = _json(client.get("/api/rules/revisions", headers=KEY))
    assert (data["total"], data["limit"], data["offset"]) == (4, 50, 0)
    assert [r["revision"] for r in data["revisions"]] == [4, 3, 2, 1]
    data = _json(client.get("/api/rules/revisions?limit=1000&offset=1", headers=KEY))
    assert data["limit"] == 200
    assert [r["revision"] for r in data["revisions"]] == [3, 2, 1]


def test_one_revision_with_its_text_and_diff(client: TestClient, db: StateDB) -> None:
    client.delete("/api/rules/second", headers=at(1))
    data = _json(client.get("/api/rules/revisions/2", headers=KEY))
    assert data["revision"] == 2
    assert [r["id"] for r in data["ruleset"]["rules"]] == ["first"]
    assert "id: first" in data["content"]
    assert "-  id: second" in data["diff"] or "- id: second" in data["diff"]
    assert client.get("/api/rules/revisions/9", headers=KEY).status_code == 404
    assert client.get("/api/rules/revisions/x", headers=KEY).status_code == 404


def test_restore_makes_a_new_revision_of_an_old_one(client: TestClient, db: StateDB) -> None:
    first = db.load()
    client.delete("/api/rules/second", headers=at(1))
    response = client.post("/api/rules/revisions/1/restore", headers=at(2))
    assert _json(response)["revision"] == 3
    assert db.load() == first
    assert last_audit(db)["action"] == "rules.restore"
    assert client.post("/api/rules/revisions/9/restore", headers=at(3)).status_code == 404


# -- export and import ----------------------------------------------------------------------------


def test_export_is_yaml_with_the_revision(client: TestClient, db: StateDB) -> None:
    response = client.get("/api/rules/export", headers=KEY)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/yaml")
    assert response.headers["ETag"] == '"1"'
    assert yaml.safe_load(response.text) == db.load()


def test_export_then_import_round_trips_with_the_schedule(client: TestClient, db: StateDB) -> None:
    before = db.load()
    assert before["schedule"] == SCHEDULE
    text = client.get("/api/rules/export", headers=KEY).text
    response = client.post("/api/rules/import", json={"content": text}, headers=at(1))
    assert response.status_code == 200
    assert _json(response)["saved"] is False  # the same ruleset: no new revision
    edited = text.replace("value: x", "value: xx")
    data = _json(client.post("/api/rules/import", json={"content": edited}, headers=at(1)))
    assert (data["saved"], data["revision"]) == (True, 2)
    after = db.load()
    assert after["schedule"] == SCHEDULE
    assert last_audit(db)["action"] == "rules.import"


def test_import_without_a_schedule_key_leaves_the_schedule(client: TestClient, db: StateDB) -> None:
    response = client.post("/api/rules/import", json={"content": RULES}, headers=at(1))
    assert response.status_code == 200
    assert db.load()["schedule"] == SCHEDULE


def test_import_with_an_empty_schedule_clears_it(client: TestClient, db: StateDB) -> None:
    text = RULES + "schedule: []\n"
    response = client.post("/api/rules/import", json={"content": text}, headers=at(1))
    assert response.status_code == 200
    assert "schedule" not in db.load()


def test_put_rules_source_is_gone(client: TestClient) -> None:
    response = client.put("/api/rules/source", json={"content": RULES}, headers=at(1))
    assert response.status_code == 405
    assert client.get("/api/rules/source", headers=KEY).status_code == 200


# -- routing --------------------------------------------------------------------------------------

FIXED = ("export", "import", "revisions", "reorder", "catalog", "history", "validate", "source")


def test_no_fixed_path_is_captured_by_rule_id(client: TestClient) -> None:
    """Every /api/rules/<fixed> route comes before /api/rules/{rule_id} for its method"""
    routes = [r for r in client.app.routes if isinstance(r, Route)]  # type: ignore[attr-defined]
    for method in ("GET", "PUT", "POST", "DELETE"):
        paths = [r.path for r in routes if method in (r.methods or ())]
        if "/api/rules/{rule_id}" not in paths:
            continue
        capture = paths.index("/api/rules/{rule_id}")
        for name in FIXED:
            fixed = f"/api/rules/{name}"
            if fixed in paths:
                assert paths.index(fixed) < capture, (method, fixed)
    assert (
        client.get("/api/rules/export", headers=KEY)
        .headers["content-type"]
        .startswith("application/yaml")
    )
    assert "revisions" in _json(client.get("/api/rules/revisions", headers=KEY))
