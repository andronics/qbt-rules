"""Configuration.

Every setting can come from five places, and the first one that has it wins:

1. ``QBT_RULES_<NAME>_FILE``: a file that holds the value (Docker / Kubernetes secrets)
2. ``QBT_RULES_<NAME>``: an environment variable
3. the state database's settings table, for the keys in STORABLE only (records 0009 point 5,
   0015 point 3: a ``settings.Layer``, read by load_effective; written by the admin routes)
4. the YAML config file (``QBT_RULES_CONFIG``, default ``/etc/qbt-rules/config.yaml``)
5. the default in SETTINGS

``<NAME>`` is the dotted key in upper case, with the dots as underscores:
``qbittorrent.host`` is ``QBT_RULES_QBITTORRENT_HOST``.

The engine (lookup order, strict coercion, ``check=``) is the ``settings`` library's, and
``Secret`` the ``secret`` library's (record 0015); this module holds the project's settings and
its own rules. Its contract with the template-owned files (``cli.py``,
``scripts/gen-wiki.py``): it exports SETTINGS (each item has key, env, default, help, secret,
is_list), CONFIG_ENV, Config (with ``sources``), ConfigError and
``load_config(path=None, environ=None)``.

The keys are chosen so that every variable keeps the name it had in 0.10.x
(``QBT_RULES_<SECTION>_<FIELD>``, ``QBT_RULES_DRY_RUN``, ``QBT_RULES_RULES_FILE``): Unraid
templates and other deployments set those.

``schedule`` is a typed list section (``Setting(..., is_list=True, fields=...)``): a list of
``{cron, context}`` from the file, from a YAML file named by ``QBT_RULES_SCHEDULE_FILE``, or
from the indexed ``QBT_RULES_SCHEDULE_<N>_CRON`` / ``_CONTEXT`` variables (and their ``_FILE``
forms), numbered from 0, which replace the file's list whole. The library's warnings (an unknown
key or variable, a schedule variable past the end of the list) join ``Config.warnings``.

What the library doesn't do, load_config adds:

- ``${VAR}`` and ``${VAR:-default}`` in the YAML file are expanded from the environment, before
  the library reads the file (as a Layer, so values keep their "file" source). This is qbt-rules'
  own expansion, not the library's (``expand=True``): that one gives a variable set to "" the
  ``:-`` default and reads ``$${`` as an escape, either of which would silently change a
  working config (issue 61).
- ``server.host`` and ``server.port`` (key and variable) are deprecated aliases of
  ``listen.host`` and ``listen.port``, the names to use. Using one adds
  a warning to ``Config.warnings``, which the server logs at startup.
- What was removed or renamed is refused with its replacement (REFUSED_VARIABLES,
  RENAMED_KEYS, REMOVED_KEYS), and so is a path under the old ``/config`` volume, and a
  rules.yml left beside config.yaml (its 0.11 development location) when the configured one is
  missing. Every refusal is collected first and reported in one ConfigError, so one run lists
  everything to change.
- rules.yml lives in the state directory (``/var/lib/qbt-rules/rules.yml``), not beside the
  read-only config file: the dashboard's editor writes it.
- A missing setting the server can start without (the API key) is listed in
  ``Config.problems``, for ``/api/health`` and the startup log, rather than refused. The
  placeholder key the 0.10.x default config.yml shipped with counts as missing: it is public.

Values are never logged; only where each one came from is.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml
from croniter import croniter
from secret import Secret
from settings import (
    ConfigError,
    Layer,
    Resolved,
    Setting,
    Settings,
    Value,
    non_negative,
    one_of,
    port,
    positive,
)

__all__ = [
    "CONFIG_ENV",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_STATE_DIR",
    "ENV_PREFIX",
    "HISTORY_DIRNAME",
    "LIVE_FIELDS",
    "LOG_LEVELS",
    "PLACEHOLDER_API_KEY",
    "SETTINGS",
    "STORABLE",
    "STORED_SOURCE",
    "Config",
    "ConfigError",
    "ScheduleEntry",
    "check_info",
    "duration_seconds",
    "load_config",
    "load_effective",
    "load_with_stored",
    "source_kind",
    "source_variable",
]

ENV_PREFIX = "QBT_RULES_"
DEFAULT_CONFIG_PATH = Path("/etc/qbt-rules/config.yaml")
DEFAULT_STATE_DIR = Path("/var/lib/qbt-rules")
RULES_FILENAME = "rules.yml"
DB_FILENAME = "qbt-rules.db"
# The state database (record 0009): the ruleset and its revisions
STATE_DB_FILENAME = "state.db"
# Backup archives (record 0012), in the state directory unless backup.path says otherwise
BACKUP_DIRNAME = "backups"
# The rules editor's backups of rules.yml, in the state directory
HISTORY_DIRNAME = ".history"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
NOTIFY_SERVICES = ("generic", "discord", "slack", "ntfy")
# The api_key the 0.10.x default config.yml shipped with: public, so never a real key
PLACEHOLDER_API_KEY = "your-secure-api-key-here-generate-a-random-key"
PLACEHOLDER_SOURCE = "the 0.10.x placeholder, ignored"

# The 0.10.x volume. Nothing reads or writes it any more, and there is no fallback to it.
LEGACY_DIR = PurePosixPath("/config")

_MOVED = (
    "qbt-rules 0.11 reads config.yaml from /etc/qbt-rules and keeps rules.yml, the job database "
    "and the editor's history in /var/lib/qbt-rules (see the wiki's In-Depth-Configuration "
    "page, Migrating from 0.10.x)"
)
_NO_MULTIPROC = (
    "is no longer read: qbt-rules 0.11 is one process, and its metrics live in memory "
    "(not prometheus_client), so there is no multiprocess directory. Remove it; "
    "metrics.enabled (QBT_RULES_METRICS_ENABLED) alone turns /metrics on"
)
# Variables that no longer apply, and what to set instead. Each is refused at startup.
REFUSED_VARIABLES = {
    "CONFIG_DIR": (
        f"CONFIG_DIR is no longer read: {_MOVED}. Remove it; to use another config file, "
        "set QBT_RULES_CONFIG (the config file) and QBT_RULES_STATE_DIR (rules.yml and the "
        "database)"
    ),
    "QBT_RULES_CONFIG_DIR": (
        f"QBT_RULES_CONFIG_DIR is no longer read: {_MOVED}. Remove it; to use another config "
        "file, set QBT_RULES_CONFIG (the config file) and QBT_RULES_STATE_DIR (rules.yml and the "
        "database)"
    ),
    "QBT_RULES_LOG_LEVEL": (
        "QBT_RULES_LOG_LEVEL is not a qbt-rules setting: use QBT_RULES_LOGGING_LEVEL"
    ),
    "QBT_RULES_METRICS_MULTIPROC_DIR": f"QBT_RULES_METRICS_MULTIPROC_DIR {_NO_MULTIPROC}",
    "PROMETHEUS_MULTIPROC_DIR": f"PROMETHEUS_MULTIPROC_DIR {_NO_MULTIPROC}",
}
# Config-file keys that were renamed: old dotted key -> new one
RENAMED_KEYS = {"engine.dry_run": "dry_run"}
# Config-file keys that were removed, and why. Each is refused at startup.
REMOVED_KEYS = {"metrics.multiproc_dir": f"metrics.multiproc_dir {_NO_MULTIPROC}"}
# Old key -> the key it is a deprecated alias of, in the file and as a variable
ALIASES = {"server.host": "listen.host", "server.port": "listen.port"}

_ENV_REF = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# What each check accepts, for GET /api/settings (record 0011): the check function -> its
# description. The library's checks are plain functions, so their limits are written here.
CHECK_INFO: dict[object, dict[str, object]] = {
    port: {"name": "port", "min": 1, "max": 65535},
    positive: {"name": "positive", "min": 1},
    non_negative: {"name": "non_negative", "min": 0},
}


def _one_of(*choices: str) -> Callable[[Value], str | None]:
    """The library's one_of, with its choices recorded in CHECK_INFO"""
    check = one_of(*choices)
    CHECK_INFO[check] = {"name": "one_of", "choices": list(choices)}
    return check


def one_process(value: Value) -> None:
    """server.workers: only 1. Gunicorn's worker processes are gone (template-python 0008)."""
    positive(value)
    if value != 1:
        raise ValueError(
            f"must be 1, got {value}: qbt-rules runs one process now (uvicorn, no Gunicorn), "
            "so its worker and scheduler run exactly once. Remove server.workers (or "
            "QBT_RULES_SERVER_WORKERS); jobs run one at a time either way"
        )


def duration_seconds(value: str) -> int | None:
    """Seconds in a duration: ``604800``, ``7d`` (s, m, h, d, w) or ``30 days``. None: invalid."""
    text = value.strip().lower()
    if text.isdigit():
        return int(text)
    match = re.fullmatch(r"(\d+)\s*([smhdw])", text)
    if match:
        return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    match = re.fullmatch(r"(\d+)\s*(second|minute|hour|day|week)s?", text)
    if match:
        return int(match.group(1)) * _UNIT_SECONDS[match.group(2)[0]]
    return None


def _duration(value: Value) -> None:
    if duration_seconds(str(value)) is None:
        raise ValueError(f"expected seconds or a duration such as 7d or 3 hours, got {value!r}")


def _cron(value: Value) -> None:
    """A schedule item's cron: what croniter, which runs it, accepts."""
    if not croniter.is_valid(str(value)):
        raise ValueError(f"expected a cron expression such as '*/30 * * * *', got {value!r}")


def _decimal(value: Value) -> None:
    """A positive number written as text (the settings library has no float settings)."""
    try:
        number = float(str(value))
    except ValueError:
        raise ValueError(f"expected a number, got {value!r}") from None
    if not number > 0:  # also rejects nan
        raise ValueError(f"must be greater than 0, got {value!r}")


CHECK_INFO.update(
    {
        one_process: {"name": "one_process", "min": 1, "max": 1},
        _duration: {"name": "duration"},
        _cron: {"name": "cron"},
        _decimal: {"name": "decimal", "min_exclusive": 0},
    }
)


SETTINGS = Settings(
    ENV_PREFIX,
    (
        Setting(
            "listen.host",
            "0.0.0.0",  # noqa: S104  container default; the image sets it too
            "Address the HTTP server binds to. `server.host` (`QBT_RULES_SERVER_HOST`) is a "
            "deprecated alias.",
        ),
        Setting(
            "listen.port",
            5000,
            "Port the HTTP server listens on, and the one the image's healthcheck polls. "
            "`server.port` (`QBT_RULES_SERVER_PORT`) is a deprecated alias.",
            check=port,
        ),
        Setting(
            "state_dir",
            str(DEFAULT_STATE_DIR),
            "Directory for state: the state database (the rules), the SQLite job database, and a "
            "`rules.yml` to import on the first start. Must be writable.",
        ),
        Setting(
            "dry_run",
            False,
            "Log what rules would do without doing it. Replaces 0.10.x's `engine.dry_run`.",
        ),
        Setting(
            "rules.file",
            "",
            "The rules file imported into the state database on the first start (then never read "
            "again). Empty: `rules.yml` in `state_dir` (`/var/lib/qbt-rules/rules.yml`). A "
            "relative path is relative to `state_dir`.",
        ),
        Setting(
            "state.path",
            "",
            "The state database (SQLite): the rules and their revisions. Empty: `state.db` in "
            "`state_dir`. A relative path is relative to `state_dir`. Read at start only.",
        ),
        Setting(
            "backup.enabled",
            False,
            "Write a backup archive of the state database on `backup.schedule`, keeping the "
            "newest `backup.keep`.",
        ),
        Setting(
            "backup.path",
            "",
            "Directory for backup archives, scheduled and `qbt-rules backup create`'s, and the "
            "automatic pre-restore archive. Empty: `backups` in `state_dir` "
            "(`/var/lib/qbt-rules/backups`). A relative path is relative to `state_dir`. The "
            "archives hold the rules and the audit log: keep the directory private.",
        ),
        Setting(
            "backup.keep",
            7,
            "Scheduled-style archives (`qbt-rules-backup-*.tar.gz`) kept in `backup.path`; older "
            "ones are deleted. Pre-restore archives and other files are never deleted.",
            check=positive,
        ),
        Setting(
            "backup.schedule",
            "0 3 * * *",
            "When the scheduler writes a backup, as a cron expression (with `backup.enabled`).",
            check=_cron,
        ),
        Setting(
            "backup.max_upload_mb",
            64,
            "The largest backup archive a restore accepts, in MB.",
            check=positive,
        ),
        Setting(
            "audit.cleanup_after",
            "365d",
            "Delete audit-log entries older than this, daily and at start: seconds or a duration "
            "(`365d`, `52w`). `0` keeps them all. The entry that marks config.yaml's schedule "
            "as imported is never deleted.",
            check=_duration,
        ),
        Setting(
            "server.api_key",
            "",
            "Key for the HTTP API and the dashboard login (`openssl rand -hex 32`). Unset, the "
            "server starts but refuses every authenticated request, and `/api/health` says so.",
            secret=True,
        ),
        Setting(
            "server.workers",
            1,
            "Must be 1: the server is one process, so its worker and scheduler run once. "
            "Kept so a 0.10.x config that sets it to 1 still loads.",
            check=one_process,
        ),
        Setting(
            "server.editor_enabled",
            True,
            "Allow saving `rules.yml` from the dashboard's rules editor. `false` keeps it "
            "read-only.",
        ),
        # Sign-in (records 0010, 0013). Read from the environment and the file only, never a
        # database, so a bad value can't lock everyone out: fix the env or file and restart.
        # The oidc.* values are checked by load_config, not with check=: a bad one turns OIDC
        # off with a problem in /api/health, and the server still starts for the key form.
        Setting(
            "oidc.issuer",
            "",
            "The OIDC issuer URL (authentik: `https://<host>/application/o/<slug>/`). Empty: no "
            "OIDC sign-in. Discovery reads `<issuer>/.well-known/openid-configuration` at the "
            "first sign-in, never at start.",
        ),
        Setting("oidc.client_id", "", "The OIDC client ID qbt-rules signs in as."),
        Setting(
            "oidc.client_secret",
            "",
            "The OIDC client secret (a confidential client). Empty: a public client, PKCE only.",
            secret=True,
        ),
        Setting(
            "oidc.scopes",
            "openid profile email groups",
            "The scopes asked for, space-separated; `openid` is always sent.",
        ),
        Setting(
            "oidc.group_claim",
            "groups",
            "The ID-token (or userinfo) claim holding the user's groups.",
        ),
        Setting(
            "oidc.group_roles",
            "",
            "Which group gives which role: `group=role` items (roles `viewer`, `operator`, "
            "`editor`, `admin`). The highest match wins; a user in no listed group is refused.",
            is_list=True,
        ),
        Setting(
            "oidc.redirect_url",
            "",
            "The callback URL registered with the provider, when the server can't work it out "
            "behind a proxy (`https://<host>/<prefix>/auth/callback`). Empty: from the request.",
        ),
        Setting(
            "auth.key_login",
            True,
            "Offer the API-key form on the sign-in page. Keep it on until OIDC sign-in is proven: "
            "it is the way back in when the OIDC settings are wrong.",
        ),
        Setting(
            "auth.api_key_role",
            "admin",
            "The role of the API key (the CLI, scripts, webhooks) and of a key-form sign-in.",
            check=_one_of("viewer", "operator", "editor", "admin"),
        ),
        Setting(
            "auth.session_hours",
            12,
            "How long an OIDC sign-in lasts, in hours. A key-form sign-in lasts 31 days.",
            check=positive,
        ),
        Setting(
            "auth.session_secret",
            "",
            "The key that signs the session cookie. Empty: generated once into `session.key` in "
            "`state_dir` (mode 0600), outside the state database and its backups.",
            secret=True,
        ),
        Setting(
            "auth.secure_cookie",
            True,
            "Send the session cookie only over https (its `Secure` flag). Set `false` only to "
            "sign in over plain http from another machine (a test setup): browsers treat "
            "`http://localhost` as secure, so local use needs no change.",
        ),
        Setting(
            "client.server_url",
            "http://localhost:5000",
            "Server the CLI client submits jobs to.",
        ),
        Setting(
            "client.api_key",
            "",
            "API key the CLI client sends. Empty: `server.api_key`, right for `docker exec` into "
            "the server's own container.",
            secret=True,
        ),
        Setting(
            "queue.backend",
            "sqlite",
            "Job queue: `sqlite` or `redis`.",
            check=_one_of("sqlite", "redis"),
        ),
        Setting(
            "queue.sqlite_path",
            "",
            "SQLite job database. Empty: `qbt-rules.db` in `state_dir`. A relative path is "
            "relative to `state_dir`.",
        ),
        Setting(
            "queue.redis_url",
            "redis://localhost:6379/0",
            "Redis URL, for `queue.backend: redis`: `redis://[:password@]host[:port][/db]`.",
            secret=True,
        ),
        Setting(
            "queue.cleanup_after",
            "7d",
            "Delete finished jobs older than this: seconds or a duration (`7d`, `2w`, "
            "`30 days`). `0` keeps them.",
            check=_duration,
        ),
        Setting("qbittorrent.host", "http://localhost:8080", "qBittorrent's Web UI address."),
        Setting("qbittorrent.username", "admin", "qBittorrent Web UI user."),
        Setting("qbittorrent.password", "", "qBittorrent Web UI password.", secret=True),
        Setting(
            "notifications.webhook_url",
            "",
            "Default webhook for the `notify` action when a rule gives no `url`.",
            secret=True,
        ),
        Setting(
            "notifications.service",
            "generic",
            "Default `notify` service: `generic`, `discord`, `slack` or `ntfy`.",
            check=_one_of(*NOTIFY_SERVICES),
        ),
        Setting(
            "integrations.sonarr.url",
            "",
            "Sonarr's address, for the `arr_blocklist` action.",
        ),
        Setting("integrations.sonarr.api_key", "", "Sonarr's API key.", secret=True),
        Setting(
            "integrations.radarr.url",
            "",
            "Radarr's address, for the `arr_blocklist` action.",
        ),
        Setting("integrations.radarr.api_key", "", "Radarr's API key.", secret=True),
        Setting(
            "integrations.trackie.url",
            "",
            "trackie's address, for the `tracker.*` fields. Empty: not used.",
        ),
        Setting(
            "integrations.trackie.max_age",
            "3 hours",
            "Older tracker data counts as no data: seconds or a duration.",
            check=_duration,
        ),
        Setting(
            "integrations.trackie.timeout",
            "10",
            "Seconds for trackie's `/snapshot` request.",
            check=_decimal,
        ),
        Setting(
            "metrics.enabled",
            False,
            "Serve Prometheus metrics on `/metrics` (needs the API key).",
        ),
        Setting(
            "logging.level",
            "INFO",
            "Log level: `DEBUG`, `INFO`, `WARNING` or `ERROR`. DEBUG logs every rule evaluation.",
            check=_one_of(*LOG_LEVELS),
        ),
        Setting(
            "logging.file",
            "",
            "Also log to this file, rotated by size. Empty: the console only (`docker logs`). A "
            "relative path is relative to `state_dir`.",
        ),
        Setting(
            "logging.max_bytes",
            10 * 1024 * 1024,
            "Rotate the log file at this size; `0` never rotates.",
            check=non_negative,
        ),
        Setting(
            "logging.backup_count",
            5,
            "Rotated log files to keep.",
            check=non_negative,
        ),
        Setting(
            "logging.trace_mode",
            False,
            "Add module, function and line to each log line.",
        ),
        Setting(
            "logging.http_access",
            False,
            "Log every HTTP request (uvicorn's access log); off, none is logged.",
        ),
        Setting(
            "schedule",
            "",
            "Jobs the built-in scheduler queues: a list of `{cron, context}` entries, from the "
            "file or a YAML file named by `QBT_RULES_SCHEDULE_FILE` (`QBT_RULES_SCHEDULE` itself "
            "is refused), or from `QBT_RULES_SCHEDULE_<N>_CRON` and "
            "`QBT_RULES_SCHEDULE_<N>_CONTEXT` (N from 0, each with a `_FILE` form), which replace "
            "the file's list.",
            is_section=True,
            is_list=True,
            fields=(
                Setting(
                    "cron",
                    "",
                    "When to queue the job: a cron expression, such as `*/30 * * * *`.",
                    required=True,
                    check=_cron,
                ),
                Setting("context", "", "The context the job runs rules for.", required=True),
            ),
        ),
    ),
    default_path=DEFAULT_CONFIG_PATH,
    # The deprecated server.* aliases' variables, which load_config reads itself
    extra_env=tuple(
        f"{ENV_PREFIX}{old.upper().replace('.', '_')}{suffix}"
        for old in ("server.host", "server.port")
        for suffix in ("", "_FILE")
    ),
)
CONFIG_ENV = SETTINGS.config_env
_BY_KEY = {s.key: s for s in SETTINGS}

# -- the database settings layer (records 0009 point 5, 0015 point 3) ---------------------------

# What Config.sources says for a value from the state database's settings table
STORED_SOURCE = "stored"
# The settings a save applies to the running server at once, and the Config fields each one
# feeds (api_settings.apply_live). Each is read per job, per request or per scheduler tick.
LIVE_FIELDS: Mapping[str, tuple[str, ...]] = {
    "dry_run": ("dry_run",),
    "server.editor_enabled": ("editor_enabled",),
    "queue.cleanup_after": ("cleanup_after",),
    "notifications.service": ("notify_service",),
    "integrations.sonarr.url": ("sonarr_url",),
    "integrations.radarr.url": ("radarr_url",),
    "integrations.trackie.url": ("trackie_url",),
    "integrations.trackie.max_age": ("trackie_max_age",),
    "integrations.trackie.timeout": ("trackie_timeout",),
    "backup.enabled": ("backup_enabled",),
    "backup.schedule": ("backup_schedule",),
    "backup.keep": ("backup_keep",),
    "backup.path": ("backup_path",),
    "audit.cleanup_after": ("audit_cleanup_after",),
    "logging.level": ("log_level",),
}
# Storable, but read once at start (the queue, the qBittorrent client, the log handlers, the
# metrics middleware): a save takes effect at the next start, and the server never restarts
# itself.
_RESTART_STORABLE = (
    # The request-body limit middleware takes it when the app is built
    "backup.max_upload_mb",
    "queue.backend",
    "queue.sqlite_path",
    "qbittorrent.host",
    "qbittorrent.username",
    "metrics.enabled",
    "logging.file",
    "logging.max_bytes",
    "logging.backup_count",
    "logging.trace_mode",
    "logging.http_access",
)
# Key -> whether a save applies at once. Everything else is read from the environment and the
# config file only: what is needed before the state database opens (state_dir, state.path,
# rules.file, the listen address), sign-in (oidc.*, auth.*: a bad value must not lock everyone
# out), the CLI's client.*, the schedule (its own tables), and every secret, which is never
# stored (record 0009: it would need a key kept outside the database).
STORABLE: Mapping[str, bool] = {
    **{key: True for key in LIVE_FIELDS},
    **{key: False for key in _RESTART_STORABLE},
}
if any(_BY_KEY[key].secret or _BY_KEY[key].is_section for key in STORABLE):  # pragma: no cover
    raise RuntimeError("a secret or section setting is never storable")


def source_kind(source: str) -> str:
    """``default``, ``stored``, ``file``, ``env`` or ``_FILE``: what a Config.sources entry
    (``QBT_RULES_X_FILE``, ``QBT_RULES_SERVER_PORT (alias of ...)``, ``default: /path``) is"""
    head = re.split(r"[\s:]", source, maxsplit=1)[0]
    if head.startswith(ENV_PREFIX):
        return "_FILE" if head.endswith("_FILE") else "env"
    if head in ("file", STORED_SOURCE):
        return head
    return "default"


def source_variable(source: str) -> str | None:
    """The variable a value came from, or None when it came from no variable"""
    head = re.split(r"[\s:]", source, maxsplit=1)[0]
    return head if head.startswith(ENV_PREFIX) else None


def check_info(setting: Setting) -> dict[str, object] | None:
    """What a setting's check= accepts, for the Settings screen; None without one"""
    if setting.check is None:
        return None
    return dict(CHECK_INFO.get(setting.check, {"name": "custom"}))


def _stored_layer(stored: Mapping[str, object], warnings: list[str]) -> Layer:
    """The settings table's rows as a Layer. A row for a key that may not be stored (a secret,
    a bootstrap or sign-in setting, an unknown key: a hand-edited or foreign database) is
    ignored, with a warning that names the key and never its value."""
    data: dict[str, Any] = {}
    for key, value in stored.items():
        if key not in STORABLE:
            warnings.append(
                f"the state database holds a value for {key}, which is not read from there "
                "(only the environment and the config file set it): ignored"
            )
            continue
        node = data
        *parents, leaf = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return Layer(data=data, source=STORED_SOURCE, where="the state database")


@dataclass(frozen=True)
class ScheduleEntry:
    cron: str
    context: str


@dataclass(frozen=True)
class Config:
    config_file: Path
    rules_file: Path
    state_dir: Path
    history_dir: Path
    host: str
    port: int
    dry_run: bool
    api_key: Secret
    workers: int
    editor_enabled: bool
    client_server_url: str
    client_api_key: Secret
    queue_backend: str
    sqlite_path: Path
    redis_url: Secret
    cleanup_after: int | None  # seconds; None keeps finished jobs
    qbt_host: str
    qbt_username: str
    qbt_password: Secret
    webhook_url: Secret
    notify_service: str
    sonarr_url: str
    sonarr_api_key: Secret
    radarr_url: str
    radarr_api_key: Secret
    trackie_url: str
    trackie_max_age: int  # seconds
    trackie_timeout: float
    metrics_enabled: bool
    log_level: str
    log_file: Path | None  # None: the console only
    log_max_bytes: int
    log_backup_count: int
    trace_mode: bool
    http_access: bool
    schedule: tuple[ScheduleEntry, ...] = ()
    # The state database (record 0009); a default keeps Configs built by hand working
    state_path: Path = Path(DEFAULT_STATE_DIR / STATE_DB_FILENAME)
    # Backups (record 0012)
    backup_enabled: bool = False
    backup_path: Path = Path(DEFAULT_STATE_DIR / BACKUP_DIRNAME)
    backup_keep: int = 7
    backup_schedule: str = "0 3 * * *"
    backup_max_upload_mb: int = 64
    # Audit-log entries older than this many seconds are deleted; None keeps them all
    audit_cleanup_after: int | None = 365 * 86400
    # Sign-in (record 0010); defaults keep Configs built by hand working
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: Secret = field(default_factory=lambda: Secret(""))
    oidc_scopes: str = "openid profile email groups"
    oidc_group_claim: str = "groups"
    oidc_group_roles: tuple[tuple[str, str], ...] = ()
    oidc_redirect_url: str = ""
    key_login: bool = True
    api_key_role: str = "admin"
    session_hours: int = 12
    session_secret: Secret = field(default_factory=lambda: Secret(""))
    secure_cookie: bool = True
    # What is wrong with the oidc.* settings: any one turns OIDC sign-in off
    oidc_problems: tuple[str, ...] = ()
    # Deprecated spellings in use (the server.* aliases): the server logs each at startup.
    warnings: tuple[str, ...] = ()
    # Setting key -> where its value came from ("default", "file", an env var name).
    sources: Mapping[str, str] = field(default_factory=dict)
    # Setting key -> its value, for `qbt-rules config` (a secret stays a Secret).
    values: Mapping[str, object] = field(default_factory=dict)

    @property
    def oidc_enabled(self) -> bool:
        """OIDC sign-in is offered: an issuer and a client ID, and nothing wrong with oidc.*"""
        return bool(self.oidc_issuer and self.oidc_client_id and not self.oidc_problems)

    @property
    def problems(self) -> tuple[str, ...]:
        """What the server starts without but can't fully work without: /api/health lists them"""
        found = self.oidc_problems
        if not self.key_login and not self.oidc_enabled:
            found += (
                "auth.key_login is false and OIDC sign-in is off, so nobody can sign in to the "
                "dashboard: set the oidc.* settings or auth.key_login true, and restart",
            )
        return found + self._key_problems()

    def _key_problems(self) -> tuple[str, ...]:
        if self.api_key:
            return ()
        if PLACEHOLDER_SOURCE in self.sources.get("server.api_key", ""):
            return (
                "server.api_key is still the placeholder from the 0.10.x default config.yml, "
                "which is public, so it is ignored: set a real key "
                "(QBT_RULES_SERVER_API_KEY_FILE) and restart",
            )
        return (
            "server.api_key is not set, so the API and the dashboard refuse every request: set "
            "QBT_RULES_SERVER_API_KEY_FILE (or QBT_RULES_SERVER_API_KEY) and restart",
        )


def load_config(
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    stored: Mapping[str, object] | None = None,
) -> Config:
    """Load the configuration. A missing config file is not an error: defaults apply.

    ``stored`` is the state database's settings table (key -> value), the layer between the
    environment and the config file: ``_FILE`` > env > stored > file > default. Strict: a stored
    value that fails its check is a ConfigError, as a file's is (load_effective drops it
    instead, so a bad row never stops the server).
    """
    env = dict(os.environ if environ is None else environ)
    if path is None:
        path = Path(env.get(CONFIG_ENV, str(DEFAULT_CONFIG_PATH)))
    raw = _read_yaml(path)
    data = _expand(raw, env)
    warnings: list[str] = []
    stored_layer = _stored_layer(stored or {}, warnings)

    # Everything refused, collected so one run reports all of it
    refused = _refused_variables(env)
    refused += _refused_misnamed_file(path)
    refused += _refused_keys(raw, path)
    refused += _refused_legacy_paths(data, env, stored_layer.data)
    refused += _refused_old_rules_location(data, env, path)
    alias_sources = _apply_variable_aliases(env, refused, warnings)
    _apply_key_aliases(data, path, refused, warnings)
    if len(refused) == 1:
        raise ConfigError(refused[0])
    if refused:
        listed = "\n".join(f"  - {problem}" for problem in refused)
        raise ConfigError(
            f"the configuration has {len(refused)} problems to fix before qbt-rules starts:\n"
            f"{listed}"
        )

    # The library reads the file (its errors name the path), and resolves from this module's copy
    # of it: ${VAR} expanded and the aliased keys moved to their canonical names.
    file_layer = SETTINGS.read_file(path, env)
    r = SETTINGS.resolve(
        environ=env,
        layers=[stored_layer, replace(file_layer, data=_without_aliases(data))],
    )
    warnings += [str(warning) for warning in r.warnings]
    sources = dict(r.sources)
    sources.update(alias_sources)
    values: dict[str, object] = dict(r.values)

    state_dir = Path(r.str("state_dir"))

    def under(base: Path, key: str, default: str) -> Path:
        given = r.str(key)
        resolved = base / (given or default)
        if not given:
            sources[key] = f"default: {resolved}"
            values[key] = str(resolved)
        return resolved

    rules_file = under(state_dir, "rules.file", RULES_FILENAME)
    sqlite_path = under(state_dir, "queue.sqlite_path", DB_FILENAME)
    state_path = under(state_dir, "state.path", STATE_DB_FILENAME)
    backup_path = under(state_dir, "backup.path", BACKUP_DIRNAME)
    log_name = r.str("logging.file")
    log_file = state_dir / log_name if log_name else None

    def key(name: str) -> Secret:
        """A key setting; the public placeholder 0.10.x shipped counts as unset"""
        value = r.secret(name)
        if value.reveal() == PLACEHOLDER_API_KEY:
            sources[name] = f"{sources[name]}: {PLACEHOLDER_SOURCE}"
            return Secret("")
        return value

    group_roles, oidc_problems = _oidc_settings(r)

    retention = duration_seconds(r.str("queue.cleanup_after")) or None
    max_age = duration_seconds(r.str("integrations.trackie.max_age"))
    assert max_age is not None  # noqa: S101  its check= accepted it

    return Config(
        config_file=path,
        rules_file=rules_file,
        state_dir=state_dir,
        history_dir=state_dir / HISTORY_DIRNAME,
        host=r.str("listen.host"),
        port=r.int("listen.port"),
        dry_run=r.bool("dry_run"),
        api_key=key("server.api_key"),
        workers=r.int("server.workers"),
        editor_enabled=r.bool("server.editor_enabled"),
        client_server_url=r.str("client.server_url"),
        client_api_key=key("client.api_key"),
        queue_backend=r.str("queue.backend"),
        sqlite_path=sqlite_path,
        redis_url=r.secret("queue.redis_url"),
        cleanup_after=retention,
        qbt_host=r.str("qbittorrent.host"),
        qbt_username=r.str("qbittorrent.username"),
        qbt_password=r.secret("qbittorrent.password"),
        webhook_url=r.secret("notifications.webhook_url"),
        notify_service=r.str("notifications.service"),
        sonarr_url=r.str("integrations.sonarr.url"),
        sonarr_api_key=r.secret("integrations.sonarr.api_key"),
        radarr_url=r.str("integrations.radarr.url"),
        radarr_api_key=r.secret("integrations.radarr.api_key"),
        trackie_url=r.str("integrations.trackie.url"),
        trackie_max_age=max_age,
        trackie_timeout=float(r.str("integrations.trackie.timeout")),
        metrics_enabled=r.bool("metrics.enabled"),
        log_level=r.str("logging.level"),
        log_file=log_file,
        log_max_bytes=r.int("logging.max_bytes"),
        log_backup_count=r.int("logging.backup_count"),
        trace_mode=r.bool("logging.trace_mode"),
        http_access=r.bool("logging.http_access"),
        schedule=tuple(
            ScheduleEntry(cron=str(item["cron"]), context=str(item["context"]))
            for item in r.sections("schedule")
        ),
        state_path=state_path,
        backup_enabled=r.bool("backup.enabled"),
        backup_path=backup_path,
        backup_keep=r.int("backup.keep"),
        backup_schedule=r.str("backup.schedule"),
        backup_max_upload_mb=r.int("backup.max_upload_mb"),
        audit_cleanup_after=duration_seconds(r.str("audit.cleanup_after")) or None,
        oidc_issuer=r.str("oidc.issuer").strip(),
        oidc_client_id=r.str("oidc.client_id").strip(),
        oidc_client_secret=r.secret("oidc.client_secret"),
        oidc_scopes=r.str("oidc.scopes"),
        oidc_group_claim=r.str("oidc.group_claim").strip(),
        oidc_group_roles=group_roles,
        oidc_redirect_url=r.str("oidc.redirect_url").strip(),
        key_login=r.bool("auth.key_login"),
        api_key_role=r.str("auth.api_key_role"),
        session_hours=r.int("auth.session_hours"),
        session_secret=r.secret("auth.session_secret"),
        secure_cookie=r.bool("auth.secure_cookie"),
        oidc_problems=tuple(oidc_problems),
        warnings=tuple(warnings),
        sources=sources,
        values=values,
    )


def load_with_stored(
    path: Path | None, environ: Mapping[str, str] | None, stored: Mapping[str, object]
) -> tuple[Config, dict[str, object]]:
    """load_config with the stored rows, and the rows it used.

    A row that fails its check (an archive restored from another version, a hand edit) is
    left out with a warning naming the key, and the rest are used: a bad stored value must not
    stop the server, since the Settings screen is where it is fixed.
    """
    try:
        return load_config(path, environ, stored=stored), dict(stored)
    except ConfigError:
        pass
    kept: dict[str, object] = {}
    dropped: list[str] = []
    for key, value in stored.items():
        try:
            load_config(path, environ, stored={key: value})
        except ConfigError as e:
            dropped.append(f"the stored value of {key} is not used: {e}")
            continue
        kept[key] = value
    try:
        cfg = load_config(path, environ, stored=kept)
    except ConfigError as e:
        # Each row loads alone but not together: start without any, rather than not at all
        dropped.append(f"the stored values are not used together: {e}")
        cfg, kept = load_config(path, environ), {}
    return replace(cfg, warnings=cfg.warnings + tuple(dropped)), kept


def load_effective(path: Path | None = None, environ: Mapping[str, str] | None = None) -> Config:
    """The configuration the server runs: load_config, then again with the settings the state
    database holds (record 0009, point 5). The database is found from the first load
    (``state.path`` is never stored), read only, never created; without one, or without a
    settings table yet, this is load_config. A database that can't be read adds a warning."""
    from qbt_rules.state import StateError, read_stored_settings

    cfg = load_config(path, environ)
    try:
        stored = read_stored_settings(cfg.state_path)
    except StateError as e:
        return replace(cfg, warnings=(*cfg.warnings, f"stored settings not read: {e}"))
    if not stored:
        return cfg
    return load_with_stored(path, environ, stored)[0]


# -- sign-in ------------------------------------------------------------------------------------

ROLES = ("viewer", "operator", "editor", "admin")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _oidc_settings(r: Resolved) -> tuple[tuple[tuple[str, str], ...], list[str]]:
    """oidc.group_roles as (group, role) pairs, and what is wrong with the oidc.* settings.

    Never a ConfigError: a wrong OIDC value must not stop the server, or the key form with it
    (record 0010). Each problem turns OIDC sign-in off and is listed in /api/health.
    """
    problems: list[str] = []
    pairs: list[tuple[str, str]] = []
    for item in r.list("oidc.group_roles"):
        # The last "=": a role never holds one, a group name might
        group, sep, role = item.rpartition("=")
        group, role = group.strip(), role.strip().lower()
        if not sep or not group or role not in ROLES:
            problems.append(
                f"oidc.group_roles: {item!r} is not group=role with a role of "
                f"{', '.join(ROLES)}: OIDC sign-in is off until it is fixed"
            )
            continue
        pairs.append((group, role))
    issuer = r.str("oidc.issuer").strip()
    if issuer:
        url = urlsplit(issuer)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in LOCAL_HOSTS):
            problems.append(
                f"oidc.issuer must be an https:// URL, got {issuer!r}: OIDC sign-in is off"
            )
        if not r.str("oidc.client_id").strip():
            problems.append("oidc.issuer is set but oidc.client_id is not: OIDC sign-in is off")
        if not pairs and not problems:
            problems.append(
                "oidc.group_roles is empty, so every OIDC sign-in would be refused: OIDC sign-in "
                "is off until a group is given a role"
            )
    return tuple(pairs), problems


# -- what the settings library doesn't do -------------------------------------------------------


def _refused_variables(env: Mapping[str, str]) -> list[str]:
    refused = []
    for name, message in REFUSED_VARIABLES.items():
        forms = (name, f"{name}_FILE") if name.startswith(ENV_PREFIX) else (name,)
        if any(form in env for form in forms):
            refused.append(message)
    return refused


def _refused_misnamed_file(path: Path) -> list[str]:
    """A config.yml beside a missing config.yaml was meant to be read: say so, don't ignore it."""
    old = path.with_name("config.yml")
    if path.name == "config.yaml" and not path.exists() and old.is_file():
        return [
            f"{old} is not read: the config file is now {path}. Rename it (and check the wiki's "
            "In-Depth-Configuration page, Migrating from 0.10.x, for the keys that changed)"
        ]
    return []


def _refused_keys(data: Mapping[str, Any], path: Path) -> list[str]:
    refused = []
    for old, new in RENAMED_KEYS.items():
        if _lookup(data, old) is not None:
            refused.append(f"{path}: {old} is now {new}")
    for key, message in REMOVED_KEYS.items():
        if _lookup(data, key) is not None:
            refused.append(f"{path}: {message}")
    return refused


def _effective(
    key: str,
    data: Mapping[str, Any],
    env: Mapping[str, str],
    stored: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """(value, source) of a plain setting, in the library's order, before it checks it.

    A _FILE variable that can't be read counts as unset here: resolving reports it.
    """
    setting = _BY_KEY[key]
    file_var = f"{setting.env}_FILE"
    if file_var in env:
        try:
            return Path(env[file_var]).read_text(encoding="utf-8").rstrip(), file_var
        except (OSError, UnicodeDecodeError, ValueError):  # ValueError: a NUL in the path
            pass
    elif setting.env in env:
        return env[setting.env], setting.env
    value = _lookup(stored or {}, key)
    if value is not None:
        return _as_text(value), "stored in the state database"
    value = _lookup(data, key)
    if value is not None:
        return _as_text(value), "in the config file"
    return str(setting.default), "default"


def _is_legacy(value: str) -> bool:
    path = PurePosixPath(value)
    return path == LEGACY_DIR or LEGACY_DIR in path.parents


_PATH_SETTINGS = (
    "state_dir",
    "rules.file",
    "state.path",
    "backup.path",
    "queue.sqlite_path",
    "logging.file",
)


def _refused_legacy_paths(
    data: Mapping[str, Any], env: Mapping[str, str], stored: Mapping[str, Any] | None = None
) -> list[str]:
    """Every path setting under the 0.10.x /config volume: it would silently point at nothing.

    Checked here rather than with the library's check=, which stops at the first bad value.
    """
    refused = []
    for key in _PATH_SETTINGS:
        value, source = _effective(key, data, env, stored)
        if value and _is_legacy(value):
            refused.append(
                f"{key}: {value} is under /config, which is no longer used: {_MOVED}. Remove "
                f"the setting ({source}) to use its default"
            )
    return refused


def _refused_old_rules_location(
    data: Mapping[str, Any], env: Mapping[str, str], path: Path
) -> list[str]:
    """A rules.yml beside config.yaml while the configured one is missing: refused.

    Until 2026-11-03 the 0.11 development line read rules.yml beside config.yaml
    (/etc/qbt-rules/rules.yml), and early migration notes said to copy it there. It now lives
    in the state directory; ignoring the old copy would silently run with no rules, and the
    editor would then start an empty file in the new place.
    """
    state_dir, _ = _effective("state_dir", data, env)
    if _is_legacy(state_dir):
        state_dir = str(DEFAULT_STATE_DIR)
    given, _ = _effective("rules.file", data, env)
    target = Path(state_dir) / (given if given and not _is_legacy(given) else RULES_FILENAME)
    old = path.parent / RULES_FILENAME
    if target.exists() or not old.is_file() or old.resolve() == target.resolve():
        return []
    return [
        f"{old} is not read: rules.yml now lives in the state directory, so the rules file is "
        f"{target}. Move it there (writable by the server, for the rules editor), or point "
        "rules.file (QBT_RULES_RULES_FILE) at it"
    ]


def _read_yaml(path: Path) -> Mapping[str, Any]:
    """The file as parsed, for this module's own rules. The library reports anything wrong."""
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        # Not only YAMLError: PyYAML's constructors raise ValueError and others with the value in
        # the text (``!!int <secret>``), and deep nesting RecursionError. The library reads the
        # file next and reports it by position only.
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _expand(value: Any, env: Mapping[str, str]) -> Any:
    """``${VAR}`` and ``${VAR:-default}`` in every string, from the environment."""
    if isinstance(value, str):
        return _ENV_REF.sub(lambda m: env.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, env) for v in value]
    return value


_HEALTHCHECK_NOTE = {"listen.port": ", the variable the image's healthcheck polls"}


def _apply_variable_aliases(
    env: dict[str, str], refused: list[str], warnings: list[str]
) -> dict[str, str]:
    """QBT_RULES_SERVER_PORT feeds listen.port, unless QBT_RULES_LISTEN_PORT is set too."""
    sources: dict[str, str] = {}
    for old, new in ALIASES.items():
        old_env, new_env = _env_name(old), _BY_KEY[new].env
        for suffix in ("", "_FILE"):
            if f"{old_env}{suffix}" not in env:
                continue
            warnings.append(
                f"{old_env}{suffix} is deprecated: it is an alias of {new_env}{suffix}"
                f"{_HEALTHCHECK_NOTE.get(new, '')}: set {new_env}{suffix} instead"
            )
            value = env[f"{old_env}{suffix}"]
            others = {env[n] for n in (new_env, f"{new_env}_FILE") if n in env}
            if others and others != {value}:
                refused.append(
                    f"{old_env}{suffix} and {new_env} are both set, to different values: "
                    f"{old_env} is an alias of {new_env}, so set only {new_env}"
                )
                continue
            if not others:
                env[f"{new_env}{suffix}"] = value
                sources[new] = f"{old_env}{suffix} (alias of {new_env})"
    return sources


def _without_aliases(data: Mapping[str, Any]) -> dict[str, Any]:
    """The file's tree without the alias keys, which _apply_key_aliases has moved to their
    canonical keys and warned about: the library would warn about them again, as unknown."""
    out = dict(data)
    for old in ALIASES:
        section, name = old.split(".")
        if isinstance(out.get(section), dict) and name in out[section]:
            out[section] = {k: v for k, v in out[section].items() if k != name}
            if not out[section]:
                del out[section]
    return out


def _apply_key_aliases(
    data: dict[str, Any], path: Path, refused: list[str], warnings: list[str]
) -> None:
    """server.port in the file is listen.port, unless listen.port is there too."""
    for old, new in ALIASES.items():
        value = _lookup(data, old)
        if value is None:
            continue
        warnings.append(f"{path}: {old} is deprecated: it is an alias of {new}. Rename it to {new}")
        current = _lookup(data, new)
        if current is not None and current != value:
            refused.append(
                f"{path}: {old} and {new} are both set, to different values: {old} is an alias "
                f"of {new}, so set only {new}"
            )
            continue
        section, name = new.split(".")
        if isinstance(data.get(section), dict):
            data[section].setdefault(name, value)
        else:
            data[section] = {name: value}


def _env_name(key: str) -> str:
    return ENV_PREFIX + key.upper().replace(".", "_")


def _lookup(data: Mapping[str, Any], dotted: str) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(str(v) for v in value)
    return str(value)
