"""
Backup archives of the state database, and restoring one (record 0012)

An archive is a ``.tar.gz`` of exactly two members: ``manifest.json`` (the format, the app and
schema versions, when, the counts and a sha256 of the database copy) and ``state.db`` (an
SQLite online-backup copy). The job queue and every secret are outside the state database, so
outside the archive too.

Restoring treats the archive as hostile until it is checked, in this order: the file's size is
capped (``backup.max_upload_mb``), the decompressed stream is capped (MAX_MEMBER_BYTES), only
the two known members are read and none is extracted by its own path; the manifest is parsed
and its sha256 compared (it detects corruption, **not tampering**: it travels in the archive);
the copy, a scratch file, passes ``PRAGMA integrity_check`` and a schema check (its objects
must be exactly what this code's migrations create at its version); newer than this code is
refused, older is migrated (on the scratch copy); its ruleset passes ``check_rules_structure``.
Only then is the live database touched: an automatic pre-restore archive is taken, and the rows
are copied from the ATTACHed scratch copy in one transaction (the file is never swapped), with
a new revision and an audit entry.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from qbt_rules import __version__
from qbt_rules.state import (
    MIGRATIONS,
    SCHEMA_VERSION,
    VARS_SCHEDULE_VERSION,
    StateDB,
    StateError,
    insert_audit,
    insert_revision,
    read_ruleset,
    snapshot_json,
)

logger = logging.getLogger(__name__)

FORMAT = 1
MANIFEST = "manifest.json"
DATABASE = "state.db"
BACKUP_PREFIX = "qbt-rules-backup-"
PRE_RESTORE_PREFIX = "qbt-rules-pre-restore-"
SUFFIX = ".tar.gz"
_STAMP = "%Y%m%dT%H%M%SZ"
# Pruning deletes only files named like this, inside backup.path; a pre-restore archive never is
BACKUP_NAME = re.compile(r"qbt-rules-backup-\d{8}T\d{6}Z\.tar\.gz", re.ASCII)
PRE_RESTORE_NAME = re.compile(r"qbt-rules-pre-restore-\d{8}T\d{6}Z(-\d+)?\.tar\.gz", re.ASCII)
# Decompressed: no member (and no tar header) may grow past these
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_HEADER_BYTES = 64 * 1024
_CHUNK = 1024 * 1024
DEFAULT_MAX_UPLOAD_MB = 64
ARCHIVE_MODE = 0o600

# What each restore scope replaces: rules also replaces vars, the schedule and whatever else
# rules.yml held (ruleset_extra: instances, version); all adds the tables that are not the
# ruleset. A table this schema doesn't have yet (settings) is skipped.
SCOPE_TABLES: dict[str, tuple[str, ...]] = {
    "rules": ("rules", "refs", "vars", "schedule", "ruleset_extra"),
    "all": (
        "rules",
        "refs",
        "vars",
        "schedule",
        "ruleset_extra",
        "settings",
        "audit_log",
        "daily_rollup",
        "daily_rule_rollup",
    ),
}
_COUNTED = {
    "rules": "rules",
    "refs": "refs",
    "revisions": "ruleset_revisions",
    "settings": "settings",
    "audit": "audit_log",
}


class BackupError(StateError):
    """An archive that can't be made, read or restored; the message is one line"""


# -- making one ---------------------------------------------------------------------------------


def archive_name(prefix: str = BACKUP_PREFIX, now: datetime | None = None) -> str:
    return f"{prefix}{(now or datetime.now(UTC)).strftime(_STAMP)}{SUFFIX}"


def _table_names(conn: sqlite3.Connection, schema: str = "main") -> set[str]:
    rows = conn.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table'")  # noqa: S608  schema is "main" or "archive", never user input
    return {str(r[0]) for r in rows}


def _counts(conn: sqlite3.Connection, schema: str = "main") -> dict[str, int]:
    tables = _table_names(conn, schema)
    counts = {}
    for name, table in _COUNTED.items():
        if table in tables:
            row = conn.execute(f"SELECT COUNT(*) FROM {schema}.{table}").fetchone()  # noqa: S608  fixed names
            counts[name] = int(row[0])
        else:
            counts[name] = 0
    return counts


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _exclusive_file(path: Path) -> IO[bytes]:
    """A new file at ``path``, mode 0600 from its creation; refused if it exists"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHIVE_MODE)
    os.fchmod(fd, ARCHIVE_MODE)  # whatever the umask
    return os.fdopen(fd, "wb")


def _publish(partial: Path, final: Path) -> None:
    """Move the finished archive into place, never over an existing file"""
    try:
        os.link(partial, final)
    except FileExistsError:
        raise BackupError(f"{final} already exists: not overwritten") from None
    except OSError as e:
        if e.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
            raise
        # A filesystem without hard links: checked, then renamed
        if final.exists():
            raise BackupError(f"{final} already exists: not overwritten") from None
        os.replace(partial, final)
        return
    partial.unlink()


def create_backup(
    db: StateDB, target: Path, *, prefix: str = BACKUP_PREFIX, now: datetime | None = None
) -> Path:
    """
    Write an archive of the state database

    Args:
        db: The state database
        target: A directory (the archive gets its standard name inside) or a new file's path
        prefix: The name's prefix: BACKUP_PREFIX, or PRE_RESTORE_PREFIX for a restore's own
        now: The time in the name and the manifest (tests)

    Returns:
        The archive's path

    Raises:
        BackupError: No database, or the archive can't be written; nothing is left behind
        StateSchemaError: The database is newer than this code
    """
    now = now or datetime.now(UTC)
    if not db.path.is_file():
        raise BackupError(f"no state database at {db.path} to back up")
    db.check_schema()
    path = target / archive_name(prefix, now) if target.is_dir() else target
    if prefix == PRE_RESTORE_PREFIX:
        # Two restores in one second must not fail on the name: -2, -3, ...
        stem = path.name[: -len(SUFFIX)]
        n = 1
        while path.exists():
            n += 1
            path = path.with_name(f"{stem}-{n}{SUFFIX}")
    if path.exists():
        raise BackupError(f"{path} already exists: not overwritten")
    if not path.parent.is_dir():
        raise BackupError(f"{path.parent} is not a directory")
    try:
        # The scratch copy sits beside the archive: the same filesystem, sized for it
        with tempfile.TemporaryDirectory(prefix=".qbt-rules-backup-", dir=path.parent) as tmp:
            copy = Path(tmp) / DATABASE
            db.backup_to(copy)
            with contextlib.closing(sqlite3.connect(copy)) as conn:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                counts = _counts(conn)
            manifest = {
                "format": FORMAT,
                "app_version": __version__,
                "schema_version": version,
                "created": now.isoformat(),
                "contents": {**counts, "sha256": _sha256(copy)},
            }
            partial = Path(tmp) / (path.name + ".partial")
            _write_archive(partial, manifest, copy, now)
            _publish(partial, path)
    except OSError as e:
        raise BackupError(f"cannot write {path}: {e.strerror or e}") from None
    except sqlite3.Error as e:
        raise BackupError(f"cannot back up {db.path}: {e}") from None
    logger.info(f"Backup written: {path}")
    return path


def _write_archive(path: Path, manifest: dict[str, Any], database: Path, now: datetime) -> None:
    body = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    with _exclusive_file(path) as raw:
        with tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for name, size in ((MANIFEST, len(body)), (DATABASE, database.stat().st_size)):
                info = tarfile.TarInfo(name)
                info.size = size
                info.mode = ARCHIVE_MODE
                info.mtime = int(now.timestamp())
                if name == MANIFEST:
                    tar.addfile(info, io.BytesIO(body))
                else:
                    with database.open("rb") as f:
                        tar.addfile(info, f)
        raw.flush()
        os.fsync(raw.fileno())


# -- listing and pruning ------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveEntry:
    path: Path
    kind: str  # "backup" or "pre-restore"
    created: str  # from the name, ISO 8601
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.path.name,
            "path": str(self.path),
            "kind": self.kind,
            "created": self.created,
            "size": self.size,
        }


def list_archives(directory: Path) -> list[ArchiveEntry]:
    """The archives in ``directory`` by their names (not followed through links), oldest first"""
    if not directory.is_dir():
        return []
    found = []
    for path in directory.iterdir():
        if BACKUP_NAME.fullmatch(path.name):
            kind, prefix = "backup", BACKUP_PREFIX
        elif PRE_RESTORE_NAME.fullmatch(path.name):
            kind, prefix = "pre-restore", PRE_RESTORE_PREFIX
        else:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        stamp = path.name[len(prefix) : len(prefix) + 16]
        try:
            created = datetime.strptime(stamp, _STAMP).replace(tzinfo=UTC).isoformat()
        except ValueError:
            continue  # the shape of a name but no real time: not ours, so never pruned
        found.append(ArchiveEntry(path, kind, created, path.stat().st_size))
    return sorted(found, key=lambda e: (e.created, e.path.name))


def prune(directory: Path, keep: int) -> list[Path]:
    """
    Delete all but the newest ``keep`` scheduled-style archives in ``directory``

    Only regular files directly inside it whose names match BACKUP_NAME; a pre-restore archive,
    an archive named by hand and anything else are never touched.
    """
    if keep < 1:
        raise ValueError("keep must be at least 1")
    backups = [e for e in list_archives(directory) if e.kind == "backup"]
    removed = []
    for entry in backups[:-keep]:
        try:
            entry.path.unlink()
            removed.append(entry.path)
        except FileNotFoundError:
            continue
    for path in removed:
        logger.info(f"Backup pruned (backup.keep {keep}): {path}")
    return removed


def scheduled_backup(db: StateDB, directory: Path, keep: int) -> Path:
    """The scheduler's job: an archive into backup.path, then pruning to backup.keep"""
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:
        raise BackupError(f"cannot create {directory}: {e.strerror or e}") from None
    path = create_backup(db, directory)
    prune(directory, keep)
    return path


# -- reading one --------------------------------------------------------------------------------


class _Refused(Exception):
    pass


_EXTENDED_HEADERS = (
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
)


class _BoundedTarInfo(tarfile.TarInfo):
    """A tar header that refuses an extended (pax or GNU long-name) header past a small size:
    tarfile reads those whole into memory before the member they describe"""

    def _proc_member(self, tarfile_: tarfile.TarFile) -> tarfile.TarInfo:
        if self.type in _EXTENDED_HEADERS and self.size > _MAX_HEADER_BYTES:
            raise _Refused("an oversized tar header")
        # A private hook (typeshed has no stub for it), stable since Python 2
        if self.type == tarfile.GNUTYPE_SPARSE:
            # Its extension blocks are read whole before the member could be refused
            raise _Refused("a sparse member")
        result: tarfile.TarInfo = super()._proc_member(tarfile_)  # type: ignore[misc]
        return result

    # The pax forms of a sparse member (GNU 0.0, 0.1, 1.0): refused before their maps are read
    def _proc_gnusparse_00(self, *args: object) -> None:
        raise _Refused("a sparse member")

    def _proc_gnusparse_01(self, *args: object) -> None:
        raise _Refused("a sparse member")

    def _proc_gnusparse_10(self, *args: object) -> None:
        raise _Refused("a sparse member")


class _CappedReader(io.RawIOBase):
    """The decompressed stream, refused past ``limit`` bytes: a gzip bomb stops here"""

    def __init__(self, inner: gzip.GzipFile, limit: int):
        self.inner = inner
        self.remaining = limit

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        view = memoryview(buffer).cast("B")
        want = min(len(view), self.remaining + 1)
        data = self.inner.read(want)
        if len(data) > self.remaining:
            raise _Refused("more than the decompressed-size limit")
        self.remaining -= len(data)
        view[: len(data)] = data
        return len(data)


@dataclass
class Checked:
    """An archive that passed every check, its database a migrated scratch copy"""

    manifest: dict[str, Any]
    scratch: Path
    ruleset: dict[str, Any]
    counts: dict[str, int]
    migrated_from: int
    warnings: list[str] = field(default_factory=list)


def _refuse(path: Path, why: str) -> BackupError:
    return BackupError(f"{path}: not restorable: {why}")


def _read_members(path: Path, scratch: Path) -> tuple[bytes, str]:
    """(manifest bytes, the database's sha256), the database written to ``scratch``"""
    limit = MAX_MEMBER_BYTES + MAX_MANIFEST_BYTES + 64 * _MAX_HEADER_BYTES
    manifest: bytes | None = None
    digest: str | None = None
    with (
        path.open("rb") as raw,
        gzip.GzipFile(fileobj=raw, mode="rb") as unzipped,
        io.BufferedReader(_CappedReader(unzipped, limit)) as capped,
        tarfile.open(fileobj=capped, mode="r|", tarinfo=_BoundedTarInfo) as tar,
    ):
        for member in tar:
            seen = {MANIFEST: manifest is not None, DATABASE: digest is not None}
            if member.name not in seen:
                raise _Refused(f"an unexpected member {member.name[:80]!r}")
            if seen[member.name]:
                raise _Refused(f"{member.name} twice")
            if not member.isfile() or member.issparse():
                raise _Refused(f"{member.name} is not a regular file")
            cap = MAX_MANIFEST_BYTES if member.name == MANIFEST else MAX_MEMBER_BYTES
            if member.size > cap:
                raise _Refused(f"{member.name} is larger than {cap // (1024 * 1024)} MB")
            source = tar.extractfile(member)
            if source is None:
                raise _Refused(f"{member.name} can't be read")
            if member.name == MANIFEST:
                manifest = source.read(cap + 1)
                continue
            hashed = hashlib.sha256()
            total = 0
            with _exclusive_file(scratch) as out:
                while chunk := source.read(_CHUNK):
                    total += len(chunk)
                    if total > cap:
                        raise _Refused(f"{DATABASE} is larger than {cap // (1024 * 1024)} MB")
                    hashed.update(chunk)
                    out.write(chunk)
            digest = hashed.hexdigest()
    if manifest is None:
        raise _Refused(f"no {MANIFEST}")
    if digest is None:
        raise _Refused(f"no {DATABASE}")
    return manifest, digest


def _parse_manifest(text: bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(text)
    except (ValueError, RecursionError):
        raise _Refused(f"{MANIFEST} is not JSON") from None
    if not isinstance(manifest, dict):
        raise _Refused(f"{MANIFEST} is not an object")
    if manifest.get("format") != FORMAT or isinstance(manifest.get("format"), bool):
        raise _Refused(f"format {manifest.get('format')!r}; this qbt-rules reads format {FORMAT}")
    version = manifest.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise _Refused(f"{MANIFEST} has no valid schema_version")
    contents = manifest.get("contents")
    sha = contents.get("sha256") if isinstance(contents, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise _Refused(f"{MANIFEST} has no valid contents.sha256")
    if not isinstance(manifest.get("created"), str):
        raise _Refused(f"{MANIFEST} has no created time")
    return manifest


def _schema_objects(conn: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    rows = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    return sorted((str(t), str(n), str(tb), s) for t, n, tb, s in rows)


def _reference_schema(version: int) -> list[tuple[str, str, str, str | None]]:
    """The schema objects this code's migrations create at ``version``"""
    with contextlib.closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        for step in MIGRATIONS[:version]:
            for statement in step:
                conn.execute(statement)
        return _schema_objects(conn)


def _guarded(path: Path) -> sqlite3.Connection:
    """A connection to an archive's copy: its schema is not trusted to run anything"""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    return conn


def _check_database(scratch: Path, manifest: dict[str, Any]) -> int:
    """The schema check, then integrity_check, on the scratch copy; its schema version

    The schema first: until it is known to be exactly this code's, nothing (integrity_check
    included) walks the tables it declares.
    """
    try:
        with contextlib.closing(_guarded(scratch)) as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version != manifest["schema_version"]:
                raise _Refused(
                    f"{DATABASE} has schema version {version}, the manifest says "
                    f"{manifest['schema_version']}"
                )
            if version > SCHEMA_VERSION:
                raise _Refused(
                    f"schema version {version} is newer than this qbt-rules knows "
                    f"({SCHEMA_VERSION}): restore it with the version that made it "
                    f"({manifest.get('app_version', 'unknown')})"
                )
            if _schema_objects(conn) != _reference_schema(version):
                raise _Refused(
                    f"{DATABASE} does not have the schema qbt-rules gives version {version}"
                )
            result = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
            if result != ["ok"]:
                raise _Refused(f"{DATABASE} fails integrity_check: {result[0][:120]}")
    except sqlite3.DatabaseError as e:
        raise _Refused(f"{DATABASE} is not a usable database ({e})") from None
    return version


@contextlib.contextmanager
def checked_archive(
    path: Path, *, max_bytes: int, workdir: Path | None = None
) -> Iterator[Checked]:
    """
    Check an archive as a restore would, yielding it with its migrated scratch copy

    Nothing outside the scratch directory (removed on exit) is written.

    Args:
        path: The archive
        max_bytes: The largest archive file accepted (backup.max_upload_mb)
        workdir: Where the scratch directory goes (default: the system's temporary directory)

    Raises:
        BackupError: Any check failed; the message says which
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        raise BackupError(f"cannot read {path}: {e.strerror or e}") from None
    if size > max_bytes:
        raise _refuse(
            path,
            f"{size} bytes is over the {max_bytes // (1024 * 1024)} MB limit "
            "(backup.max_upload_mb)",
        )
    try:
        scratch_dir = tempfile.TemporaryDirectory(prefix=".qbt-rules-restore-", dir=workdir)
    except OSError as e:
        where = workdir or Path(tempfile.gettempdir())
        raise BackupError(
            f"cannot make a scratch directory in {where}: {e.strerror or e}"
        ) from None
    with scratch_dir as tmp:
        scratch = Path(tmp) / DATABASE
        try:
            text, digest = _read_members(path, scratch)
            manifest = _parse_manifest(text)
            # Corruption, not tampering: the checksum travels in the same archive
            if not hmac.compare_digest(digest, manifest["contents"]["sha256"]):
                raise _Refused(f"{DATABASE} does not match the manifest's sha256 (corrupt)")
            version = _check_database(scratch, manifest)
        except _Refused as e:
            raise _refuse(path, str(e)) from None
        except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, RecursionError) as e:
            raise _refuse(path, f"not a readable .tar.gz ({e})") from None
        except OSError as e:
            raise _refuse(path, f"unreadable ({e.strerror or e})") from None

        copy = StateDB(scratch)
        try:
            copy.migrate()
            with contextlib.closing(sqlite3.connect(scratch, isolation_level=None)) as conn:
                # A single file again, so it can be ATTACHed read-only
                conn.execute("PRAGMA journal_mode = DELETE")
                counts = _counts(conn)
            ruleset = copy.load_rows()
        except sqlite3.Error as e:
            raise _refuse(path, f"its database could not be migrated ({e})") from None
        except (ValueError, TypeError, RecursionError) as e:
            raise _refuse(path, f"its ruleset rows are not valid JSON objects ({e})") from None
        try:
            snapshot_json(ruleset)
        except RecursionError:
            raise _refuse(path, "its rules nest too deeply to load") from None
        except StateError as e:
            raise _refuse(path, f"its rules would not load: {e}") from None
        yield Checked(manifest, scratch, ruleset, counts, version)


# -- the preview --------------------------------------------------------------------------------


def _keyed(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    rules = {str(r.get("id")): r for r in raw.get("rules") or []}
    refs = {
        f"{kind}.{name}": body
        for kind, group in (raw.get("refs") or {}).items()
        for name, body in (group or {}).items()
    }
    extras = {k: v for k, v in raw.items() if k not in ("rules", "refs")}
    return rules, refs, extras


def diff_rulesets(current: dict[str, Any], restored: dict[str, Any]) -> dict[str, Any]:
    """What a restore would change in the ruleset: rule ids, refs (kind.name), other keys"""
    out: dict[str, Any] = {}
    for label, now, then in zip(
        ("rules", "refs", "other"), _keyed(current), _keyed(restored), strict=True
    ):
        out[label] = {
            "added": sorted(set(then) - set(now)),
            "removed": sorted(set(now) - set(then)),
            "changed": sorted(k for k in set(now) & set(then) if now[k] != then[k]),
        }
    now_order = [str(r.get("id")) for r in current.get("rules") or []]
    then_order = [str(r.get("id")) for r in restored.get("rules") or []]
    common = set(now_order) & set(then_order)
    out["rules"]["reordered"] = [i for i in now_order if i in common] != [
        i for i in then_order if i in common
    ]
    return out


def preview(db: StateDB, checked: Checked, scope: str) -> dict[str, Any]:
    """Counts now and in the archive, and the ruleset diff; reads only"""
    if scope not in SCOPE_TABLES:
        raise BackupError(f"unknown scope {scope!r}: rules or all")
    if db.path.is_file() and db.check_schema() > 0:
        uri = f"{db.path.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn:
            current_counts = _counts(conn)
        current = db.load_rows()
    else:
        current_counts = {name: 0 for name in _COUNTED}
        current = {"rules": []}
    restored = checked.ruleset
    if checked.migrated_from < VARS_SCHEDULE_VERSION and "schedule" in current:
        # A restore keeps the current schedule (restore_backup): not a change
        restored = {**restored, "schedule": current["schedule"]}
    return {
        "scope": scope,
        "archive": {
            "created": checked.manifest["created"],
            "app_version": checked.manifest.get("app_version"),
            "schema_version": checked.manifest["schema_version"],
            "counts": checked.counts,
        },
        "current": {"counts": current_counts},
        "diff": diff_rulesets(current, restored),
    }


# -- restoring ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Restored:
    revision: int
    pre_restore: Path
    tables: tuple[str, ...]


def restore_backup(
    db: StateDB,
    checked: Checked,
    *,
    scope: str,
    actor: str,
    backup_dir: Path,
    source_name: str,
) -> Restored:
    """
    Replace the live database's rows in ``scope`` with the checked archive's, in one transaction

    The pre-restore archive is taken inside the same write lock, so it holds exactly what the
    restore replaces. Every refusal or failure rolls back: the live database is as it was.

    Raises:
        BackupError: The pre-restore archive or the copy failed; nothing changed
        StateSchemaError: The live database is newer than this code
    """
    if scope not in SCOPE_TABLES:
        raise BackupError(f"unknown scope {scope!r}: rules or all")
    db.migrate()
    try:
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as e:
        raise BackupError(
            f"cannot write the pre-restore archive into {backup_dir} (backup.path): "
            f"{e.strerror or e}; nothing changed"
        ) from None
    archive_uri = f"{checked.scratch.resolve().as_uri()}?mode=ro"
    live_uri = f"{db.path.resolve().as_uri()}?mode=rw"
    conn = sqlite3.connect(live_uri, uri=True, timeout=30, isolation_level=None)
    try:
        # ATTACH can't run inside a transaction; the archive's copy is read-only and untrusted
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
        conn.execute("ATTACH DATABASE ? AS archive", (archive_uri,))
        conn.execute("BEGIN IMMEDIATE")
        try:
            pre = create_backup(db, backup_dir, prefix=PRE_RESTORE_PREFIX)
            live_tables = _table_names(conn)
            copied = []
            for table in SCOPE_TABLES[scope]:
                if table not in live_tables:
                    continue
                if table == "schedule" and checked.migrated_from < VARS_SCHEDULE_VERSION:
                    # An archive from before the schedule table: its schedule was config.yaml's,
                    # not in the archive, so the current one is kept rather than emptied
                    continue
                columns = ", ".join(
                    f'"{r[1]}"' for r in conn.execute(f'PRAGMA main.table_info("{table}")')
                )
                conn.execute(f'DELETE FROM main."{table}"')  # noqa: S608  names from the schema
                conn.execute(
                    f'INSERT INTO main."{table}" ({columns}) '  # noqa: S608  names from the schema
                    f'SELECT {columns} FROM archive."{table}"'
                )
                copied.append(table)
            # What now stands must load, as any write's ruleset must; else nothing happened
            snapshot = snapshot_json(read_ruleset(conn))
            revision = insert_revision(conn, actor, "restore", snapshot, None)
            insert_audit(
                conn,
                actor,
                "backup.restore",
                source_name,
                {
                    "scope": scope,
                    "archive_created": checked.manifest["created"],
                    "archive_app_version": checked.manifest.get("app_version"),
                    "archive_schema_version": checked.manifest["schema_version"],
                    "sha256": checked.manifest["contents"]["sha256"],
                    "pre_restore": pre.name,
                    "revision": revision,
                    "tables": copied,
                },
            )
            conn.execute("COMMIT")
        except BaseException:
            # SQLite may already have rolled back itself (disk full): keep the real cause
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as e:
        raise BackupError(f"restore into {db.path} failed, nothing changed: {e}") from None
    except (ValueError, TypeError) as e:
        raise BackupError(f"restore into {db.path} failed, nothing changed: {e}") from None
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("DETACH DATABASE archive")
        conn.close()
    logger.info(
        f"Restored {source_name} into {db.path} (scope {scope}, revision {revision}, by "
        f"{actor}); the state before is in {pre}"
    )
    return Restored(revision, pre, tuple(copied))


def max_bytes(max_upload_mb: int) -> int:
    return max_upload_mb * 1024 * 1024
