"""The backup routes of record 0011, admin only, on the backup core of record 0012 (backup.py).

``POST /api/backup`` answers with a new archive of the state database as a download. It is
written into a private scratch directory (never ``backup.path``, so it is not pruned and not
left behind) and removed once sent.

``POST /api/backup/restore`` takes an archive as the raw request body (``application/gzip``),
up to ``backup.max_upload_mb``, and is two calls:

1. ``?preview=1``: the archive is checked as ``qbt-rules backup verify`` checks it, and the
   answer is the preview (counts now and in the archive, the ruleset diff) with the archive's
   ``sha256``. Nothing changes.
2. The same archive again with ``?confirm=<that sha256>``: checked again, then restored by
   ``backup.restore_backup``, which writes the pre-restore archive into ``backup.path`` first and
   copies the rows in one transaction with an audit entry. Without ``confirm`` the answer is
   428; with another archive's, 412. So a restore is always of the archive that was previewed.

The server's ``auth.session_secret`` (or ``session.key``) is outside the state database, so a
restore keeps everyone's session, the restoring admin's included.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from qbt_rules import api_models as m
from qbt_rules.api import (
    AUTH_ERRORS,
    BOOL_VALUES,
    Admin,
    ApiError,
    CompatJSONResponse,
    error_responses,
    services,
)
from qbt_rules.state import StateDB, StateError
from qbt_rules.utils import parse_bool

logger = logging.getLogger(__name__)

router = APIRouter(tags=["backup"])

ARCHIVE_TYPE = "application/gzip"
UPLOAD_NAME = "upload.tar.gz"
_CHUNK = 1024 * 1024


def _state(request: Request) -> StateDB:
    rules = services(request).rules
    state = rules.state if rules is not None else None
    if state is None:
        raise ApiError(503, "Backups are of the state database, which this server has no")
    return state


def _workdir(request: Request) -> Path | None:
    """Where scratch files go: beside the state database (the same filesystem, sized for it),
    else the system's temporary directory."""
    parent: Path = request.app.state.config.state_path.parent
    return parent if parent.is_dir() else None


def _scratch(request: Request) -> Path:
    try:
        return Path(tempfile.mkdtemp(prefix=".qbt-rules-http-", dir=_workdir(request)))
    except OSError as e:
        raise ApiError(500, f"Cannot make a scratch directory: {e.strerror or e}") from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _who(request: Request) -> Any:
    from qbt_rules import auth

    who = auth.current(request)
    assert who is not None  # noqa: S101  require_role set it
    return who


# -- download -----------------------------------------------------------------------------------


@router.post(
    "/api/backup",
    summary="Download a new backup archive of the state database",
    response_class=FileResponse,
    dependencies=Admin,
    responses={
        200: {
            "content": {ARCHIVE_TYPE: {"schema": {"type": "string", "format": "binary"}}},
            "description": "The archive, `qbt-rules-backup-<time>.tar.gz`",
        },
        **error_responses(500, 503),
        **AUTH_ERRORS,
    },
)
def backup_download(request: Request) -> FileResponse:
    """The same archive `qbt-rules backup create` writes (record 0012): `manifest.json` and an
    online-backup copy of the state database; never the job queue or a secret. It holds the
    rules and the audit log: keep it private. Not written to `backup.path`, so not pruned."""
    from qbt_rules import auth
    from qbt_rules.backup import create_backup

    state = _state(request)
    tmp = _scratch(request)
    try:
        path = create_backup(state, tmp)
        size, digest = path.stat().st_size, _sha256(path)
    except (StateError, OSError) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        logger.error(f"Backup download failed: {e}")
        raise ApiError(500, f"The backup could not be made: {e}") from None
    auth.audit(
        request, "backup.download", _who(request), archive=path.name, sha256=digest, size=size
    )
    return FileResponse(
        path,
        media_type=ARCHIVE_TYPE,
        filename=path.name,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True),
    )


# -- restore ------------------------------------------------------------------------------------


async def _receive_archive(request: Request, target: Path, limit: int) -> None:
    """The body into ``target``, refused past ``limit`` bytes as it arrives (a body without
    Content-Length; a declared one was refused already, by api.BodyLimit)."""
    size = 0
    with target.open("wb") as out:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise ApiError(
                    413,
                    f"A backup archive may be at most {limit // (1024 * 1024)} MB "
                    "(backup.max_upload_mb)",
                )
            await run_in_threadpool(out.write, chunk)
    if size == 0:
        raise ApiError(400, f"Send the archive as the request body ({ARCHIVE_TYPE})")


def _check_and_maybe_restore(
    request: Request,
    upload: Path,
    *,
    scope: str,
    preview_only: bool,
    confirm: str | None,
) -> dict[str, Any]:
    """The archive checked (every time: a confirm is checked again), then the preview or the
    restore. Runs in the threadpool: it reads and writes SQLite."""
    from qbt_rules.backup import BackupError, checked_archive, max_bytes, preview, restore_backup

    config = request.app.state.config
    state = _state(request)
    digest = _sha256(upload)
    if not preview_only:
        if not confirm:
            raise ApiError(
                428,
                "Preview first: send the archive with ?preview=1, then again with "
                "?confirm=<the preview's sha256>",
            )
        if confirm.strip().lower() != digest:
            raise ApiError(
                412,
                "This is not the archive that was previewed (its sha256 differs): preview it first",
                {"sha256": digest},
            )
    try:
        state.check_schema()
        with checked_archive(
            upload, max_bytes=max_bytes(config.backup_max_upload_mb), workdir=upload.parent
        ) as checked:
            shown = preview(state, checked, scope)
            if preview_only:
                return {"sha256": digest, "warnings": checked.warnings, **shown}
            done = restore_backup(
                state,
                checked,
                scope=scope,
                actor=_who(request).actor,
                backup_dir=config.backup_path,
                source_name=f"upload sha256:{digest}",
            )
    except BackupError as e:
        # A refusal names the scratch file; the caller knows it as "the archive"
        message = str(e).replace(str(upload), "the archive")
        if "not restorable" in message:
            raise ApiError(422, message) from None
        logger.error(f"Restore failed: {message}")
        raise ApiError(500, message) from None
    except StateError as e:
        raise ApiError(500, f"The state database can't be restored into: {e}") from None
    return {
        "restored": True,
        "scope": scope,
        "sha256": digest,
        "revision": done.revision,
        "pre_restore": done.pre_restore.name,
        "tables": list(done.tables),
    }


@router.post(
    "/api/backup/restore",
    summary="Restore a backup archive: preview it, then confirm",
    dependencies=Admin,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {ARCHIVE_TYPE: {"schema": {"type": "string", "format": "binary"}}},
            "description": "The archive, as the raw body (at most backup.max_upload_mb)",
        }
    },
    response_model=m.BackupPreview | m.BackupRestored,
    responses={**error_responses(400, 412, 413, 422, 428, 500, 503), **AUTH_ERRORS},
)
async def backup_restore(
    request: Request,
    preview: str | None = Query(
        None, description="true: check the archive and show what a restore would change; no change"
    ),
    confirm: str | None = Query(
        None, description="The preview's `sha256`: restore this archive (the one previewed)"
    ),
    scope: Literal["rules", "all"] = Query(
        "rules",
        description="rules: the rules, refs, vars and schedule. all: also settings, the audit "
        "log and the daily rollup",
    ),
) -> CompatJSONResponse:
    """Checked as `qbt-rules backup verify` checks it (size, members, checksum, schema,
    integrity, ruleset); a refused archive is a 422 and changes nothing. A restore first writes
    `qbt-rules-pre-restore-<time>.tar.gz` into `backup.path` (never pruned), then copies the
    rows in one transaction as a new revision, with a `backup.restore` audit entry. Sessions
    are kept: the session signing key is outside the state database."""
    if preview is not None and preview.lower() not in BOOL_VALUES:
        raise ApiError(400, f"preview must be one of {', '.join(sorted(BOOL_VALUES))}")
    config = request.app.state.config
    tmp = _scratch(request)
    try:
        upload = tmp / UPLOAD_NAME
        await _receive_archive(request, upload, config.backup_max_upload_mb * 1024 * 1024)
        result = await run_in_threadpool(
            _check_and_maybe_restore,
            request,
            upload,
            scope=scope,
            preview_only=parse_bool(preview),
            confirm=confirm,
        )
    finally:
        with contextlib.suppress(OSError):
            await run_in_threadpool(shutil.rmtree, tmp)
    return CompatJSONResponse(result, headers={"Cache-Control": "no-store"})
