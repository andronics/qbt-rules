"""The settings routes (records 0009 point 5, 0011): admin only.

``GET /api/settings`` lists every setting with where its value comes from; ``PUT`` stores one
in the state database's settings table and ``DELETE`` removes it (back to the config file or
the default). Precedence is ``_FILE`` > env > stored > config.yaml > default, so a setting a
variable sets is locked: a stored value would never be used, and a PUT says which variable to
unset (409). Only config.STORABLE may be stored: never a secret, a bootstrap or a sign-in
setting (409).

A save is checked as the server would load it (the setting's check=, then the whole
configuration) before it is written, and written with its audit entry (key, old, new, actor;
there is never a secret to leave out, since none is storable) in one transaction. A live
setting (config.LIVE_FIELDS) is applied to the running server at once (apply_live); any other is
used from the next start, and the server never restarts itself.

Values are never logged, only keys; a secret's value never leaves the server: `set` says
whether it has one.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import threading
from collections.abc import Collection, Mapping
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from secret import Secret
from settings import ConfigError, Layer, Setting

from qbt_rules import api_models as m
from qbt_rules import auth
from qbt_rules.api import (
    AUTH_ERRORS,
    Admin,
    ApiError,
    CompatJSONResponse,
    audit_tasks,
    backup_tasks,
    error_responses,
    notifications,
    services,
)
from qbt_rules.config import (
    LIVE_FIELDS,
    PLACEHOLDER_SOURCE,
    SETTINGS,
    STORABLE,
    STORED_SOURCE,
    Config,
    check_info,
    load_config,
    load_with_stored,
    source_kind,
    source_variable,
)
from qbt_rules.state import StateDB

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"], dependencies=Admin)

# One save at a time: each reads the table, checks the whole configuration with its change and
# writes, so two saves can't each check against a table the other is changing
_write_lock = threading.Lock()
_BY_KEY = {s.key: s for s in SETTINGS if not s.is_section}


class SettingValue(BaseModel):
    """The value to store: of the setting's type (a bool, an int, or text; a number for a
    decimal setting such as integrations.trackie.timeout is stored as its text)"""

    value: StrictBool | StrictInt | StrictFloat | StrictStr = Field(examples=["DEBUG"])


# -- reading ------------------------------------------------------------------------------------


def _state(request: Request) -> StateDB:
    rules = services(request).rules
    if rules is None or rules.state is None:
        raise ApiError(503, "Stored settings are in the state database, which this server has no")
    return rules.state


def _environ(app: FastAPI) -> Mapping[str, str]:
    env: Mapping[str, str] | None = app.state.environ
    return os.environ if env is None else env


def _resolved(app: FastAPI, stored: Mapping[str, object]) -> tuple[Config, dict[str, object]]:
    """The configuration with these stored rows, as the next start would load it"""
    try:
        return load_with_stored(app.state.config.config_file, _environ(app), stored)
    except ConfigError as e:
        # The config file or a variable changed since the start, and no longer loads
        raise ApiError(500, f"The configuration does not load: {e}") from None


def _stored_warnings(cfg: Config) -> list[str]:
    """What load_with_stored left out of the table (a value that fails its check, a key that is
    never stored), for the Settings screen: DELETE removes such a row"""
    return [w for w in cfg.warnings if "stored value of" in w or "the state database holds" in w]


def _jsonable(value: object) -> object:
    if isinstance(value, Secret):  # pragma: no cover - a secret is never shown; defensive
        raise TypeError("a secret is never serialised")
    if isinstance(value, tuple):
        return list(value)
    return value


def _kind(setting: Setting) -> str:
    if setting.is_list:
        return "list"
    if isinstance(setting.default, bool):
        return "bool"
    if isinstance(setting.default, int):
        return "int"
    return "str"


def view(setting: Setting, cfg: Config) -> dict[str, Any]:
    """One setting for the Settings screen; a secret's value and default are never in it"""
    source = cfg.sources[setting.key]
    kind = source_kind(source)
    storable = setting.key in STORABLE
    variable = source_variable(source)
    if setting.secret:
        given = cfg.values.get(setting.key)
        is_set = bool(given) and kind != "default" and PLACEHOLDER_SOURCE not in source
        value, default = None, None
    else:
        is_set = kind != "default"
        value, default = _jsonable(cfg.values.get(setting.key)), _jsonable(setting.default)
    return {
        "key": setting.key,
        "type": _kind(setting),
        "secret": setting.secret,
        "default": default,
        "value": value,
        "set": is_set,
        "source": kind,
        "locked": variable is not None or not storable,
        "locked_by": variable,
        "storable": storable,
        "restart": not STORABLE.get(setting.key, False),
        "description": setting.help,
        "check": check_info(setting),
    }


def _setting(key: str) -> Setting:
    setting = _BY_KEY.get(key)
    if setting is None:
        raise ApiError(404, f"No setting {key}")
    if key not in STORABLE:
        raise ApiError(
            409,
            f"{key} is read from the environment and the config file only, never stored: set "
            "it there and restart",
        )
    return setting


def _refuse_locked(key: str, cfg: Config) -> None:
    variable = source_variable(cfg.sources[key])
    if variable is not None:
        raise ApiError(
            409,
            f"{key} is set by {variable}, which wins over a stored value: unset {variable} and "
            "restart to change it here",
        )


def _canonical(key: str, value: object) -> object:
    """The value as the setting reads it (typed, checked, in its declared spelling: ``debug``
    is ``DEBUG``), or 422 with the check's reason"""
    *parents, leaf = key.split(".")
    data: dict[str, Any] = {leaf: value}
    for part in reversed(parents):
        data = {part: data}
    try:
        resolved = SETTINGS.resolve(
            environ={}, layers=[Layer(data=data, source=STORED_SOURCE, where="the request")]
        )
    except ConfigError as e:
        raise ApiError(422, str(e)) from None
    return _jsonable(resolved.values[key])


# -- applying -----------------------------------------------------------------------------------


def apply_live(app: FastAPI, cfg: Config, keys: Collection[str]) -> None:
    """Give the running server the live settings of ``cfg`` (config.LIVE_FIELDS): the API's
    config, the rules config (dry_run), the worker's notify and integration defaults and its
    cleanup, the scheduler's tasks (the backup, the audit pruning), the log level. Everything
    else in the running config stays as it started: a restart setting, and sign-in, which a
    save must never change.

    Only ``keys`` (live keys) are applied: the saved one, or every live key after a restore
    that replaced the table. A live setting changed in config.yaml since the start is not picked
    up by someone else's save."""
    from qbt_rules.api import _integrations, prune_audit
    from qbt_rules.log_setup import set_level

    keys = [k for k in keys if k in LIVE_FIELDS]
    if not keys:
        return
    old: Config = app.state.config
    fields = {name: getattr(cfg, name) for k in keys for name in LIVE_FIELDS[k]}
    new = dataclasses.replace(
        old,
        **fields,
        sources={**old.sources, **{k: cfg.sources[k] for k in keys}},
        values={**old.values, **{k: cfg.values[k] for k in keys}},
    )
    app.state.config = new
    found = app.state.services
    if found is not None:
        if found.rules is not None:
            found.rules.settings = new
        worker = found.worker
        # The worker builds an engine per job from these (a stand-in worker may lack them)
        if hasattr(worker, "notifications_config"):
            worker.notifications_config = notifications(new)
        if hasattr(worker, "integrations_config"):
            worker.integrations_config = _integrations(new)
        if hasattr(worker, "cleanup_after"):
            worker.cleanup_after = new.cleanup_after
        state = found.rules.state if found.rules is not None else None
        set_tasks = getattr(found.scheduler, "set_tasks", None)
        if set_tasks is not None:
            set_tasks(backup_tasks(new, state) + audit_tasks(new, state))
        if "audit.cleanup_after" in keys and new.audit_cleanup_after and state is not None:
            # As at start: a shorter keep applies now, not at the next 03:30
            prune_audit(state, new.audit_cleanup_after)
    if new.log_level != old.log_level:
        set_level(new.log_level)


# -- the routes ---------------------------------------------------------------------------------


@router.get(
    "/api/settings",
    summary="Every setting: value, source, whether it is locked or needs a restart",
    response_model=m.SettingList,
    responses={**error_responses(500, 503), **AUTH_ERRORS},
)
def settings_list(request: Request) -> CompatJSONResponse:
    """`source` is where the value comes from: `_FILE`, `env`, `stored`, `file` or
    `default`, in that order of precedence. A secret is never shown: `set` only. The schedule
    is not here (the rules' own routes edit it)."""
    cfg, _ = _resolved(request.app, _state(request).stored_settings())
    return CompatJSONResponse(
        {
            "settings": [view(setting, cfg) for setting in _BY_KEY.values()],
            "warnings": _stored_warnings(cfg),
        },
        headers={"Cache-Control": "no-store"},
    )


def _change(
    request: Request, key: str, value: object | None, *, remove: bool
) -> CompatJSONResponse:
    setting = _setting(key)
    db = _state(request)
    who = auth.current(request)
    assert who is not None  # noqa: S101  require_role set it
    canonical = None if remove else _canonical(key, value)
    with _write_lock:
        rows = db.stored_settings()
        current, kept = _resolved(request.app, rows)
        if not remove:
            # Removing a row never fights the variable: a stale one may always go
            _refuse_locked(key, current)
        candidate = {k: v for k, v in kept.items() if k != key}
        if not remove:
            candidate[key] = canonical
        try:
            # The whole configuration, as the next start loads it: what one value's check can't
            # see (a path under the old /config volume) is refused here, before any write
            new = load_config(
                request.app.state.config.config_file, _environ(request.app), stored=candidate
            )
        except ConfigError as e:
            raise ApiError(422, str(e)) from None
        old_value = _jsonable(current.values[key])
        new_value = _jsonable(new.values[key])
        # From the table's rows, not what was used: a row left out for failing its check can
        # still be removed
        if remove and key not in rows:
            changed = False
        else:
            changed = True
            db.write_setting(
                key,
                canonical,
                actor=who.actor,
                action="settings.reset" if remove else "settings.set",
                detail={
                    "old": old_value,
                    "new": new_value,
                    "old_source": source_kind(current.sources[key]),
                    "role": who.role,
                },
                remove=remove,
            )
        live = STORABLE[key]
        if changed and live:
            apply_live(request.app, new, [key])
    if changed:
        logger.info(
            f"Setting {key} {'reset' if remove else 'stored'} by {who.actor}: "
            f"{'applied now' if live else 'applies at the next start'}"
        )
    return CompatJSONResponse(
        {"setting": view(setting, new), "applied": "now" if live else "restart"},
        headers={"Cache-Control": "no-store"},
    )


@router.put(
    "/api/settings/{key}",
    summary="Store a setting's value in the state database",
    response_model=m.SettingChange,
    responses={**error_responses(404, 409, 422, 500, 503), **AUTH_ERRORS},
)
def settings_put(request: Request, key: str, body: SettingValue) -> CompatJSONResponse:
    """Checked by the setting's check, then as the whole configuration, before it is written;
    audited with the old and new value. 409 for a setting a variable sets (`locked_by`) or one
    that is never stored (a secret, a bootstrap or sign-in setting). `applied` says whether the
    running server uses it now or from the next start."""
    return _change(request, key, body.value, remove=False)


@router.delete(
    "/api/settings/{key}",
    summary="Remove a stored setting: back to the config file or the default",
    response_model=m.SettingChange,
    responses={**error_responses(404, 409, 422, 500, 503), **AUTH_ERRORS},
)
def settings_delete(request: Request, key: str) -> CompatJSONResponse:
    """Audited when a stored value was removed; a key with none stored is answered as it
    stands, and nothing is written. Allowed while a variable sets it (a stale row may go)."""
    return _change(request, key, None, remove=True)


def reapply_stored(app: FastAPI) -> None:
    """After a restore that replaced the settings table: the restored live settings applied to
    the running server, as a save applies one (the restart ones wait for the next start). A
    configuration that no longer loads is logged; the restore stands."""
    rules = app.state.services.rules if app.state.services is not None else None
    if rules is None or rules.state is None:
        return
    with _write_lock:
        try:
            cfg, _ = _resolved(app, rules.state.stored_settings())
        except ApiError as e:
            logger.error(f"Restored settings not applied until the next start: {e.message}")
            return
        apply_live(app, cfg, list(LIVE_FIELDS))
    logger.info("Restored settings: the live ones applied now, the others at the next start")
