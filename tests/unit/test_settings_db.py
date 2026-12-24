"""The database settings layer (records 0009 point 5, 0011, 0015 point 3).

Precedence ``_FILE`` > env > the state database > config.yaml > default; what may be stored
(never a secret, never a bootstrap or sign-in setting); a save validated before it is written,
audited, applied at once when it is live-safe and flagged for a restart when it is not; the
admin routes; ``qbt-rules config`` naming the stored source. Secret values are generated per
test and asserted absent from every response, audit row, log line and export.
"""

from __future__ import annotations

import contextlib
import json
import logging
import secrets
import sqlite3
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from qbt_rules import api
from qbt_rules.config import (
    LIVE_FIELDS,
    SETTINGS,
    STORABLE,
    ConfigError,
    load_config,
    load_effective,
)
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.queue_manager import QueueManager
from qbt_rules.scheduler import Scheduler
from qbt_rules.state import SCHEMA_VERSION, SETTINGS_VERSION, StateDB, open_state
from tests.unit.test_api_routes import API_KEY, KEY, StubWorker
from tests.unit.test_api_routes import queue as queue

RULES = """\
version: 1
rules:
  - id: first
    context: weekly
    conditions: {all: [{field: info.name, operator: "==", value: x}]}
    actions: [{type: stop}]
"""

BOOTSTRAP = ("listen.host", "listen.port", "state_dir", "state.path", "rules.file")


def store(db: StateDB, **values: Any) -> None:
    """Rows written straight into the settings table, as an earlier save would have."""
    with contextlib.closing(sqlite3.connect(db.path)) as conn, conn:
        for key, value in values.items():
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key.replace("__", "."), json.dumps(value)),
            )


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "rules.yml").write_text(RULES)
    return directory


@pytest.fixture
def db(state_dir: Path) -> StateDB:
    return open_state(state_dir / "state.db", state_dir / "rules.yml")


@pytest.fixture
def fixture_secrets() -> dict[str, str]:
    """A generated value for every secret setting: never a real one, never the same twice."""
    return {s.env: f"fixture-{secrets.token_hex(12)}" for s in SETTINGS if s.secret}


# -- what may be stored -------------------------------------------------------------------------


def test_no_secret_is_storable() -> None:
    assert not [s.key for s in SETTINGS if s.secret and s.key in STORABLE]


def test_sign_in_and_bootstrap_settings_are_not_storable() -> None:
    keys = {s.key for s in SETTINGS}
    sign_in = {k for k in keys if k.startswith(("oidc.", "auth."))}
    assert sign_in
    assert not (sign_in | set(BOOTSTRAP)) & set(STORABLE)
    assert "schedule" not in STORABLE  # its own tables (record 0009)


def test_every_storable_key_is_a_setting_and_live_ones_name_config_fields() -> None:
    keys = {s.key for s in SETTINGS}
    assert set(STORABLE) <= keys
    assert set(LIVE_FIELDS) <= set(STORABLE)
    assert STORABLE["logging.level"] is True
    assert STORABLE["qbittorrent.host"] is False


# -- precedence ---------------------------------------------------------------------------------


def test_stored_beats_the_file_and_the_default(write_config: Callable[..., Path]) -> None:
    path = write_config("logging:\n  level: WARNING\n")
    cfg = load_config(path, {}, stored={"logging.level": "DEBUG", "dry_run": True})
    assert (cfg.log_level, cfg.sources["logging.level"]) == ("DEBUG", "stored")
    assert (cfg.dry_run, cfg.sources["dry_run"]) == (True, "stored")


def test_env_and_file_variable_beat_stored(
    write_config: Callable[..., Path], tmp_path: Path
) -> None:
    path = write_config("logging:\n  level: ERROR\n")
    (tmp_path / "dry").write_text("false\n")
    env = {"QBT_RULES_LOGGING_LEVEL": "WARNING", "QBT_RULES_DRY_RUN_FILE": str(tmp_path / "dry")}
    cfg = load_config(path, env, stored={"logging.level": "DEBUG", "dry_run": True})
    assert (cfg.log_level, cfg.sources["logging.level"]) == ("WARNING", "QBT_RULES_LOGGING_LEVEL")
    assert (cfg.dry_run, cfg.sources["dry_run"]) == (False, "QBT_RULES_DRY_RUN_FILE")


def test_a_stored_value_is_checked_like_any_other(write_config: Callable[..., Path]) -> None:
    with pytest.raises(ConfigError, match=r"logging\.level"):
        load_config(write_config(""), {}, stored={"logging.level": "LOUD"})


def test_a_stored_legacy_path_is_refused(write_config: Callable[..., Path]) -> None:
    with pytest.raises(ConfigError, match=r"backup\.path.*/config"):
        load_config(write_config(""), {}, stored={"backup.path": "/config/backups"})


def test_a_stored_row_that_may_not_be_stored_is_ignored_with_a_warning(
    write_config: Callable[..., Path], fixture_secrets: dict[str, str]
) -> None:
    cfg = load_config(
        write_config(""),
        {},
        stored={
            "listen.port": 9999,
            "qbittorrent.password": fixture_secrets[_env("qbittorrent.password")],
        },
    )
    assert cfg.port == 5000
    assert not cfg.qbt_password
    assert any("listen.port" in w for w in cfg.warnings)
    assert all(fixture_secrets[_env("qbittorrent.password")] not in w for w in cfg.warnings)


def _env(key: str) -> str:
    return next(s.env for s in SETTINGS if s.key == key)


# -- loading at start ---------------------------------------------------------------------------


def test_load_effective_reads_the_state_database(state_dir: Path, db: StateDB) -> None:
    store(db, logging__level="DEBUG", backup__keep=3)
    cfg = load_effective(state_dir / "missing.yaml", {"QBT_RULES_STATE_DIR": str(state_dir)})
    assert (cfg.log_level, cfg.backup_keep) == ("DEBUG", 3)
    assert cfg.sources["backup.keep"] == "stored"


def test_load_effective_drops_a_bad_stored_row_and_keeps_the_rest(
    state_dir: Path, db: StateDB
) -> None:
    store(db, logging__level="LOUD", backup__keep=3)
    cfg = load_effective(state_dir / "missing.yaml", {"QBT_RULES_STATE_DIR": str(state_dir)})
    assert (cfg.log_level, cfg.backup_keep) == ("INFO", 3)
    assert any("logging.level" in w for w in cfg.warnings)


def test_load_effective_without_a_database_is_load_config(tmp_path: Path) -> None:
    cfg = load_effective(tmp_path / "missing.yaml", {"QBT_RULES_STATE_DIR": str(tmp_path)})
    assert cfg.sources["logging.level"] == "default"
    assert not (tmp_path / "state.db").exists()  # reading never creates it


def test_the_migration_adds_the_settings_table(db: StateDB) -> None:
    assert SCHEMA_VERSION >= SETTINGS_VERSION
    assert db.schema_version() == SCHEMA_VERSION
    assert db.stored_settings() == {}


# -- the routes ---------------------------------------------------------------------------------


Make = Callable[..., TestClient]


@pytest.fixture
def make(state_dir: Path, db: StateDB, queue: MagicMock) -> Make:
    def build(env: dict[str, str] | None = None, scheduler: Any = None) -> TestClient:
        environ = {
            "QBT_RULES_STATE_DIR": str(state_dir),
            "QBT_RULES_SERVER_API_KEY": API_KEY,
            **(env or {}),
        }
        config_file = state_dir / "missing.yaml"
        settings = load_effective(config_file, environ)
        rules = RulesConfig(settings, state=db)
        worker = StubWorker()
        worker.notifications_config = {"service": settings.notify_service}  # type: ignore[attr-defined]
        worker.integrations_config = {}  # type: ignore[attr-defined]
        worker.cleanup_after = settings.cleanup_after  # type: ignore[attr-defined]
        services = api.Services(
            queue=cast(QueueManager, queue), worker=worker, rules=rules, scheduler=scheduler
        )
        app = api.create_app(settings, services, environ=environ)
        return TestClient(app)

    return build


@pytest.fixture
def client(make: Make) -> TestClient:
    return make()


def by_key(client: TestClient) -> dict[str, dict[str, Any]]:
    response = client.get("/api/settings", headers=KEY)
    assert response.status_code == 200, response.text
    return {item["key"]: item for item in response.json()["settings"]}


def test_get_lists_every_setting_with_its_metadata(client: TestClient) -> None:
    found = by_key(client)
    assert set(found) == {s.key for s in SETTINGS if not s.is_section}
    level = found["logging.level"]
    assert level["type"] == "str"
    assert level["default"] == "INFO"
    assert level["value"] == "INFO"
    assert level["source"] == "default"
    assert level["locked"] is False
    assert level["storable"] is True
    assert level["restart"] is False
    assert level["check"] == {"name": "one_of", "choices": ["DEBUG", "INFO", "WARNING", "ERROR"]}
    assert level["description"]
    assert found["listen.port"]["check"] == {"name": "port", "min": 1, "max": 65535}
    assert found["metrics.enabled"]["restart"] is True
    assert found["oidc.issuer"]["locked"] is True
    assert found["oidc.issuer"]["storable"] is False


def test_a_secret_is_shown_as_set_or_not_set_only(
    make: Make, fixture_secrets: dict[str, str]
) -> None:
    client = make(env={_env("qbittorrent.password"): fixture_secrets[_env("qbittorrent.password")]})
    found = by_key(client)
    password = found["qbittorrent.password"]
    assert password["secret"] is True
    assert password["set"] is True
    assert password["value"] is None
    assert password["default"] is None
    assert found["integrations.sonarr.api_key"]["set"] is False
    assert password["locked"] is True and password["storable"] is False


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_a_secret_is_never_writable(
    client: TestClient, db: StateDB, method: str, fixture_secrets: dict[str, str]
) -> None:
    value = fixture_secrets[_env("server.api_key")]
    response = client.request(
        method, "/api/settings/server.api_key", json={"value": value}, headers=KEY
    )
    assert response.status_code == 409
    assert value not in response.text
    assert db.stored_settings() == {}


@pytest.mark.parametrize("key", [*BOOTSTRAP, "oidc.issuer", "auth.key_login"])
def test_bootstrap_and_sign_in_settings_are_not_writable(
    client: TestClient, db: StateDB, key: str
) -> None:
    response = client.put(f"/api/settings/{key}", json={"value": "x"}, headers=KEY)
    assert response.status_code == 409, response.text
    assert "environment" in response.json()["message"]
    assert db.stored_settings() == {}


def test_an_unknown_key_is_404(client: TestClient) -> None:
    assert client.put("/api/settings/no.such", json={"value": 1}, headers=KEY).status_code == 404


def test_an_env_set_setting_is_locked_and_409_names_the_variable(make: Make, db: StateDB) -> None:
    client = make(env={"QBT_RULES_LOGGING_LEVEL": "WARNING"})
    level = by_key(client)["logging.level"]
    assert (level["source"], level["locked"], level["locked_by"]) == (
        "env",
        True,
        "QBT_RULES_LOGGING_LEVEL",
    )
    response = client.put("/api/settings/logging.level", json={"value": "DEBUG"}, headers=KEY)
    assert response.status_code == 409
    assert "QBT_RULES_LOGGING_LEVEL" in response.json()["message"]
    assert db.stored_settings() == {}


def test_a_stale_row_under_a_variable_can_still_be_removed(make: Make, db: StateDB) -> None:
    store(db, logging__level="DEBUG")
    client = make(env={"QBT_RULES_LOGGING_LEVEL": "WARNING"})
    response = client.delete("/api/settings/logging.level", headers=KEY)
    assert response.status_code == 200, response.text
    assert db.stored_settings() == {}
    assert response.json()["setting"]["source"] == "env"


def test_a_file_variable_reports_its_source(make: Make, tmp_path: Path) -> None:
    (tmp_path / "keep").write_text("4")
    client = make(env={"QBT_RULES_BACKUP_KEEP_FILE": str(tmp_path / "keep")})
    keep = by_key(client)["backup.keep"]
    assert (keep["source"], keep["value"], keep["locked_by"]) == (
        "_FILE",
        4,
        "QBT_RULES_BACKUP_KEEP_FILE",
    )


def test_put_validates_before_it_commits(client: TestClient, db: StateDB) -> None:
    for value in ("LOUD", 3, True):
        response = client.put("/api/settings/logging.level", json={"value": value}, headers=KEY)
        assert response.status_code == 422, response.text
    assert (
        client.put("/api/settings/backup.keep", json={"value": 0}, headers=KEY).status_code == 422
    )
    assert db.stored_settings() == {}


def test_put_stores_the_declared_spelling_and_applies_a_live_setting(
    client: TestClient, db: StateDB
) -> None:
    response = client.put("/api/settings/logging.level", json={"value": "debug"}, headers=KEY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["applied"] == "now"
    assert body["setting"]["value"] == "DEBUG"
    assert body["setting"]["source"] == "stored"
    assert db.stored_settings() == {"logging.level": "DEBUG"}
    app = cast(Any, client.app)
    assert app.state.config.log_level == "DEBUG"
    assert all(h.level == logging.DEBUG for h in logging.getLogger().handlers)


def test_live_settings_reach_the_running_parts(client: TestClient) -> None:
    app = cast(Any, client.app)
    for key, value in (
        ("dry_run", True),
        ("server.editor_enabled", False),
        ("notifications.service", "ntfy"),
        ("queue.cleanup_after", "2d"),
        ("integrations.trackie.url", "http://trackie:8000"),
    ):
        response = client.put(f"/api/settings/{key}", json={"value": value}, headers=KEY)
        assert response.status_code == 200, response.text
    services = app.state.services
    assert services.rules.is_dry_run() is True
    assert app.state.config.editor_enabled is False
    assert services.worker.notifications_config["service"] == "ntfy"
    assert services.worker.cleanup_after == 2 * 86400
    assert services.worker.integrations_config["trackie"]["url"] == "http://trackie:8000"
    assert client.get("/api/rules/source", headers=KEY).json()["editable"] is False


def _tasks(scheduler: Scheduler) -> dict[str, str]:
    return {slot["task"].name: slot["task"].cron for slot in scheduler._tasks}


def test_a_backup_setting_reschedules_the_backup_task(
    make: Make, queue: MagicMock, db: StateDB
) -> None:
    scheduler = Scheduler(queue=queue, entries=[], source=lambda: [])
    client = make(scheduler=scheduler)
    response = client.put("/api/settings/backup.enabled", json={"value": True}, headers=KEY)
    assert response.status_code == 200
    # The audit log's pruning is kept beside it, not dropped by the rebuild
    assert _tasks(scheduler) == {"backup": "0 3 * * *", "audit-prune": api.AUDIT_PRUNE_CRON}
    response = client.put("/api/settings/backup.schedule", json={"value": "0 4 * * *"}, headers=KEY)
    assert response.status_code == 200
    assert _tasks(scheduler)["backup"] == "0 4 * * *"
    assert client.delete("/api/settings/backup.enabled", headers=KEY).status_code == 200
    assert "backup" not in _tasks(scheduler)
    response = client.put("/api/settings/audit.cleanup_after", json={"value": "0"}, headers=KEY)
    assert response.status_code == 200
    assert _tasks(scheduler) == {}


def test_a_restart_setting_is_stored_but_not_applied(client: TestClient, db: StateDB) -> None:
    app = cast(Any, client.app)
    response = client.put("/api/settings/metrics.enabled", json={"value": True}, headers=KEY)
    assert response.status_code == 200, response.text
    assert response.json()["applied"] == "restart"
    assert response.json()["setting"]["restart"] is True
    assert response.json()["setting"]["value"] is True  # what the next start uses
    assert db.stored_settings() == {"metrics.enabled": True}
    assert app.state.config.metrics_enabled is False  # the running server is unchanged


def test_delete_resets_to_the_next_layer(client: TestClient, db: StateDB) -> None:
    client.put("/api/settings/backup.keep", json={"value": 3}, headers=KEY)
    response = client.delete("/api/settings/backup.keep", headers=KEY)
    assert response.status_code == 200, response.text
    assert response.json()["setting"]["value"] == 7
    assert response.json()["setting"]["source"] == "default"
    assert db.stored_settings() == {}
    assert cast(Any, client.app).state.config.backup_keep == 7


def test_each_change_is_audited_with_old_new_and_actor(client: TestClient, db: StateDB) -> None:
    client.put("/api/settings/backup.keep", json={"value": 3}, headers=KEY)
    client.delete("/api/settings/backup.keep", headers=KEY)
    entries = [e for e in db.audit_entries() if e["action"].startswith("settings.")]
    assert [(e["action"], e["target"], e["actor"]) for e in entries] == [
        ("settings.reset", "backup.keep", "api-key:api-key"),
        ("settings.set", "backup.keep", "api-key:api-key"),
    ]
    assert entries[1]["detail"]["old"] == 7 and entries[1]["detail"]["new"] == 3
    assert entries[0]["detail"]["old"] == 3 and entries[0]["detail"]["new"] == 7


def test_secrets_never_reach_a_response_an_audit_row_a_log_or_an_export(
    make: Make,
    db: StateDB,
    fixture_secrets: dict[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = {k: v for k, v in fixture_secrets.items() if k != _env("server.api_key")}
    client = make(env=env)
    bodies = [client.get("/api/settings", headers=KEY).text]
    for key in [s.key for s in SETTINGS if s.secret]:
        value = fixture_secrets[_env(key)]
        bodies.append(client.put(f"/api/settings/{key}", json={"value": value}, headers=KEY).text)
        bodies.append(client.delete(f"/api/settings/{key}", headers=KEY).text)
    bodies.append(client.put("/api/settings/backup.keep", json={"value": 2}, headers=KEY).text)
    bodies.append(client.get("/api/audit", headers=KEY).text)
    bodies.append(client.get("/api/rules/export", headers=KEY).text)
    from qbt_rules.backup import create_backup

    archive = create_backup(db, tmp_path / "backups")
    with tarfile.open(archive) as tar:
        dumped = b"".join(
            f.read() for m in tar.getmembers() if (f := tar.extractfile(m)) is not None
        )
    audit = json.dumps(db.audit_entries(limit=200))
    stored = json.dumps(db.stored_settings())
    for value in fixture_secrets.values():
        if value == fixture_secrets[_env("server.api_key")]:
            continue
        for text in (*bodies, audit, stored, caplog.text):
            assert value not in text
        assert value.encode() not in dumped


# -- the CLI ------------------------------------------------------------------------------------


def test_cli_config_names_the_stored_source(
    state_dir: Path, db: StateDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qbt_rules.cli import app

    store(db, backup__keep=3)
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(state_dir))
    result = CliRunner().invoke(app, ["config", "--config", str(state_dir / "missing.yaml")])
    assert result.exit_code == 0, result.output
    assert "backup.keep = 3  (stored)" in result.output


# -- what the review found ----------------------------------------------------------------------


def test_a_row_that_fails_its_check_is_listed_and_can_be_removed(make: Make, db: StateDB) -> None:
    store(db, backup__schedule="not a cron")
    client = make()
    listed = client.get("/api/settings", headers=KEY).json()
    assert listed["warnings"] and "backup.schedule" in listed["warnings"][0]
    assert client.delete("/api/settings/backup.schedule", headers=KEY).status_code == 200
    assert db.stored_settings() == {}
    assert client.get("/api/settings", headers=KEY).json()["warnings"] == []


def test_a_row_that_is_not_json_is_read_as_its_text(make: Make, db: StateDB) -> None:
    with contextlib.closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('logging.level', 'DEBUG')")
    client = make()
    assert by_key(client)["logging.level"]["value"] == "DEBUG"
    assert (
        client.put("/api/settings/logging.level", json={"value": "INFO"}, headers=KEY).status_code
        == 200
    )


def test_a_save_applies_only_its_own_key(make: Make, state_dir: Path) -> None:
    client = make()
    app = cast(Any, client.app)
    # config.yaml changed since the start (to be picked up at the next one)
    (state_dir / "missing.yaml").write_text("dry_run: true\n")
    response = client.put(
        "/api/settings/notifications.service", json={"value": "ntfy"}, headers=KEY
    )
    assert response.status_code == 200
    assert app.state.config.notify_service == "ntfy"
    assert app.state.config.dry_run is False


def test_a_decimal_setting_takes_a_number(client: TestClient, db: StateDB) -> None:
    response = client.put(
        "/api/settings/integrations.trackie.timeout", json={"value": 2.5}, headers=KEY
    )
    assert response.status_code == 200, response.text
    assert db.stored_settings() == {"integrations.trackie.timeout": "2.5"}
    assert cast(Any, client.app).state.config.trackie_timeout == 2.5
    response = client.put("/api/settings/backup.keep", json={"value": 2.5}, headers=KEY)
    assert response.status_code == 422


def test_set_tasks_keeps_the_slot_the_loop_holds(queue: MagicMock) -> None:
    from qbt_rules.scheduler import Task

    task = Task("backup", "0 3 * * *", lambda: None)
    scheduler = Scheduler(queue=queue, entries=[], tasks=[task])
    held = scheduler._tasks[0]
    scheduler.set_tasks([Task("backup", "0 3 * * *", lambda: None)])
    # A backup running now sets next_fire on the dict the loop holds: the same one
    assert scheduler._tasks[0] is held


def test_a_restore_of_everything_applies_the_restored_live_settings(
    make: Make, db: StateDB, tmp_path: Path
) -> None:
    from qbt_rules.backup import create_backup

    store(db, dry_run=True)
    archive = create_backup(db, tmp_path / "archives").read_bytes()
    with contextlib.closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute("DELETE FROM settings")
    client = make()
    app = cast(Any, client.app)
    assert app.state.config.dry_run is False
    gzip = {**KEY, "Content-Type": "application/gzip"}
    sha = client.post(
        "/api/backup/restore",
        params={"preview": "1", "scope": "all"},
        content=archive,
        headers=gzip,
    ).json()["sha256"]
    response = client.post(
        "/api/backup/restore",
        params={"confirm": sha, "scope": "all"},
        content=archive,
        headers=gzip,
    )
    assert response.status_code == 200, response.text
    assert app.state.config.dry_run is True
    assert app.state.services.rules.is_dry_run() is True


def test_rows_that_fail_only_together_start_without_stored_settings(
    write_config: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from qbt_rules import config as config_module

    real = config_module.load_config

    def fussy(*args: Any, stored: Any = None, **kwargs: Any) -> Any:
        if stored and len(stored) > 1:
            raise ConfigError("these two disagree")
        return real(*args, stored=stored, **kwargs)

    monkeypatch.setattr(config_module, "load_config", fussy)
    cfg, kept = config_module.load_with_stored(
        write_config(""), {}, {"backup.keep": 3, "logging.level": "DEBUG"}
    )
    assert kept == {}
    assert (cfg.backup_keep, cfg.log_level) == (7, "INFO")
    assert any("not used together" in w for w in cfg.warnings)
