"""The project's settings and its own rules.

The engine (lookup order, coercion, ``_FILE``, YAML errors) is the settings library's, tested there;
these tests pin what is the project's: the keys and variables, the defaults, the checks, and
what load_config adds (${VAR} expansion, aliases and their warnings, refusals, all reported at
once, the schedule, the problems list).
"""

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from secret import Secret
from settings import Setting, Settings

from qbt_rules.config import (
    CONFIG_ENV,
    DEFAULT_CONFIG_PATH,
    ENV_PREFIX,
    LOG_LEVELS,
    PLACEHOLDER_API_KEY,
    SETTINGS,
    ConfigError,
    ScheduleEntry,
    duration_seconds,
    load_config,
)

# Every variable name the 0.10.x releases documented, with the setting it feeds. Deployments
# (the Unraid template, compose files, Kubernetes manifests) set these: a renamed variable
# breaks them, so this table changes only on purpose.
VARIABLES = [
    ("listen.host", "QBT_RULES_LISTEN_HOST"),
    ("listen.port", "QBT_RULES_LISTEN_PORT"),
    ("state_dir", "QBT_RULES_STATE_DIR"),
    ("dry_run", "QBT_RULES_DRY_RUN"),
    ("rules.file", "QBT_RULES_RULES_FILE"),
    ("state.path", "QBT_RULES_STATE_PATH"),
    ("backup.enabled", "QBT_RULES_BACKUP_ENABLED"),
    ("backup.path", "QBT_RULES_BACKUP_PATH"),
    ("backup.keep", "QBT_RULES_BACKUP_KEEP"),
    ("backup.schedule", "QBT_RULES_BACKUP_SCHEDULE"),
    ("backup.max_upload_mb", "QBT_RULES_BACKUP_MAX_UPLOAD_MB"),
    ("audit.cleanup_after", "QBT_RULES_AUDIT_CLEANUP_AFTER"),
    ("server.api_key", "QBT_RULES_SERVER_API_KEY"),
    ("server.workers", "QBT_RULES_SERVER_WORKERS"),
    ("server.editor_enabled", "QBT_RULES_SERVER_EDITOR_ENABLED"),
    ("oidc.issuer", "QBT_RULES_OIDC_ISSUER"),
    ("oidc.client_id", "QBT_RULES_OIDC_CLIENT_ID"),
    ("oidc.client_secret", "QBT_RULES_OIDC_CLIENT_SECRET"),
    ("oidc.scopes", "QBT_RULES_OIDC_SCOPES"),
    ("oidc.group_claim", "QBT_RULES_OIDC_GROUP_CLAIM"),
    ("oidc.group_roles", "QBT_RULES_OIDC_GROUP_ROLES"),
    ("oidc.redirect_url", "QBT_RULES_OIDC_REDIRECT_URL"),
    ("auth.key_login", "QBT_RULES_AUTH_KEY_LOGIN"),
    ("auth.api_key_role", "QBT_RULES_AUTH_API_KEY_ROLE"),
    ("auth.session_hours", "QBT_RULES_AUTH_SESSION_HOURS"),
    ("auth.session_secret", "QBT_RULES_AUTH_SESSION_SECRET"),
    ("auth.secure_cookie", "QBT_RULES_AUTH_SECURE_COOKIE"),
    ("client.server_url", "QBT_RULES_CLIENT_SERVER_URL"),
    ("client.api_key", "QBT_RULES_CLIENT_API_KEY"),
    ("queue.backend", "QBT_RULES_QUEUE_BACKEND"),
    ("queue.sqlite_path", "QBT_RULES_QUEUE_SQLITE_PATH"),
    ("queue.redis_url", "QBT_RULES_QUEUE_REDIS_URL"),
    ("queue.cleanup_after", "QBT_RULES_QUEUE_CLEANUP_AFTER"),
    ("qbittorrent.host", "QBT_RULES_QBITTORRENT_HOST"),
    ("qbittorrent.username", "QBT_RULES_QBITTORRENT_USERNAME"),
    ("qbittorrent.password", "QBT_RULES_QBITTORRENT_PASSWORD"),
    ("notifications.webhook_url", "QBT_RULES_NOTIFICATIONS_WEBHOOK_URL"),
    ("notifications.service", "QBT_RULES_NOTIFICATIONS_SERVICE"),
    ("integrations.sonarr.url", "QBT_RULES_INTEGRATIONS_SONARR_URL"),
    ("integrations.sonarr.api_key", "QBT_RULES_INTEGRATIONS_SONARR_API_KEY"),
    ("integrations.radarr.url", "QBT_RULES_INTEGRATIONS_RADARR_URL"),
    ("integrations.radarr.api_key", "QBT_RULES_INTEGRATIONS_RADARR_API_KEY"),
    ("integrations.trackie.url", "QBT_RULES_INTEGRATIONS_TRACKIE_URL"),
    ("integrations.trackie.max_age", "QBT_RULES_INTEGRATIONS_TRACKIE_MAX_AGE"),
    ("integrations.trackie.timeout", "QBT_RULES_INTEGRATIONS_TRACKIE_TIMEOUT"),
    ("metrics.enabled", "QBT_RULES_METRICS_ENABLED"),
    ("logging.level", "QBT_RULES_LOGGING_LEVEL"),
    ("logging.file", "QBT_RULES_LOGGING_FILE"),
    ("logging.max_bytes", "QBT_RULES_LOGGING_MAX_BYTES"),
    ("logging.backup_count", "QBT_RULES_LOGGING_BACKUP_COUNT"),
    ("logging.trace_mode", "QBT_RULES_LOGGING_TRACE_MODE"),
    ("logging.http_access", "QBT_RULES_LOGGING_HTTP_ACCESS"),
    # A list section: read from QBT_RULES_SCHEDULE_FILE (a YAML file) or the indexed
    # QBT_RULES_SCHEDULE_<N>_CRON / _CONTEXT, never the plain variable
    ("schedule", "QBT_RULES_SCHEDULE"),
]

SECRETS = {
    "server.api_key",
    "oidc.client_secret",
    "auth.session_secret",
    "client.api_key",
    "queue.redis_url",
    "qbittorrent.password",
    "notifications.webhook_url",
    "integrations.sonarr.api_key",
    "integrations.radarr.api_key",
}

# (variable, value, Config field, expected): each variable, set on its own, reaches its field
# with its type. The _FILE form of each is checked by test_every_variable_has_a_file_form.
ENV_CASES = [
    ("QBT_RULES_LISTEN_HOST", "127.0.0.1", "host", "127.0.0.1"),
    ("QBT_RULES_LISTEN_PORT", "8080", "port", 8080),
    ("QBT_RULES_STATE_DIR", "/srv/state", "state_dir", Path("/srv/state")),
    ("QBT_RULES_DRY_RUN", "true", "dry_run", True),
    ("QBT_RULES_DRY_RUN", "0", "dry_run", False),
    ("QBT_RULES_RULES_FILE", "/srv/rules.yml", "rules_file", Path("/srv/rules.yml")),
    ("QBT_RULES_SERVER_API_KEY", "k3y", "api_key", Secret("k3y")),
    ("QBT_RULES_SERVER_WORKERS", "1", "workers", 1),
    ("QBT_RULES_SERVER_EDITOR_ENABLED", "false", "editor_enabled", False),
    ("QBT_RULES_CLIENT_SERVER_URL", "http://qbtr:5000", "client_server_url", "http://qbtr:5000"),
    ("QBT_RULES_CLIENT_API_KEY", "c1ient", "client_api_key", Secret("c1ient")),
    ("QBT_RULES_QUEUE_BACKEND", "redis", "queue_backend", "redis"),
    ("QBT_RULES_QUEUE_SQLITE_PATH", "/srv/q.db", "sqlite_path", Path("/srv/q.db")),
    ("QBT_RULES_QUEUE_REDIS_URL", "redis://r:6379/1", "redis_url", Secret("redis://r:6379/1")),
    ("QBT_RULES_QUEUE_CLEANUP_AFTER", "2w", "cleanup_after", 1209600),
    ("QBT_RULES_QUEUE_CLEANUP_AFTER", "0", "cleanup_after", None),
    ("QBT_RULES_QBITTORRENT_HOST", "http://qbt:8080", "qbt_host", "http://qbt:8080"),
    ("QBT_RULES_QBITTORRENT_USERNAME", "me", "qbt_username", "me"),
    ("QBT_RULES_QBITTORRENT_PASSWORD", "pw", "qbt_password", Secret("pw")),
    ("QBT_RULES_NOTIFICATIONS_WEBHOOK_URL", "https://h/x", "webhook_url", Secret("https://h/x")),
    ("QBT_RULES_NOTIFICATIONS_SERVICE", "ntfy", "notify_service", "ntfy"),
    ("QBT_RULES_INTEGRATIONS_SONARR_URL", "http://s:8989", "sonarr_url", "http://s:8989"),
    ("QBT_RULES_INTEGRATIONS_SONARR_API_KEY", "s", "sonarr_api_key", Secret("s")),
    ("QBT_RULES_INTEGRATIONS_RADARR_URL", "http://r:7878", "radarr_url", "http://r:7878"),
    ("QBT_RULES_INTEGRATIONS_RADARR_API_KEY", "r", "radarr_api_key", Secret("r")),
    ("QBT_RULES_INTEGRATIONS_TRACKIE_URL", "http://t:8080", "trackie_url", "http://t:8080"),
    ("QBT_RULES_INTEGRATIONS_TRACKIE_MAX_AGE", "2 hours", "trackie_max_age", 7200),
    ("QBT_RULES_INTEGRATIONS_TRACKIE_TIMEOUT", "2.5", "trackie_timeout", 2.5),
    ("QBT_RULES_METRICS_ENABLED", "yes", "metrics_enabled", True),
    ("QBT_RULES_LOGGING_LEVEL", "debug", "log_level", "DEBUG"),
    ("QBT_RULES_LOGGING_FILE", "/srv/q.log", "log_file", Path("/srv/q.log")),
    ("QBT_RULES_LOGGING_MAX_BYTES", "0", "log_max_bytes", 0),
    ("QBT_RULES_LOGGING_BACKUP_COUNT", "2", "log_backup_count", 2),
    ("QBT_RULES_LOGGING_TRACE_MODE", "on", "trace_mode", True),
    ("QBT_RULES_LOGGING_HTTP_ACCESS", "true", "http_access", True),
    # Aliases: server.host and server.port feed listen.host and listen.port
    ("QBT_RULES_SERVER_HOST", "127.0.0.1", "host", "127.0.0.1"),
    ("QBT_RULES_SERVER_PORT", "8080", "port", 8080),
]

# (variables, the error names): refused at startup with what to set instead
REFUSED = [
    (
        {"CONFIG_DIR": "/config"},
        r"CONFIG_DIR is no longer read: .*/etc/qbt-rules.*QBT_RULES_CONFIG",
    ),
    (
        {"QBT_RULES_CONFIG_DIR": "/config"},
        r"QBT_RULES_CONFIG_DIR is no longer read: .*/var/lib/qbt-rules.*QBT_RULES_STATE_DIR",
    ),
    ({"QBT_RULES_CONFIG_DIR_FILE": "/x"}, r"QBT_RULES_CONFIG_DIR is no longer read"),
    ({"QBT_RULES_LOG_LEVEL": "DEBUG"}, r"use QBT_RULES_LOGGING_LEVEL"),
    (
        {"QBT_RULES_METRICS_MULTIPROC_DIR": "/run/m"},
        r"QBT_RULES_METRICS_MULTIPROC_DIR is no longer read: .*metrics\.enabled",
    ),
    ({"QBT_RULES_METRICS_MULTIPROC_DIR_FILE": "/x"}, r"MULTIPROC_DIR is no longer read"),
    ({"PROMETHEUS_MULTIPROC_DIR": "/run/m"}, r"PROMETHEUS_MULTIPROC_DIR is no longer read"),
    ({"QBT_RULES_QUEUE_SQLITE_PATH": "/config/qbt-rules.db"}, r"queue\.sqlite_path: .* /config"),
    ({"QBT_RULES_RULES_FILE": "/config/rules.yml"}, r"rules\.file: /config/rules\.yml is under"),
    ({"QBT_RULES_LOGGING_FILE": "/config/qbt-rules.log"}, r"logging\.file: .*Remove the setting"),
    ({"QBT_RULES_STATE_DIR": "/config"}, r"state_dir: /config is under /config"),
    (
        {"QBT_RULES_SERVER_PORT": "8080", "QBT_RULES_LISTEN_PORT": "9090"},
        r"QBT_RULES_SERVER_PORT and QBT_RULES_LISTEN_PORT are both set, to different values",
    ),
    (
        {"QBT_RULES_SCHEDULE_0_CRON": "* * * * *"},
        r"^schedule\[0\]\.context: QBT_RULES_SCHEDULE_0_CONTEXT is not set, but "
        r"QBT_RULES_SCHEDULE_0_CRON is$",
    ),
    (
        {"QBT_RULES_SCHEDULE_0_CRON": "nope", "QBT_RULES_SCHEDULE_0_CONTEXT": "c"},
        r"^schedule\[0\]\.cron: expected a cron expression such as '\*/30 \* \* \* \*', got "
        r"'nope' \(from QBT_RULES_SCHEDULE_0_CRON\)$",
    ),
    (
        {"QBT_RULES_SCHEDULE": "0 * * * *"},
        r"^schedule: QBT_RULES_SCHEDULE is set, but .* set QBT_RULES_SCHEDULE_FILE",
    ),
    ({"QBT_RULES_QUEUE_BACKEND": "postgres"}, r"queue\.backend: expected one of sqlite, redis"),
    ({"QBT_RULES_QUEUE_CLEANUP_AFTER": "soon"}, r"queue\.cleanup_after: expected seconds"),
    ({"QBT_RULES_NOTIFICATIONS_SERVICE": "irc"}, r"notifications\.service: expected one of"),
    ({"QBT_RULES_INTEGRATIONS_TRACKIE_TIMEOUT": "0"}, r"trackie\.timeout: must be greater"),
    ({"QBT_RULES_SERVER_WORKERS": "0"}, r"server\.workers: must be greater than 0"),
    # One process now (template-python decision 0008): Gunicorn's workers are gone
    ({"QBT_RULES_SERVER_WORKERS": "2"}, r"server\.workers: must be 1, got 2: .* one process"),
    ({"QBT_RULES_LOGGING_LEVEL": "loud"}, r"logging\.level: expected one of DEBUG"),
]

# (config file, the error names): what was renamed or is in the wrong place
REFUSED_FILES = [
    ("engine:\n  dry_run: true\n", r"engine\.dry_run is now dry_run"),
    (
        "metrics:\n  enabled: true\n  multiproc_dir: /tmp/m\n",
        r"metrics\.multiproc_dir is no longer read: .*one process",
    ),
    ("queue:\n  sqlite_path: /config/qbt-rules.db\n", r"queue\.sqlite_path: .* /config"),
    ("rules:\n  file: /config/rules.yml\n", r"rules\.file: /config/rules\.yml is under"),
    (
        "server:\n  port: 8080\nlisten:\n  port: 9090\n",
        r"server\.port and listen\.port are both set, to different values",
    ),
    # Errors name the item from 0, as the indexed variables do, and the file
    ("schedule: hourly\n", r"^schedule: expected a list of sections \(mappings\), got str \(from "),
    ("schedule:\n  - just a string\n", r"^schedule\[0\]: expected a section \(a mapping\)"),
    ("schedule:\n  - {context: c}\n", r"^schedule\[0\]\.cron: a required field, not set \(from "),
    ("schedule:\n  - {cron: '* * * * *'}\n", r"^schedule\[0\]\.context: a required field"),
    (
        "schedule:\n  - {cron: '* * * * *', context: a}\n  - {cron: nope, context: c}\n",
        r"^schedule\[1\]\.cron: expected a cron expression .*got 'nope' \(from .*config\.yaml\)$",
    ),
]


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    """Where the tests' config file goes; nothing is written until a test writes it."""
    return tmp_path / "config.yaml"


def test_keys_and_variables() -> None:
    assert [(s.key, s.env) for s in SETTINGS] == VARIABLES
    assert {s.key for s in SETTINGS if s.secret} == SECRETS
    assert CONFIG_ENV == "QBT_RULES_CONFIG"
    assert Path("/etc/qbt-rules/config.yaml") == DEFAULT_CONFIG_PATH


def test_defaults_when_no_file(config_path: Path) -> None:
    cfg = load_config(config_path, environ={})
    assert (cfg.host, cfg.port) == ("0.0.0.0", 5000)  # noqa: S104
    assert cfg.config_file == config_path
    # rules.yml is state: the editor writes it, and /etc/qbt-rules stays read-only
    assert cfg.rules_file == Path("/var/lib/qbt-rules/rules.yml")
    assert cfg.state_dir == Path("/var/lib/qbt-rules")
    assert cfg.sqlite_path == Path("/var/lib/qbt-rules/qbt-rules.db")
    assert cfg.history_dir == Path("/var/lib/qbt-rules/.history")
    assert cfg.log_file is None
    assert (cfg.log_level, cfg.log_max_bytes, cfg.log_backup_count) == ("INFO", 10485760, 5)
    assert cfg.dry_run is False
    assert cfg.cleanup_after == 7 * 86400
    assert (cfg.trackie_max_age, cfg.trackie_timeout) == (3 * 3600, 10.0)
    assert cfg.schedule == ()
    assert not cfg.api_key
    assert cfg.sources["listen.port"] == "default"
    assert cfg.sources["rules.file"] == "default: /var/lib/qbt-rules/rules.yml"
    assert cfg.warnings == ()
    assert cfg.values["queue.sqlite_path"] == "/var/lib/qbt-rules/qbt-rules.db"


def test_default_config_path(tmp_path: Path) -> None:
    path = tmp_path / "from-env.yaml"
    path.write_text("dry_run: true\n", encoding="utf-8")
    assert load_config(environ={"QBT_RULES_CONFIG": str(path)}).dry_run is True


@pytest.mark.parametrize(("variable", "value", "attr", "expected"), ENV_CASES)
def test_each_variable(
    config_path: Path, variable: str, value: str, attr: str, expected: object
) -> None:
    cfg = load_config(config_path, environ={variable: value})
    assert getattr(cfg, attr) == expected


@pytest.mark.parametrize(("variable", "value", "attr", "expected"), ENV_CASES)
def test_every_variable_has_a_file_form(
    tmp_path: Path, config_path: Path, variable: str, value: str, attr: str, expected: object
) -> None:
    secret = tmp_path / "value"
    secret.write_text(f"{value}\n", encoding="utf-8")
    cfg = load_config(config_path, environ={f"{variable}_FILE": str(secret)})
    assert getattr(cfg, attr) == expected


@pytest.mark.parametrize(("environ", "match"), REFUSED)
def test_refused_variables(config_path: Path, environ: dict[str, str], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_config(config_path, environ=environ)


@pytest.mark.parametrize(("text", "match"), REFUSED_FILES)
def test_refused_files(config_path: Path, text: str, match: str) -> None:
    config_path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(config_path, environ={})


def test_old_config_yml_beside_a_missing_config_yaml(tmp_path: Path) -> None:
    (tmp_path / "config.yml").write_text("server:\n  port: 5000\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"config\.yml is not read: the config file is now"):
        load_config(tmp_path / "config.yaml", environ={})


# -- every refusal at once ---------------------------------------------------------------------

# Production's 0.10.1 config.yml, as the side-by-side run found it: four refusals, then one
# found per run. Each must be in the first run's single error.
PRODUCTION_CONFIG = """\
engine:
  dry_run: false
logging:
  level: info
  file: /config/qbt-rules.log
queue:
  backend: sqlite
  sqlite_path: /config/qbt-rules.db
  cleanup_after: 7d
rules:
  file: /config/rules.yml
"""


def test_every_refusal_is_reported_at_once(config_path: Path) -> None:
    config_path.write_text(PRODUCTION_CONFIG, encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_config(config_path, environ={})
    message = str(caught.value)
    assert message.startswith("the configuration has 4 problems to fix before qbt-rules starts:")
    lines = message.splitlines()[1:]
    assert len(lines) == 4
    assert all(line.startswith("  - ") for line in lines)
    assert "engine.dry_run is now dry_run" in lines[0]
    for key, value in [
        ("rules.file", "/config/rules.yml"),
        ("queue.sqlite_path", "/config/qbt-rules.db"),
        ("logging.file", "/config/qbt-rules.log"),
    ]:
        assert any(
            f"{key}: {value} is under /config" in line and "Remove the setting" in line
            for line in lines
        ), key


def test_refusals_from_every_source_are_collected(tmp_path: Path, config_path: Path) -> None:
    (tmp_path / "rules.yml").write_text("rules: []\n", encoding="utf-8")  # the old place
    config_path.write_text(
        "metrics: {multiproc_dir: /tmp/m}\nserver: {port: 8080}\nlisten: {port: 9090}\n",
        encoding="utf-8",
    )
    sqlite_path = tmp_path / "sqlite-path"
    sqlite_path.write_text("/config/qbt-rules.db\n", encoding="utf-8")
    environ = {
        "CONFIG_DIR": "/config",
        "QBT_RULES_LOG_LEVEL": "DEBUG",
        "QBT_RULES_QUEUE_SQLITE_PATH_FILE": str(sqlite_path),
        "QBT_RULES_SERVER_HOST": "127.0.0.1",
        "QBT_RULES_LISTEN_HOST": "0.0.0.0",  # noqa: S104
        "QBT_RULES_STATE_DIR": str(tmp_path / "state"),
    }
    with pytest.raises(ConfigError) as caught:
        load_config(config_path, environ=environ)
    message = str(caught.value)
    expected = [
        r"CONFIG_DIR is no longer read: .*QBT_RULES_CONFIG",
        r"QBT_RULES_LOG_LEVEL is not a qbt-rules setting: use QBT_RULES_LOGGING_LEVEL",
        r"metrics\.multiproc_dir is no longer read",
        r"queue\.sqlite_path: /config/qbt-rules\.db is under /config.*"
        r"\(QBT_RULES_QUEUE_SQLITE_PATH_FILE\)",
        r"rules\.yml is not read: rules\.yml now lives in the state directory",
        r"QBT_RULES_SERVER_HOST and QBT_RULES_LISTEN_HOST are both set, to different values",
        r"server\.port and listen\.port are both set, to different values",
    ]
    assert message.startswith(f"the configuration has {len(expected)} problems")
    for pattern in expected:
        assert re.search(pattern, message), pattern


def test_an_unreadable_path_file_variable_is_reported_by_the_settings_library(
    tmp_path: Path, config_path: Path
) -> None:
    environ = {"QBT_RULES_STATE_DIR_FILE": str(tmp_path / "missing")}
    with pytest.raises(ConfigError, match=r"cannot read QBT_RULES_STATE_DIR_FILE"):
        load_config(config_path, environ=environ)


def test_one_refusal_is_its_message_alone(config_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_config(config_path, environ={"QBT_RULES_LOG_LEVEL": "DEBUG"})
    assert str(caught.value) == (
        "QBT_RULES_LOG_LEVEL is not a qbt-rules setting: use QBT_RULES_LOGGING_LEVEL"
    )


# -- rules.yml's old place, beside config.yaml ---------------------------------------------------


def test_rules_yml_beside_the_config_file_is_refused(tmp_path: Path, config_path: Path) -> None:
    # The 0.11 development line read /etc/qbt-rules/rules.yml until it moved to the state
    # directory: a copy left there would otherwise be silently ignored (no rules)
    old = tmp_path / "rules.yml"
    old.write_text("rules: []\n", encoding="utf-8")
    state = tmp_path / "state"
    with pytest.raises(ConfigError) as caught:
        load_config(config_path, environ={"QBT_RULES_STATE_DIR": str(state)})
    assert str(caught.value) == (
        f"{old} is not read: rules.yml now lives in the state directory, so the rules file is "
        f"{state / 'rules.yml'}. Move it there (writable by the server, for the rules editor), or "
        "point rules.file (QBT_RULES_RULES_FILE) at it"
    )


def test_rules_yml_beside_the_config_file_is_fine_once_moved(
    tmp_path: Path, config_path: Path
) -> None:
    (tmp_path / "rules.yml").write_text("rules: []\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "rules.yml").write_text("rules: []\n", encoding="utf-8")
    environ = {"QBT_RULES_STATE_DIR": str(state)}
    assert load_config(config_path, environ=environ).rules_file == state / "rules.yml"
    # Or pointed at where it is, or the state directory is the config directory
    environ = {
        "QBT_RULES_STATE_DIR": str(tmp_path / "empty"),
        "QBT_RULES_RULES_FILE": str(tmp_path / "rules.yml"),
    }
    assert load_config(config_path, environ=environ).rules_file == tmp_path / "rules.yml"
    environ = {"QBT_RULES_STATE_DIR": str(tmp_path)}
    assert load_config(config_path, environ=environ).rules_file == tmp_path / "rules.yml"


def test_file_values(config_path: Path) -> None:
    config_path.write_text(
        "listen: {port: 9000}\ndry_run: true\nqbittorrent: {host: 'http://q:1'}\n"
        "logging: {level: warning, file: qbt-rules.log}\nrules: {file: my-rules.yml}\n",
        encoding="utf-8",
    )
    cfg = load_config(config_path, environ={"QBT_RULES_STATE_DIR": "/srv"})
    assert (cfg.port, cfg.dry_run, cfg.qbt_host, cfg.log_level) == (
        9000,
        True,
        "http://q:1",
        "WARNING",
    )
    # Relative paths are under state_dir: the log and the rules file
    assert cfg.log_file == Path("/srv/qbt-rules.log")
    assert cfg.rules_file == Path("/srv/my-rules.yml")
    assert cfg.sources["listen.port"] == "file"


def test_env_overrides_file(config_path: Path) -> None:
    config_path.write_text("dry_run: true\n", encoding="utf-8")
    cfg = load_config(config_path, environ={"QBT_RULES_DRY_RUN": "false"})
    assert cfg.dry_run is False
    assert cfg.sources["dry_run"] == "QBT_RULES_DRY_RUN"


def test_variable_expansion(config_path: Path) -> None:
    config_path.write_text(
        "qbittorrent:\n  host: ${QB_HOST:-http://localhost:8080}\n  username: ${QB_USER}\n"
        "listen:\n  port: ${PORT:-5001}\n"
        "schedule:\n  - {cron: '${CRON:-0 * * * *}', context: hourly}\n",
        encoding="utf-8",
    )
    cfg = load_config(config_path, environ={"QB_HOST": "http://custom:9090", "QB_USER": "me"})
    assert (cfg.qbt_host, cfg.qbt_username, cfg.port) == ("http://custom:9090", "me", 5001)
    assert cfg.schedule == (ScheduleEntry(cron="0 * * * *", context="hourly"),)
    assert cfg.sources["qbittorrent.host"] == "file"
    # A real variable still beats the expanded file value
    cfg = load_config(config_path, environ={"QBT_RULES_LISTEN_PORT": "6000"})
    assert cfg.port == 6000
    assert cfg.sources["listen.port"] == "QBT_RULES_LISTEN_PORT"


def test_unset_reference_without_default_is_empty(config_path: Path) -> None:
    config_path.write_text("qbittorrent:\n  password: ${QB_PASS}\n", encoding="utf-8")
    assert not load_config(config_path, environ={}).qbt_password


def test_key_aliases(config_path: Path) -> None:
    # A 0.10.x config.yml has server.host and server.port: they still work
    config_path.write_text("server:\n  host: 127.0.0.1\n  port: 8080\n", encoding="utf-8")
    cfg = load_config(config_path, environ={})
    assert (cfg.host, cfg.port) == ("127.0.0.1", 8080)
    assert cfg.sources["listen.port"] == "file"
    # The same value under both names is fine
    config_path.write_text("server: {port: 8080}\nlisten: {port: 8080}\n", encoding="utf-8")
    assert load_config(config_path, environ={}).port == 8080


def test_key_aliases_warn(config_path: Path) -> None:
    # Design record 0001: the aliases work, with a deprecation warning naming the canonical key
    config_path.write_text("server:\n  host: 127.0.0.1\n  port: 8080\n", encoding="utf-8")
    assert load_config(config_path, environ={}).warnings == (
        f"{config_path}: server.host is deprecated: it is an alias of listen.host. Rename it to "
        "listen.host",
        f"{config_path}: server.port is deprecated: it is an alias of listen.port. Rename it to "
        "listen.port",
    )
    # Also when listen.port has the same value: server.port is still there to remove
    config_path.write_text("server: {port: 8080}\nlisten: {port: 8080}\n", encoding="utf-8")
    (warning,) = load_config(config_path, environ={}).warnings
    assert "server.port is deprecated" in warning
    # The canonical keys alone: no warning
    config_path.write_text("listen: {host: 127.0.0.1, port: 8080}\n", encoding="utf-8")
    assert load_config(config_path, environ={}).warnings == ()


@pytest.mark.parametrize(
    ("variable", "canonical"),
    [
        ("QBT_RULES_SERVER_HOST", "QBT_RULES_LISTEN_HOST"),
        ("QBT_RULES_SERVER_PORT", "QBT_RULES_LISTEN_PORT"),
    ],
)
def test_variable_aliases_warn(config_path: Path, variable: str, canonical: str) -> None:
    (warning,) = load_config(config_path, environ={variable: "8080"}).warnings
    assert warning.startswith(f"{variable} is deprecated: it is an alias of {canonical}")
    assert warning.endswith(f"set {canonical} instead")


def test_alias_file_variables_warn(tmp_path: Path, config_path: Path) -> None:
    value = tmp_path / "port"
    value.write_text("8080\n", encoding="utf-8")
    cfg = load_config(config_path, environ={"QBT_RULES_SERVER_PORT_FILE": str(value)})
    assert cfg.port == 8080
    (warning,) = cfg.warnings
    assert "QBT_RULES_SERVER_PORT_FILE is deprecated" in warning
    assert "set QBT_RULES_LISTEN_PORT_FILE instead" in warning


def test_variable_aliases(config_path: Path) -> None:
    cfg = load_config(config_path, environ={"QBT_RULES_SERVER_PORT": "8080"})
    assert cfg.port == 8080
    assert cfg.sources["listen.port"] == "QBT_RULES_SERVER_PORT (alias of QBT_RULES_LISTEN_PORT)"
    # The image sets QBT_RULES_LISTEN_HOST=0.0.0.0; the same value under the alias is fine
    env = {"QBT_RULES_LISTEN_HOST": "0.0.0.0", "QBT_RULES_SERVER_HOST": "0.0.0.0"}  # noqa: S104
    assert load_config(config_path, environ=env).host == "0.0.0.0"  # noqa: S104
    # A variable beats the file, the alias included
    config_path.write_text("listen: {port: 9000}\n", encoding="utf-8")
    assert load_config(config_path, environ={"QBT_RULES_SERVER_PORT": "8080"}).port == 8080


def test_schedule_from_file(config_path: Path) -> None:
    config_path.write_text(
        "schedule:\n  - {cron: '*/30 * * * *', context: cron}\n"
        "  - {cron: '0 3 * * *', context: nightly}\n",
        encoding="utf-8",
    )
    assert load_config(config_path, environ={}).schedule == (
        ScheduleEntry("*/30 * * * *", "cron"),
        ScheduleEntry("0 3 * * *", "nightly"),
    )


def test_schedule_variables_replace_the_file(tmp_path: Path, config_path: Path) -> None:
    config_path.write_text("schedule:\n  - {cron: '0 0 * * *', context: file}\n", encoding="utf-8")
    cron = tmp_path / "cron"
    cron.write_text("*/15 * * * *\n", encoding="utf-8")
    env = {
        "QBT_RULES_SCHEDULE_0_CRON_FILE": str(cron),
        "QBT_RULES_SCHEDULE_0_CONTEXT": "first",
        "QBT_RULES_SCHEDULE_1_CRON": "0 3 * * *",
        "QBT_RULES_SCHEDULE_1_CONTEXT": "second",
    }
    cfg = load_config(config_path, environ=env)
    assert cfg.schedule == (
        ScheduleEntry("*/15 * * * *", "first"),
        ScheduleEntry("0 3 * * *", "second"),
    )
    assert cfg.sources["schedule"] == "QBT_RULES_SCHEDULE_<N>_*"
    assert cfg.warnings == ()


def test_schedule_from_a_yaml_file_variable(tmp_path: Path, config_path: Path) -> None:
    # New in 0.11: QBT_RULES_SCHEDULE_FILE names a YAML list (a ConfigMap mount)
    config_path.write_text("schedule:\n  - {cron: '0 0 * * *', context: file}\n", encoding="utf-8")
    listed = tmp_path / "schedule.yaml"
    listed.write_text("- {cron: '0 5 * * *', context: mounted}\n", encoding="utf-8")
    cfg = load_config(config_path, environ={"QBT_RULES_SCHEDULE_FILE": str(listed)})
    assert cfg.schedule == (ScheduleEntry("0 5 * * *", "mounted"),)
    assert cfg.sources["schedule"] == "QBT_RULES_SCHEDULE_FILE"


# -- issue 61: each difference between the settings library and qbt-rules' own loader, pinned -----
# The schedule is the library's. ${VAR} expansion stays qbt-rules': the library's would silently
# change two working configurations (a variable set to "" with a :- default, and $${), and has
# no option to keep them, so these pin qbt-rules' behaviour.


def test_issue61_lone_context_variable_is_an_error(config_path: Path) -> None:
    # 0.11.1 ended the list at the first missing _CRON and ignored a lone _CONTEXT. The library
    # ends it only when none of an item's variables is set, so it is an error naming both.
    env = {"QBT_RULES_SCHEDULE_0_CRON": "0 * * * *", "QBT_RULES_SCHEDULE_0_CONTEXT": "a"}
    env["QBT_RULES_SCHEDULE_1_CONTEXT"] = "b"
    with pytest.raises(
        ConfigError,
        match=r"^schedule\[1\]\.cron: QBT_RULES_SCHEDULE_1_CRON is not set, but "
        r"QBT_RULES_SCHEDULE_1_CONTEXT is$",
    ):
        load_config(config_path, environ=env)


def test_issue61_variable_past_the_end_of_the_list_warns(config_path: Path) -> None:
    # 0.11.1 ignored it silently; now it is still ignored, with a warning the server logs
    env = {
        "QBT_RULES_SCHEDULE_0_CRON": "0 * * * *",
        "QBT_RULES_SCHEDULE_0_CONTEXT": "first",
        "QBT_RULES_SCHEDULE_2_CRON": "0 4 * * *",
        "QBT_RULES_SCHEDULE_2_CONTEXT": "unreached",
    }
    cfg = load_config(config_path, environ=env)
    assert cfg.schedule == (ScheduleEntry("0 * * * *", "first"),)
    # One per variable, by name; values are never in a warning
    assert cfg.warnings == tuple(
        f"ignored variable 'QBT_RULES_SCHEDULE_2_{field}' in the environment: the list "
        "'schedule' ends before it, as no QBT_RULES_SCHEDULE_1_* is set"
        for field in ("CONTEXT", "CRON")
    )


def test_issue61_empty_variable_with_a_default_stays_empty(config_path: Path) -> None:
    # Kept: a variable set to "" wins over the :- default (the library would give the default)
    config_path.write_text("qbittorrent:\n  username: ${QB_USER:-admin2}\n", encoding="utf-8")
    assert load_config(config_path, environ={"QB_USER": ""}).qbt_username == ""
    assert load_config(config_path, environ={}).qbt_username == "admin2"


def test_issue61_unset_variable_without_a_default_is_empty(config_path: Path) -> None:
    # Kept: no error (the library's default; its expand_unset="empty" would match this)
    config_path.write_text("qbittorrent:\n  username: ${QB_USER}x\n", encoding="utf-8")
    assert load_config(config_path, environ={}).qbt_username == "x"


def test_issue61_dollar_dollar_brace_is_not_an_escape(config_path: Path) -> None:
    # Kept: $${X} is "$" then ${X} expanded (the library would give a literal ${X})
    config_path.write_text("qbittorrent:\n  username: a$${QB_USER}\n", encoding="utf-8")
    assert load_config(config_path, environ={"QB_USER": "me"}).qbt_username == "a$me"


def test_issue61_a_name_that_is_not_a_variable_name_expands(config_path: Path) -> None:
    # Kept: ${vars.x} is looked up as written, so unset it is empty (the library: an error)
    config_path.write_text("qbittorrent:\n  username: u${vars.x}\n", encoding="utf-8")
    assert load_config(config_path, environ={}).qbt_username == "u"
    assert load_config(config_path, environ={"vars.x": "1"}).qbt_username == "u1"


def test_unknown_keys_and_variables_warn(config_path: Path) -> None:
    # The library's warnings join Config.warnings, which the server logs at startup
    config_path.write_text(
        "listne: {port: 1}\nschedule:\n  - {cron: '0 * * * *', contxt: c, context: c}\n",
        encoding="utf-8",
    )
    cfg = load_config(config_path, environ={"QBT_RULES_DRYRUN": "true"})
    assert cfg.warnings == (
        f"unknown key 'listne' in {config_path}: did you mean 'listen'?",
        f"unknown field 'schedule[0].contxt' in {config_path}: did you mean 'schedule[0].context'?",
        "unknown variable 'QBT_RULES_DRYRUN' in the environment: did you mean 'QBT_RULES_DRY_RUN'?",
    )


def test_aliases_warn_once(config_path: Path) -> None:
    # The server.* aliases are this module's: the library doesn't also call them unknown
    config_path.write_text("server:\n  port: 8080\n  api_key: k\n", encoding="utf-8")
    env = {"QBT_RULES_SERVER_HOST": "127.0.0.1"}
    (variable, key) = load_config(config_path, environ=env).warnings
    assert variable.startswith("QBT_RULES_SERVER_HOST is deprecated")
    assert "server.port is deprecated" in key


def test_unreadable_schedule_file_variable(tmp_path: Path, config_path: Path) -> None:
    env = {"QBT_RULES_SCHEDULE_0_CRON_FILE": str(tmp_path / "nope")}
    with pytest.raises(ConfigError, match=r"cannot read QBT_RULES_SCHEDULE_0_CRON_FILE"):
        load_config(config_path, environ=env)


def test_no_api_key_is_a_problem_not_an_error(config_path: Path) -> None:
    # The image's smoke test starts it with no configuration at all
    cfg = load_config(config_path, environ={})
    assert len(cfg.problems) == 1
    assert cfg.problems[0].startswith("server.api_key is not set")
    assert load_config(config_path, environ={"QBT_RULES_SERVER_API_KEY": "k"}).problems == ()


def test_the_old_placeholder_key_counts_as_unset(config_path: Path) -> None:
    config_path.write_text(
        f"server: {{api_key: {PLACEHOLDER_API_KEY}}}\nclient: {{api_key: {PLACEHOLDER_API_KEY}}}\n",
        encoding="utf-8",
    )
    cfg = load_config(config_path, environ={})
    assert not cfg.api_key
    assert not cfg.client_api_key
    assert "placeholder" in cfg.problems[0]


def test_secrets_are_masked(config_path: Path) -> None:
    cfg = load_config(config_path, environ={"QBT_RULES_QBITTORRENT_PASSWORD": "hunter2"})
    assert cfg.qbt_password.reveal() == "hunter2"
    assert str(cfg.qbt_password) == "********"
    assert "hunter2" not in repr(cfg)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("604800", 604800),
        ("7d", 604800),
        ("2w", 1209600),
        ("12h", 43200),
        ("30 days", 2592000),
        ("3 hours", 10800),
        ("1 minute", 60),
        ("0", 0),
        ("soon", None),
        ("7 fortnights", None),
    ],
)
def test_duration_seconds(text: str, seconds: int | None) -> None:
    assert duration_seconds(text) == seconds


def test_level_is_the_declared_spelling(config_path: Path) -> None:
    assert "INFO" in LOG_LEVELS
    for given in ("info", "Info", "INFO"):
        config_path.write_text(f"logging: {{level: {given}}}\n", encoding="utf-8")
        assert load_config(config_path, environ={}).log_level == "INFO"


def test_a_secret_setting(tmp_path: Path) -> None:
    # The pattern for a secret=True setting: read it with secret() and reveal() it where it's used.
    token = Setting("example.token", "", "A token.", secret=True)
    settings = Settings(ENV_PREFIX, (*SETTINGS, token), default_path=DEFAULT_CONFIG_PATH)
    path = tmp_path / "token"
    path.write_text("s3cret\n", encoding="utf-8")
    resolved = settings.resolve(
        tmp_path / "missing.yaml", {"QBT_RULES_EXAMPLE_TOKEN_FILE": str(path)}
    )
    assert resolved.secret("example.token").reveal() == "s3cret"
    with pytest.raises(TypeError, match=r"secret setting, not str: use secret\(\) and reveal\(\)"):
        resolved.str("example.token")


def test_top_level_must_be_mapping(write_config: Callable[..., Path]) -> None:
    with pytest.raises(ConfigError, match="the top level must be a mapping"):
        load_config(write_config("- a\n- b\n"), environ={})


def test_empty_file_is_defaults(write_config: Callable[..., Path]) -> None:
    assert load_config(write_config(""), environ={}).log_level == "INFO"


def test_invalid_yaml(write_config: Callable[..., Path]) -> None:
    with pytest.raises(ConfigError, match="cannot parse"):
        load_config(write_config("logging: [unclosed\n"), environ={})


def test_bad_port(config_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"listen\.port: expected int"):
        load_config(config_path, environ={"QBT_RULES_LISTEN_PORT": "http"})
    with pytest.raises(ConfigError, match=r"listen\.port: 70000 is not a TCP port"):
        load_config(config_path, environ={"QBT_RULES_LISTEN_PORT": "70000"})


def test_the_example_file_is_every_default() -> None:
    # contrib/qbt-rules.example.yaml lists every setting, each with its default
    example = Path(__file__).resolve().parents[2] / "contrib" / "qbt-rules.example.yaml"
    cfg = load_config(example, environ={})
    defaults = load_config(example.with_name("missing.yaml"), environ={})
    assert cfg.warnings == ()  # every key in it is a setting: no unknown-key warning
    for setting in SETTINGS:
        assert cfg.sources[setting.key] == "file" or cfg.sources[setting.key].startswith("default")
        assert cfg.values[setting.key] == defaults.values[setting.key], setting.key


# -- sign-in (record 0010) -------------------------------------------------------------------------

_OIDC = {
    "QBT_RULES_OIDC_ISSUER": "https://auth.test/application/o/qbt/",
    "QBT_RULES_OIDC_CLIENT_ID": "qbt",
    "QBT_RULES_OIDC_GROUP_ROLES": "qbtr-viewer=viewer, qbtr-admin=ADMIN",
}


def test_sign_in_defaults(config_path: Path) -> None:
    cfg = load_config(config_path, environ={})
    assert (cfg.key_login, cfg.api_key_role, cfg.session_hours) == (True, "admin", 12)
    assert (cfg.oidc_scopes, cfg.oidc_group_claim) == ("openid profile email groups", "groups")
    assert not cfg.oidc_enabled
    assert cfg.oidc_problems == ()


def test_oidc_settings(config_path: Path) -> None:
    cfg = load_config(config_path, environ=_OIDC)
    assert cfg.oidc_enabled
    assert cfg.oidc_group_roles == (("qbtr-viewer", "viewer"), ("qbtr-admin", "admin"))


def test_group_roles_in_the_file(write_config: Callable[..., Path]) -> None:
    path = write_config(
        "oidc:\n  issuer: https://auth.test/o/\n  client_id: qbt\n"
        "  group_roles:\n    - qbtr-editor=editor\n    - a=b=operator\n"
    )
    cfg = load_config(path, environ={})
    assert cfg.oidc_group_roles == (("qbtr-editor", "editor"), ("a=b", "operator"))
    assert cfg.oidc_enabled


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"QBT_RULES_OIDC_GROUP_ROLES": "qbtr-admin=root"}, "'qbtr-admin=root' is not group=role"),
        ({"QBT_RULES_OIDC_GROUP_ROLES": "qbtr-admin"}, "is not group=role"),
        ({"QBT_RULES_OIDC_GROUP_ROLES": ""}, "oidc.group_roles is empty"),
        ({"QBT_RULES_OIDC_ISSUER": "http://auth.test/"}, "must be an https:// URL"),
        ({"QBT_RULES_OIDC_CLIENT_ID": ""}, "oidc.client_id is not"),
    ],
)
def test_a_bad_oidc_setting_turns_oidc_off_but_still_loads(
    config_path: Path, changes: dict[str, str], problem: str
) -> None:
    cfg = load_config(config_path, environ={**_OIDC, **changes})
    assert not cfg.oidc_enabled
    assert any(problem in p for p in cfg.problems), cfg.problems


@pytest.mark.parametrize("issuer", ["http://localhost:9000/realms/dev", "http://127.0.0.1/x"])
def test_a_local_http_issuer_is_allowed(config_path: Path, issuer: str) -> None:
    cfg = load_config(config_path, environ={**_OIDC, "QBT_RULES_OIDC_ISSUER": issuer})
    assert cfg.oidc_enabled


def test_no_sign_in_method_left_is_a_problem(config_path: Path) -> None:
    cfg = load_config(config_path, environ={"QBT_RULES_AUTH_KEY_LOGIN": "false"})
    assert any("nobody can sign in" in p for p in cfg.problems)
    on = load_config(config_path, environ={**_OIDC, "QBT_RULES_AUTH_KEY_LOGIN": "false"})
    assert not any("nobody can sign in" in p for p in on.problems)


def test_a_bad_api_key_role_is_refused(config_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"auth\.api_key_role"):
        load_config(config_path, environ={"QBT_RULES_AUTH_API_KEY_ROLE": "root"})


def test_the_oidc_secrets_are_secrets(config_path: Path) -> None:
    cfg = load_config(
        config_path,
        environ={
            "QBT_RULES_OIDC_CLIENT_SECRET": "cs-fixture",
            "QBT_RULES_AUTH_SESSION_SECRET": "ss",
        },
    )
    assert str(cfg.oidc_client_secret) == "********"
    assert cfg.oidc_client_secret.reveal() == "cs-fixture"
    assert cfg.session_secret.reveal() == "ss"


# -- record 0015: the lookup order on the settings library, end to end --------------------------


@pytest.mark.parametrize(
    ("layers", "host", "source"),
    [
        ((), "http://localhost:8080", "default"),
        (("file",), "http://from-file:1", "file"),
        (("file", "env"), "http://from-env:2", "QBT_RULES_QBITTORRENT_HOST"),
        (("file", "env", "_FILE"), "http://from-file-var:3", "QBT_RULES_QBITTORRENT_HOST_FILE"),
        (("env", "_FILE"), "http://from-file-var:3", "QBT_RULES_QBITTORRENT_HOST_FILE"),
    ],
)
def test_file_variable_beats_variable_beats_file_beats_default(
    config_path: Path, tmp_path: Path, layers: tuple[str, ...], host: str, source: str
) -> None:
    """QBT_RULES_<KEY>_FILE > QBT_RULES_<KEY> > config.yaml > default (.agents/stack.md)."""
    env: dict[str, str] = {}
    if "file" in layers:
        config_path.write_text("qbittorrent:\n  host: http://from-file:1\n", encoding="utf-8")
    if "env" in layers:
        env["QBT_RULES_QBITTORRENT_HOST"] = "http://from-env:2"
    if "_FILE" in layers:
        held = tmp_path / "host.txt"
        held.write_text("http://from-file-var:3\n", encoding="utf-8")
        env["QBT_RULES_QBITTORRENT_HOST_FILE"] = str(held)
    cfg = load_config(config_path, env)
    assert cfg.qbt_host == host
    assert cfg.sources["qbittorrent.host"] == source


def test_a_secret_from_its_file_variable_is_a_secret(config_path: Path, tmp_path: Path) -> None:
    """The secret library's Secret: masked by str(), revealed on request, one newline dropped."""
    held = tmp_path / "pw"
    held.write_text("s3cret\n", encoding="utf-8")
    cfg = load_config(config_path, {"QBT_RULES_QBITTORRENT_PASSWORD_FILE": str(held)})
    assert isinstance(cfg.qbt_password, Secret)
    assert str(cfg.qbt_password) == "********"
    assert cfg.qbt_password.reveal() == "s3cret"


# -- review of record 0015's swap: nothing PyYAML or the OS says may carry a value -------------


@pytest.mark.parametrize(
    "text",
    [
        "qbittorrent:\n  password: !!int s3cretpw\n",
        "qbittorrent:\n  password: !!timestamp s3cretpw\n",
        "x: " + "[" * 5000 + "]" * 5000 + "\n",
    ],
)
def test_a_value_yaml_cannot_build_is_a_config_error_without_it(
    config_path: Path, text: str
) -> None:
    """PyYAML raises ValueError (with the value) or RecursionError, not a YAMLError: the
    library reports the file instead, by position, never the value."""
    config_path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot parse") as e:
        load_config(config_path, {})
    assert "s3cretpw" not in str(e.value)


def test_a_path_settings_file_variable_with_a_nul_is_a_config_error(config_path: Path) -> None:
    with pytest.raises(ConfigError, match="QBT_RULES_STATE_DIR_FILE: not a usable path"):
        load_config(config_path, {"QBT_RULES_STATE_DIR_FILE": "a\x00b"})
