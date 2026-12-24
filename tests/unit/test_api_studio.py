"""The Studio's read routes (api_studio.py): rules, refs, analysis, stats, contexts."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from interpose.secret import Secret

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
    broken: {$ref: conditions.nowhere}
  actions:
    stop-it: [{type: stop}]
rules:
  - id: first
    context: weekly
    conditions: {all: [{$ref: conditions.seeded}]}
    actions: [{$ref: actions.stop-it}]
  - id: second
    enabled: false
    conditions: {all: [{field: info.name, operator: "==", value: x}]}
    actions: [{type: stop}]
schedule-note: kept
"""


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    (tmp_path / "config.yaml").write_text(
        "qbittorrent:\n  host: http://localhost:8080\n"
        "schedule:\n  - {cron: '0 3 * * *', context: nightly}\n"
    )
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "rules.yml").write_text(RULES)
    return directory


@pytest.fixture
def db(state_dir: Path) -> StateDB:
    return open_state(state_dir / "state.db", state_dir / "rules.yml")


@pytest.fixture
def client(state_dir: Path, db: StateDB, queue: MagicMock) -> TestClient:
    settings = load_config(
        state_dir.parent / "config.yaml", {"QBT_RULES_STATE_DIR": str(state_dir)}
    )
    rules = RulesConfig(dataclasses.replace(settings, api_key=Secret(API_KEY)), state=db)
    return _client(rules.settings, queue, StubWorker(), rules=rules)


def test_rules_list_has_revision_raw_and_resolved(client: TestClient) -> None:
    response = client.get("/api/rules", headers=KEY)
    data = _json(response)
    assert data["revision"] == 1
    assert response.headers["ETag"] == '"1"'
    first, second = data["rules"]
    assert (first["id"], first["position"], first["enabled"]) == ("first", 0, True)
    assert first["raw"]["conditions"] == {"all": [{"$ref": "conditions.seeded"}]}
    assert first["resolved"]["conditions"] == {
        "all": [{"field": "info.ratio", "operator": ">=", "value": 2}]
    }
    assert first["resolved"]["actions"] == [{"type": "stop"}]
    assert (second["enabled"], second["resolve_error"]) == (False, None)


def test_one_rule_and_an_unknown_one(client: TestClient) -> None:
    data = _json(client.get("/api/rules/second", headers=KEY))
    assert data["rule"]["id"] == "second"
    assert data["revision"] == 1
    response = client.get("/api/rules/nope", headers=KEY)
    assert response.status_code == 404
    assert _json(response)["message"] == "No rule nope"


def test_refs_list_and_one(client: TestClient) -> None:
    data = _json(client.get("/api/refs", headers=KEY))
    assert data["revision"] == 1
    by = {(r["kind"], r["name"]): r for r in data["refs"]}
    seeded = by[("conditions", "seeded")]
    assert seeded["raw"]["value"] == "${vars.ratio}"
    assert seeded["resolved"]["value"] == 2
    assert by[("vars", "ratio")]["resolved"] == 2
    broken = by[("conditions", "broken")]
    assert broken["resolved"] is None
    assert "nowhere" in broken["resolve_error"]
    one = _json(client.get("/api/refs/actions/stop-it", headers=KEY))
    assert one["ref"]["raw"] == [{"type": "stop"}] == one["ref"]["resolved"]
    assert one["revision"] == 1
    assert client.get("/api/refs/actions/nope", headers=KEY).status_code == 404


def test_analysis_route(client: TestClient) -> None:
    data = _json(client.get("/api/analysis/refs", headers=KEY))
    assert data["revision"] == 1
    assert data["where_used"]["conditions.seeded"]["rules"] == ["first"]
    assert "conditions.broken" in data["unused"]
    assert set(data) >= {"undefined", "inline_copies", "repeated_blocks", "order_check"}


def test_contexts_with_their_source(client: TestClient) -> None:
    data = _json(client.get("/api/contexts", headers=KEY))
    assert data["contexts"] == [
        {"name": "nightly", "source": ["schedule"]},
        {"name": "weekly", "source": ["rule"]},
    ]


def test_daily_stats(client: TestClient, db: StateDB) -> None:
    db.record_job(day="2026-12-01", context="weekly", failed=False, seconds=2, result=None)
    path = "/api/stats/daily?from=2026-12-01&to=2026-12-03"
    data = _json(client.get(path, headers=KEY))
    assert (data["from"], data["to"], data["by"]) == ("2026-12-01", "2026-12-03", "day")
    assert [(r["day"], r["jobs"]) for r in data["rows"]] == [("2026-12-01", 1)]
    by_context = _json(client.get(path + "&by=context", headers=KEY))
    assert by_context["rows"][0]["context"] == "weekly"
    assert _json(client.get(path + "&by=rule", headers=KEY))["rows"] == []
    assert _json(client.get(path + "&context=other", headers=KEY))["rows"] == []


@pytest.mark.parametrize(
    "query",
    [
        "from=2026-13-01",
        "from=20261201",
        "to=tomorrow",
        "from=2026-12-03&to=2026-12-01",
        "from=2025-01-01&to=2026-12-01",
        "by=year",
    ],
)
def test_daily_stats_refuses_bad_input(client: TestClient, query: str) -> None:
    assert client.get(f"/api/stats/daily?{query}", headers=KEY).status_code == 400


def test_daily_stats_defaults_to_the_last_30_days(client: TestClient) -> None:
    data = _json(client.get("/api/stats/daily", headers=KEY))
    assert data["rows"] == []
    assert data["from"] < data["to"]


def test_routes_need_the_state_database(queue: MagicMock, tmp_path: Path) -> None:
    settings = load_config(tmp_path / "missing.yaml", {"QBT_RULES_SERVER_API_KEY": API_KEY})
    client = _client(settings, queue, StubWorker())
    assert client.get("/api/rules", headers=KEY).status_code == 503
    assert client.get("/api/contexts", headers=KEY).status_code == 503


# -- auth ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api/rules",
        "/api/rules/first",
        "/api/refs",
        "/api/refs/actions/stop-it",
        "/api/analysis/refs",
        "/api/contexts",
        "/api/stats/daily",
    ],
)
def test_no_key_is_401(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401


def _login(client: TestClient) -> None:
    form = client.get("/login").text
    match = re.search(r'name="csrf_token" value="([^"]+)"', form)
    assert match is not None
    data = {"key": API_KEY, "next": "/", "csrf_token": match.group(1)}
    assert client.post("/login", data=data).status_code == 302


def test_a_session_reads_the_studio_routes_jobs_and_stats(client: TestClient) -> None:
    _login(client)
    for path in ("/api/rules", "/api/refs", "/api/stats/daily", "/api/jobs", "/api/stats"):
        assert client.get(path).status_code == 200, path


def test_a_session_still_cannot_cancel_a_job_or_read_metrics(client: TestClient) -> None:
    _login(client)
    assert client.delete("/api/jobs/job-1").status_code in (401, 403)
    assert client.get("/metrics").status_code in (401, 404)


# -- routing ---------------------------------------------------------------------------------------


def test_fixed_rules_paths_are_not_captured_by_the_rule_id_route(client: TestClient) -> None:
    """Were {rule_id} registered first, each of these would answer 404 "No rule source" """
    assert "content" in _json(client.get("/api/rules/source", headers=KEY))
    assert "versions" in _json(client.get("/api/rules/history", headers=KEY))
    assert (
        "fields" in _json(client.get("/api/rules/catalog", headers=KEY))
        or client.get("/api/rules/catalog", headers=KEY).status_code == 200
    )
