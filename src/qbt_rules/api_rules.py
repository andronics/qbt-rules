"""The rules editor's JSON API (the dashboard's /rules/edit page calls it; scripts can too).

On the state database (record 0009, point 4), which is how the server runs: the source is the
ruleset's YAML export and its ETag the revision number; a save replaces the whole ruleset from
the text as one new revision (validated first, refused with 412 if the revision moved, the
text kept with the revision); the history is the earlier revisions. The editor saves through
`POST /api/rules/import`, which replaced `PUT /api/rules/source` (record 0011: removed); a
text without a `schedule` key leaves the schedule as it is.

A Config built without a state database (an embedding caller) keeps the file editor below.
rules.yml is edited as text: the browser sends the whole file and the server writes exactly
those bytes, so comments, ordering and formatting all survive. Every write carries the ETag of
the version it was edited from (If-Match) and is refused with 412 if the file has changed
since; every write is validated first (rules_validation) and refused with 422 if anything
would fail or misfire; every write keeps a copy of what it replaced (config_store). The rules
engine hot-reloads rules.yml, so a save applies to the next job without a restart.

config.yaml is exposed read-only, with credentials masked: see
config_store.redacted_config_view() for why.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from qbt_rules import api_models as m
from qbt_rules import schema
from qbt_rules.api import (
    AUTH_ERRORS,
    MAX_REQUEST_BYTES,
    NO_CONFIG_MESSAGE,
    TOO_LARGE_MESSAGE,
    Admin,
    ApiError,
    CompatJSONResponse,
    EditorWrite,
    Viewer,
    ViewerPost,
    error_responses,
    services,
)
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.config_store import (
    EditableFile,
    FileConflictError,
    FileNotWritableError,
    redacted_config_view,
)
from qbt_rules.rules_validation import validate_rules_text
from qbt_rules.state import (
    RevisionConflictError,
    RulesImportError,
    StateDB,
    export_yaml,
    keep_schedule,
    normalise,
    parse_rules_text,
)

logger = logging.getLogger(__name__)

# Each route names its role (records 0010, 0011): reads and validate viewer, the save editor,
# the redacted config.yaml admin
router = APIRouter(tags=["rules"])

_CONTENT_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/json": {"schema": m.RulesContent.model_json_schema()}},
    }
}


class _TooLarge(Exception):
    pass


def _rules(request: Request) -> RulesConfig:
    rules = services(request).rules
    if rules is None:
        raise ApiError(503, NO_CONFIG_MESSAGE)
    return rules


def _store(request: Request) -> EditableFile:
    """The rules.yml the editor reads and writes (one per app, for its file lock)."""
    rules = _rules(request)
    store: EditableFile | None = getattr(request.app.state, "rules_store", None)
    if store is None:
        store = EditableFile(rules.rules_file, rules.history_dir)
        request.app.state.rules_store = store
    return store


def _role_state(request: Request) -> dict[str, Any] | None:
    """Read-only for a caller below editor (record 0010: the UI hides what the role can't do)"""
    from qbt_rules import auth

    who = auth.current(request)
    if who is not None and not auth.at_least(who.role, "editor"):
        return {
            "editable": False,
            "readonly_reason": f"Saving needs the editor role; you have {who.role}",
        }
    return None


def _editor_state(request: Request, store: EditableFile) -> dict[str, Any]:
    """Whether rules.yml can be saved from the editor right now, and why not"""
    if (by_role := _role_state(request)) is not None:
        return by_role
    if not request.app.state.config.editor_enabled:
        return {
            "editable": False,
            "readonly_reason": "Saving is turned off (server.editor_enabled: false)",
        }
    ok, reason = store.writable()
    return {"editable": ok, "readonly_reason": reason}


def _db_editor_state(request: Request, db: StateDB) -> dict[str, Any]:
    """Whether the ruleset can be saved from the editor right now, and why not"""
    if (by_role := _role_state(request)) is not None:
        return by_role
    if not request.app.state.config.editor_enabled:
        return {
            "editable": False,
            "readonly_reason": "Saving is turned off (server.editor_enabled: false)",
        }
    # WAL mode writes -wal and -shm files beside the database, so its directory must be
    # writable too
    targets = [db.path.parent] + ([db.path] if db.path.exists() else [])
    for target in targets:
        if not os.access(target, os.W_OK):
            return {
                "editable": False,
                "readonly_reason": f"{target} is not writable by the server",
            }
    return {"editable": True, "readonly_reason": None}


def _db_snapshot(db: StateDB) -> dict[str, Any]:
    """The ruleset as the file editor's snapshot: YAML export, revision as ETag"""
    revision, raw = db.load_with_revision()
    text = export_yaml(raw) if revision else ""
    modified_at = db.revision_created_at(revision) if revision else None
    return {
        "content": text,
        "etag": str(revision),
        "modified_at": modified_at,
        "size": len(text.encode("utf-8")),
    }


# SQLite's largest integer: a longer revision number can't be looked up (OverflowError)
_MAX_REVISION = 2**63 - 1


def _is_number(value: str) -> bool:
    """ASCII digits only (str.isdigit() also takes "²", which int() refuses), and within
    SQLite's integer range, so an oversized number is "no such revision", not a server error"""
    # The length first: int() refuses a string of over 4300 digits with ValueError
    return (
        value.isascii()
        and value.isdecimal()
        and len(value) <= len(str(_MAX_REVISION))
        and int(value) <= _MAX_REVISION
    )


def _revision_content(db: StateDB, revision: int) -> str | None:
    """A revision as text: what it was saved or imported from, else its export"""
    text = db.revision_text(revision)
    if text is not None:
        return text
    snapshot = db.revision_snapshot(revision)
    return None if snapshot is None else export_yaml(snapshot)


def _strip_etag(value: object) -> str | None:
    """'W/"abc"' / '"abc"' / 'abc' -> 'abc'"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("W/"):
        value = value[2:]
    return value.strip('"') or None


def _is_json(content_type: str) -> bool:
    mimetype = content_type.split(";", 1)[0].strip().lower()
    return mimetype == "application/json" or (
        mimetype.startswith("application/") and mimetype.endswith("+json")
    )


async def read_json_body(request: Request) -> dict[str, Any]:
    """The body as a JSON object, or {} when it isn't one (Flask's get_json(silent=True)).

    413 once more than MAX_REQUEST_BYTES has arrived, for a body sent without a
    Content-Length (a declared one is refused earlier, by api.BodyLimit).
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            raise _TooLarge
        chunks.append(chunk)
    if not _is_json(request.headers.get("content-type", "")):
        return {}
    try:
        data = json.loads(b"".join(chunks))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def _content(request: Request) -> tuple[str, dict[str, Any]]:
    try:
        body = await read_json_body(request)
    except _TooLarge:
        raise ApiError(413, TOO_LARGE_MESSAGE) from None
    content = body.get("content")
    if not isinstance(content, str):
        raise ApiError(400, "Body must be JSON with a 'content' string")
    return content, body


@router.get(
    "/api/rules/source",
    dependencies=Viewer,
    summary="rules.yml as text, with its ETag",
    response_model=m.RulesSource,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def rules_source(request: Request) -> CompatJSONResponse:
    """The ETag (also in the `ETag` header) is what a save sends back as If-Match. On the
    state database the content is the ruleset's YAML export and the ETag its revision."""
    db = _rules(request).state
    if db is not None:
        current = _db_snapshot(db)
        return CompatJSONResponse(
            {**current, "path": str(db.path), **_db_editor_state(request, db)},
            headers={"ETag": f'"{current["etag"]}"', "Cache-Control": "no-store"},
        )
    store = _store(request)
    snapshot = store.read()
    return CompatJSONResponse(
        {**snapshot.to_dict(), "path": str(store.path), **_editor_state(request, store)},
        headers={"ETag": f'"{snapshot.etag}"', "Cache-Control": "no-store"},
    )


@router.post(
    "/api/rules/validate",
    dependencies=ViewerPost,
    summary="Validate a candidate rules.yml without saving it",
    response_model=m.Validation,
    openapi_extra=_CONTENT_BODY,
    responses={**error_responses(400, 403, 413), **AUTH_ERRORS},
)
async def rules_validate(request: Request) -> CompatJSONResponse:
    """Each issue has its severity, message, path and line and column."""
    content, _ = await _content(request)
    return CompatJSONResponse(await run_in_threadpool(validate_rules_text, content))


@router.post(
    "/api/rules/import",
    dependencies=EditorWrite,
    summary="Replace the whole ruleset with YAML text, as one revision",
    response_model=m.Imported,
    openapi_extra=_CONTENT_BODY,
    responses={
        **error_responses(400, 403, 413, 428, 503),
        412: {"model": m.Conflict, "description": "The rules changed since that revision"},
        422: {"model": m.Invalid, "description": "Validation found errors: not saved"},
        **AUTH_ERRORS,
    },
)
async def rules_import(request: Request) -> CompatJSONResponse:
    """`content` is a whole rules.yml. Send the revision the edit started from (the ETag of
    GET /api/rules/source or /api/rules/export) as `If-Match` (or `etag` in the body). 200
    when saved or unchanged; the new revision is in the body and the `ETag` header. A text
    without a `schedule` key leaves the schedule as it is; `schedule: []` clears it. Audited
    as `rules.import`. Replaces `PUT /api/rules/source`, removed."""
    db = _rules(request).state
    if db is not None:
        content, body = await _content(request)
        return await run_in_threadpool(_save_db, request, db, content, body)
    store = _store(request)
    content, body = await _content(request)
    # The validation and the file write block: off the event loop
    return await run_in_threadpool(_save, request, store, content, body)


@router.put("/api/rules/source", include_in_schema=False)
def rules_source_removed() -> CompatJSONResponse:
    """Removed (record 0011): answered here, or PUT /api/rules/{rule_id} would take it for a
    rule called source and say something less useful"""
    raise ApiError(
        405,
        "PUT /api/rules/source was removed: send the text to POST /api/rules/import",
        headers={"Allow": "GET"},
    )


def _if_match(request: Request, body: dict[str, Any]) -> str:
    if_match = _strip_etag(request.headers.get("If-Match")) or _strip_etag(body.get("etag"))
    if not if_match:
        raise ApiError(
            428,
            "Send the ETag from GET /api/rules/source as If-Match, so a save cannot overwrite "
            "changes made since",
        )
    return if_match


def _save_db(
    request: Request, db: StateDB, content: str, body: dict[str, Any]
) -> CompatJSONResponse:
    state = _db_editor_state(request, db)
    if not state["editable"]:
        raise ApiError(403, state["readonly_reason"])
    if_match = _if_match(request, body)

    def conflict() -> ApiError:
        current = _db_snapshot(db)
        return ApiError(
            412,
            "The rules changed since you opened them",
            {"current": current, "revision": int(current["etag"])},
        )

    if not _is_number(if_match):
        raise conflict()
    validation = validate_rules_text(content)
    if not validation["valid"]:
        raise ApiError(
            422,
            f"rules.yml has {validation['counts']['error']} error(s) -- not saved",
            {"validation": validation},
        )
    raw = parse_rules_text(content, "rules.yml")

    revision, current = db.load_with_revision()
    if int(if_match) != revision:
        raise conflict()
    # The text no longer holds all that is stored once the schedule is kept: keep no text then
    kept_text = None if keep_schedule(raw, current) else content
    try:
        changed = normalise(raw) != current
    except RulesImportError as e:
        raise ApiError(422, f"Not saved: {e}", {"validation": validation}) from None
    if changed:
        try:
            from qbt_rules import auth

            who = auth.current(request)
            revision = db.replace(
                raw,
                actor=who.actor if who else "editor",
                source="import",
                original_text=kept_text,
                if_revision=revision,
                audit=(
                    "rules.import",
                    auth.route_of(request),
                    {"role": who.role if who else None},
                ),
                audit_revision=True,
            )
        except RevisionConflictError:
            raise conflict() from None
        except RulesImportError as e:
            raise ApiError(422, f"Not saved: {e}", {"validation": validation}) from None
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                raise ApiError(503, f"{db.path} is busy, try again: {e}") from None
            raise ApiError(403, f"{db.path} could not be written: {e}") from None
        except sqlite3.Error as e:
            raise ApiError(403, f"{db.path} could not be written: {e}") from None
        try:
            _rules(request).reload_rules(force=True)
        except Exception as e:
            logger.warning(f"Saved the rules but reloading them failed: {e}")

    # The revision this save made (or found unchanged), not a fresh read: another save
    # landing meanwhile must not hand this client an ETag for rules it never saw
    text = export_yaml(normalise(raw) if changed else current)
    return CompatJSONResponse(
        {
            "saved": changed,
            "revision": revision,
            "etag": str(revision),
            "modified_at": db.revision_created_at(revision),
            "size": len(text.encode("utf-8")),
            "validation": validation,
        },
        headers={"ETag": f'"{revision}"'},
    )


def _save(
    request: Request, store: EditableFile, content: str, body: dict[str, Any]
) -> CompatJSONResponse:

    state = _editor_state(request, store)
    if not state["editable"]:
        raise ApiError(403, state["readonly_reason"])

    if_match = _strip_etag(request.headers.get("If-Match")) or _strip_etag(body.get("etag"))
    if not if_match:
        raise ApiError(
            428,
            "Send the ETag from GET /api/rules/source as If-Match, so a save cannot overwrite "
            "changes made since",
        )

    validation = validate_rules_text(content)
    if not validation["valid"]:
        raise ApiError(
            422,
            f"rules.yml has {validation['counts']['error']} error(s) -- not saved",
            {"validation": validation},
        )

    try:
        snapshot, changed = store.write(content, if_match)
    except FileNotWritableError as e:
        raise ApiError(403, str(e)) from None
    except FileConflictError as e:
        raise ApiError(
            412, "rules.yml changed since you opened it", {"current": e.current.to_dict()}
        ) from None

    if changed:
        try:
            _rules(request).reload_rules(force=True)
        except Exception as e:
            logger.warning(f"Saved rules.yml but reloading it failed: {e}")

    return CompatJSONResponse(
        {
            "saved": changed,
            "revision": None,
            "etag": snapshot.etag,
            "modified_at": snapshot.modified_at,
            "size": snapshot.size,
            "validation": validation,
        },
        headers={"ETag": f'"{snapshot.etag}"'},
    )


@router.get(
    "/api/rules/history",
    dependencies=Viewer,
    summary="Previous versions of rules.yml, newest first",
    response_model=m.History,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def rules_history(request: Request) -> CompatJSONResponse:
    """The versions editor saves replaced: on the state database, every earlier revision."""
    db = _rules(request).state
    if db is None:
        return CompatJSONResponse({"versions": _store(request).history()})
    versions = []
    for entry in db.revisions()[1:]:
        content = _revision_content(db, entry["revision"]) or ""
        versions.append(
            {
                "id": str(entry["revision"]),
                "saved_at": entry["created_at"],
                "size": len(content.encode("utf-8")),
            }
        )
    return CompatJSONResponse({"versions": versions})


@router.get(
    "/api/rules/history/{version_id}",
    dependencies=Viewer,
    summary="One previous version's content",
    response_model=m.HistoryVersion,
    responses={**error_responses(404, 503), **AUTH_ERRORS},
)
def rules_history_version(request: Request, version_id: str) -> CompatJSONResponse:
    """Restore it by saving it."""
    db = _rules(request).state
    if db is not None:
        found = _revision_content(db, int(version_id)) if _is_number(version_id) else None
        if found is None:
            raise ApiError(404, f"No saved version {version_id}")
        return CompatJSONResponse({"id": version_id, "content": found})
    content = _store(request).read_version(version_id)
    if content is None:
        raise ApiError(404, f"No saved version {version_id}")
    return CompatJSONResponse({"id": version_id, "content": content})


@router.get(
    "/api/rules/catalog",
    dependencies=Viewer,
    summary="The fields, operators and actions rules can use",
    response_model=m.Catalog,
    responses=AUTH_ERRORS,
)
def rules_catalog(request: Request) -> CompatJSONResponse:
    """For the editor's autocomplete, plus the contexts the schedule fires."""
    catalog = schema.catalog()
    rules = services(request).rules
    schedule = rules.schedule if rules is not None else []
    catalog["schedule_contexts"] = sorted({str(entry.get("context")) for entry in schedule})
    return CompatJSONResponse(catalog)


@router.get(
    "/api/config/source",
    dependencies=Admin,
    summary="config.yaml as text, read-only, with credentials masked",
    response_model=m.ConfigSource,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def config_source(request: Request) -> CompatJSONResponse:
    config_file = _rules(request).config_file
    try:
        view = redacted_config_view(config_file.read_text("utf-8"))
    except FileNotFoundError:
        view = {
            "content": "",
            "redacted": [],
            "issues": [
                {
                    "severity": "info",
                    "message": f"{config_file} does not exist: every setting comes from its "
                    "environment variable or its default",
                    "path": "",
                    "line": None,
                    "column": None,
                    "end_line": None,
                    "end_column": None,
                }
            ],
        }
    return CompatJSONResponse(
        {**view, "path": str(config_file)}, headers={"Cache-Control": "no-store"}
    )
