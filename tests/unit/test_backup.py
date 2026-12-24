"""Backup archives and restore (record 0012): the format, the bounds, the checks, the restore."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sqlite3
import stat
import tarfile
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from qbt_rules import backup
from qbt_rules.backup import (
    BackupError,
    checked_archive,
    create_backup,
    diff_rulesets,
    list_archives,
    preview,
    prune,
    restore_backup,
    scheduled_backup,
)
from qbt_rules.cli import app
from qbt_rules.config import load_config
from qbt_rules.state import MIGRATIONS, SCHEMA_VERSION, StateDB, insert_audit

RULES = """\
refs:
  conditions:
    hd: {field: info.name, operator: contains, value: 1080p}
rules:
  - id: tag-hd
    conditions:
      all:
        - $ref: conditions.hd
    actions:
      - {type: add_tag, params: {tags: [hd]}}
  - id: stop-all
    conditions: []
    actions: [{type: stop}]
"""
OTHER = "rules:\n  - id: other\n    conditions: []\n    actions: [{type: stop}]\n"
LIMIT = 64 * 1024 * 1024
WHEN = datetime(2026, 12, 24, 3, 0, 0, tzinfo=UTC)

runner = CliRunner()


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    db = StateDB(tmp_path / "state" / "state.db")
    db.migrate()
    db.replace(yaml.safe_load(RULES), actor="test", source="test")
    return db


@pytest.fixture
def backups(tmp_path: Path) -> Path:
    directory = tmp_path / "backups"
    directory.mkdir()
    return directory


def _fingerprint(db: StateDB) -> tuple[int, Any, list[Any]]:
    return db.revision(), db.load_rows(), db.audit_entries()


def _tar(path: Path, members: Sequence[tuple[str, bytes | bytearray]]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _manifest(data: bytes, version: int = SCHEMA_VERSION, **changes: Any) -> bytes:
    manifest: dict[str, Any] = {
        "format": 1,
        "app_version": "test",
        "schema_version": version,
        "created": WHEN.isoformat(),
        "contents": {"sha256": hashlib.sha256(data).hexdigest()},
    }
    manifest.update(changes)
    return json.dumps(manifest).encode()


def _archive_of(path: Path, database: Path, version: int = SCHEMA_VERSION) -> Path:
    data = database.read_bytes()
    return _tar(path, [("manifest.json", _manifest(data, version)), ("state.db", data)])


def _members(path: Path) -> dict[str, bytes]:
    with tarfile.open(path, "r:gz") as tar:
        out = {}
        for m in tar.getmembers():
            f = tar.extractfile(m)
            assert f is not None
            out[m.name] = f.read()
        return out


# -- create -------------------------------------------------------------------------------------


def test_create_writes_the_two_members_mode_0600(db: StateDB, backups: Path) -> None:
    path = create_backup(db, backups, now=WHEN)
    assert path.name == "qbt-rules-backup-20261224T030000Z.tar.gz"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    members = _members(path)
    assert sorted(members) == ["manifest.json", "state.db"]
    manifest = json.loads(members["manifest.json"])
    assert manifest["format"] == 1
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["created"] == WHEN.isoformat()
    assert manifest["contents"]["rules"] == 2
    assert manifest["contents"]["refs"] == 1
    assert manifest["contents"]["revisions"] == 1
    assert manifest["contents"]["audit"] == 0
    assert manifest["contents"]["settings"] == 0
    assert manifest["contents"]["sha256"] == hashlib.sha256(members["state.db"]).hexdigest()
    # Nothing left beside it: no scratch directory, no partial file
    assert [p.name for p in backups.iterdir()] == [path.name]


def test_create_is_an_online_copy_with_the_live_rows(db: StateDB, tmp_path: Path) -> None:
    path = create_backup(db, tmp_path / "x.tar.gz")
    copy = tmp_path / "copy.db"
    copy.write_bytes(_members(path)["state.db"])
    assert StateDB(copy).load() == db.load()
    # A self-contained file: rollback journal mode, not WAL
    with closing(sqlite3.connect(copy)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_create_never_overwrites(db: StateDB, tmp_path: Path) -> None:
    target = tmp_path / "x.tar.gz"
    target.write_bytes(b"keep me")
    with pytest.raises(BackupError, match="already exists"):
        create_backup(db, target)
    assert target.read_bytes() == b"keep me"


def test_create_without_a_database_fails(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="no state database"):
        create_backup(StateDB(tmp_path / "missing.db"), tmp_path)


# -- round trip ---------------------------------------------------------------------------------


def test_create_then_restore_round_trips(db: StateDB, backups: Path) -> None:
    archive = create_backup(db, backups, now=WHEN)
    saved = db.load()
    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    assert db.load() != saved

    with checked_archive(archive, max_bytes=LIMIT) as checked:
        done = restore_backup(
            db, checked, scope="rules", actor="cli", backup_dir=backups, source_name=archive.name
        )
    assert db.load() == saved
    # Revisions are kept and one is added, so the running server's hot reload sees it
    assert done.revision == 3 == db.revision()
    assert db.revisions()[0]["source"] == "restore"
    assert db.revision_snapshot(3) == saved
    # The pre-restore archive holds what was replaced, mode 0600
    assert done.pre_restore.name.startswith("qbt-rules-pre-restore-")
    assert stat.S_IMODE(done.pre_restore.stat().st_mode) == 0o600
    with checked_archive(done.pre_restore, max_bytes=LIMIT) as before:
        assert before.ruleset == yaml.safe_load(OTHER)
    # And the audit entry
    (entry,) = db.audit_entries()
    assert entry["action"] == "backup.restore"
    assert entry["actor"] == "cli"
    assert entry["target"] == archive.name
    assert entry["detail"]["scope"] == "rules"
    assert entry["detail"]["pre_restore"] == done.pre_restore.name
    assert entry["detail"]["revision"] == 3


def test_scope_rules_keeps_the_audit_log_and_all_replaces_it(
    db: StateDB, backups: Path, tmp_path: Path
) -> None:
    with closing(sqlite3.connect(db.path, isolation_level=None)) as conn:
        insert_audit(conn, "alice", "settings.set", "logging.level", {"old": "INFO"})
    archive = create_backup(db, backups, now=WHEN)
    with closing(sqlite3.connect(db.path, isolation_level=None)) as conn:
        insert_audit(conn, "bob", "settings.set", "logging.level", {"old": "DEBUG"})

    with checked_archive(archive, max_bytes=LIMIT) as checked:
        restore_backup(db, checked, scope="rules", actor="cli", backup_dir=backups, source_name="a")
    assert [e["actor"] for e in db.audit_entries()] == ["cli", "bob", "alice"]

    with checked_archive(archive, max_bytes=LIMIT) as checked:
        done = restore_backup(
            db, checked, scope="all", actor="cli", backup_dir=backups, source_name="a"
        )
    # The archive's audit log, then this restore's entry
    assert [e["actor"] for e in db.audit_entries()] == ["cli", "alice"]
    assert "audit_log" in done.tables


def test_restore_into_a_new_install(db: StateDB, backups: Path, tmp_path: Path) -> None:
    archive = create_backup(db, backups, now=WHEN)
    fresh = StateDB(tmp_path / "fresh" / "state.db")
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        restore_backup(
            fresh, checked, scope="all", actor="cli", backup_dir=backups, source_name="a"
        )
    assert fresh.load() == db.load()


def test_an_older_schema_is_migrated(db: StateDB, backups: Path, tmp_path: Path) -> None:
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old, isolation_level=None)) as conn:
        for statement in MIGRATIONS[0]:
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
    StateDB(old).replace(yaml.safe_load(OTHER), actor="old", source="test")
    archive = _archive_of(tmp_path / "old.tar.gz", old, version=1)
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        assert checked.migrated_from == 1
        restore_backup(db, checked, scope="all", actor="cli", backup_dir=backups, source_name="o")
    assert db.load() == yaml.safe_load(OTHER)


# -- refused, nothing changed --------------------------------------------------------------------


def _refused(db: StateDB, archive: Path, match: str, limit: int = LIMIT) -> None:
    before = _fingerprint(db)
    with pytest.raises(BackupError, match=match), checked_archive(archive, max_bytes=limit):
        pass
    assert _fingerprint(db) == before


def test_a_corrupt_database_member_is_refused(db: StateDB, backups: Path, tmp_path: Path) -> None:
    members = _members(create_backup(db, backups))
    data = bytearray(members["state.db"])
    data[200] ^= 0xFF
    archive = _tar(
        tmp_path / "bad.tar.gz", [("manifest.json", members["manifest.json"]), ("state.db", data)]
    )
    _refused(db, archive, "does not match the manifest's sha256")


def test_garbage_with_a_matching_checksum_is_refused(db: StateDB, tmp_path: Path) -> None:
    data = b"not a database" * 100
    archive = _tar(tmp_path / "g.tar.gz", [("manifest.json", _manifest(data)), ("state.db", data)])
    _refused(db, archive, "not a usable database")


@pytest.mark.parametrize("content", [b"", b"plain text", gzip.compress(b"not a tar file" * 50)])
def test_not_an_archive_is_refused(db: StateDB, tmp_path: Path, content: bytes) -> None:
    archive = tmp_path / "x.tar.gz"
    archive.write_bytes(content)
    _refused(db, archive, "not restorable")


def test_a_truncated_archive_is_refused(db: StateDB, backups: Path, tmp_path: Path) -> None:
    data = create_backup(db, backups).read_bytes()
    archive = tmp_path / "cut.tar.gz"
    archive.write_bytes(data[: len(data) // 2])
    _refused(db, archive, "not restorable")


def test_a_newer_schema_is_refused(db: StateDB, tmp_path: Path) -> None:
    newer = tmp_path / "newer.db"
    newer.write_bytes(db.path.read_bytes())
    with closing(sqlite3.connect(newer)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    archive = _archive_of(tmp_path / "n.tar.gz", newer, version=SCHEMA_VERSION + 1)
    _refused(db, archive, "newer than this qbt-rules knows")


def test_a_schema_version_that_disagrees_with_the_manifest_is_refused(
    db: StateDB, tmp_path: Path
) -> None:
    archive = _archive_of(tmp_path / "n.tar.gz", db.path, version=1)
    _refused(db, archive, "the manifest says 1")


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TRIGGER t AFTER INSERT ON rules BEGIN DELETE FROM refs; END",
        "CREATE TABLE extra (x)",
        "CREATE VIEW v AS SELECT 1",
    ],
)
def test_an_unexpected_schema_is_refused(db: StateDB, tmp_path: Path, statement: str) -> None:
    hostile = tmp_path / "hostile.db"
    hostile.write_bytes(db.path.read_bytes())
    with closing(sqlite3.connect(hostile)) as conn:
        conn.execute(statement)
        conn.commit()
    _refused(db, _archive_of(tmp_path / "h.tar.gz", hostile), "does not have the schema")


def test_rules_that_would_not_load_are_refused(db: StateDB, tmp_path: Path) -> None:
    broken = tmp_path / "broken.db"
    broken.write_bytes(db.path.read_bytes())
    with closing(sqlite3.connect(broken)) as conn:
        conn.execute('UPDATE rules SET body = \'{"actions": "nope"}\'')
        conn.commit()
    _refused(db, _archive_of(tmp_path / "b.tar.gz", broken), "would not load")


def test_rows_that_are_not_json_are_refused(db: StateDB, tmp_path: Path) -> None:
    broken = tmp_path / "broken.db"
    broken.write_bytes(db.path.read_bytes())
    with closing(sqlite3.connect(broken)) as conn:
        conn.execute("UPDATE rules SET body = 'not json'")
        conn.commit()
    _refused(db, _archive_of(tmp_path / "b.tar.gz", broken), "not valid JSON")


@pytest.mark.parametrize(
    ("manifest", "match"),
    [
        (b"not json", "not JSON"),
        (b"[]", "not an object"),
        (json.dumps({"format": 2}).encode(), "format 2"),
        (json.dumps({"format": True}).encode(), "format True"),
        (json.dumps({"format": 1, "schema_version": "1"}).encode(), "schema_version"),
        (
            json.dumps({"format": 1, "schema_version": 1, "contents": {"sha256": "x"}}).encode(),
            "sha256",
        ),
    ],
)
def test_a_bad_manifest_is_refused(
    db: StateDB, tmp_path: Path, manifest: bytes, match: str
) -> None:
    data = db.path.read_bytes()
    archive = _tar(tmp_path / "m.tar.gz", [("manifest.json", manifest), ("state.db", data)])
    _refused(db, archive, match)


@pytest.mark.parametrize(
    ("names", "match"),
    [
        (["manifest.json"], "no state.db"),
        (["state.db"], "no manifest.json"),
        (["manifest.json", "state.db", "extra"], "unexpected member 'extra'"),
        (["../../evil", "state.db"], "unexpected member"),
        (["/etc/evil", "state.db"], "unexpected member"),
        (["manifest.json", "manifest.json", "state.db"], "manifest.json twice"),
    ],
)
def test_only_the_two_known_members_are_read(
    db: StateDB, tmp_path: Path, names: list[str], match: str
) -> None:
    data = db.path.read_bytes()
    content = {"manifest.json": _manifest(data), "state.db": data}
    archive = _tar(tmp_path / "x.tar.gz", [(n, content.get(n, b"x")) for n in names])
    _refused(db, archive, match)
    assert not (tmp_path.parent / "evil").exists()


def test_a_link_member_is_refused(db: StateDB, tmp_path: Path) -> None:
    archive = tmp_path / "link.tar.gz"
    data = db.path.read_bytes()
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(_manifest(data))
        tar.addfile(info, io.BytesIO(_manifest(data)))
        link = tarfile.TarInfo("state.db")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
    _refused(db, archive, "not a regular file")


def test_an_archive_over_the_upload_cap_is_refused(
    db: StateDB, backups: Path, tmp_path: Path
) -> None:
    archive = create_backup(db, backups)
    _refused(db, archive, "over the 0 MB limit", limit=archive.stat().st_size - 1)


def test_a_member_over_the_decompressed_cap_is_refused(
    db: StateDB, backups: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = create_backup(db, backups)
    monkeypatch.setattr(backup, "MAX_MEMBER_BYTES", 4096)
    _refused(db, archive, "larger than")


def test_a_gzip_bomb_stops_at_the_cap(tmp_path: Path) -> None:
    # Whatever the tar headers claim, the decompressed stream itself is capped
    bomb = tmp_path / "bomb.gz"
    bomb.write_bytes(gzip.compress(b"\0" * (8 << 20)))
    with bomb.open("rb") as raw, gzip.GzipFile(fileobj=raw) as unzipped:
        reader = io.BufferedReader(backup._CappedReader(unzipped, 1 << 20))
        with pytest.raises(backup._Refused, match="decompressed-size limit"):
            while reader.read(64 * 1024):
                pass


def test_all_zero_content_is_refused(db: StateDB, tmp_path: Path) -> None:
    archive = tmp_path / "zeros.tar.gz"
    archive.write_bytes(gzip.compress(b"\0" * (1 << 20)))
    _refused(db, archive, "no manifest.json")


def test_an_oversized_pax_header_is_refused(db: StateDB, tmp_path: Path) -> None:
    archive = tmp_path / "pax.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("manifest.json")
        info.pax_headers = {"comment": "x" * (200 * 1024)}
        info.size = 2
        tar.addfile(info, io.BytesIO(b"{}"))
    _refused(db, archive, "oversized tar header")


def test_a_failed_restore_rolls_back_and_keeps_the_rows(
    db: StateDB, backups: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = create_backup(db, backups, now=WHEN)
    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    before = _fingerprint(db)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(backup, "insert_audit", boom)
    with checked_archive(archive, max_bytes=LIMIT) as checked, pytest.raises(BackupError):
        restore_backup(db, checked, scope="rules", actor="cli", backup_dir=backups, source_name="a")
    assert _fingerprint(db) == before


def test_a_failed_pre_restore_archive_changes_nothing(
    db: StateDB, backups: Path, tmp_path: Path
) -> None:
    archive = create_backup(db, backups, now=WHEN)
    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    before = _fingerprint(db)
    blocked = tmp_path / "file-not-dir"
    blocked.write_text("x")
    with (
        checked_archive(archive, max_bytes=LIMIT) as checked,
        pytest.raises(BackupError, match="nothing changed"),
    ):
        restore_backup(db, checked, scope="rules", actor="cli", backup_dir=blocked, source_name="a")
    assert _fingerprint(db) == before


def test_an_unknown_scope_is_refused(db: StateDB, backups: Path) -> None:
    archive = create_backup(db, backups)
    with checked_archive(archive, max_bytes=LIMIT) as checked, pytest.raises(BackupError):
        restore_backup(db, checked, scope="queue", actor="cli", backup_dir=backups, source_name="a")


# -- preview ------------------------------------------------------------------------------------


def test_preview_counts_and_diff(db: StateDB, backups: Path) -> None:
    archive = create_backup(db, backups)
    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        found = preview(db, checked, "rules")
    assert found["current"]["counts"]["rules"] == 1
    assert found["archive"]["counts"]["rules"] == 2
    assert found["diff"]["rules"]["added"] == ["stop-all", "tag-hd"]
    assert found["diff"]["rules"]["removed"] == ["other"]
    assert found["diff"]["refs"]["added"] == ["conditions.hd"]


def test_diff_sees_changes_and_order() -> None:
    a = {"rules": [{"id": "x", "actions": [1]}, {"id": "y"}]}
    b = {"rules": [{"id": "y"}, {"id": "x", "actions": [2]}], "instances": {}}
    found = diff_rulesets(a, b)
    assert found["rules"]["changed"] == ["x"]
    assert found["rules"]["reordered"] is True
    assert found["other"]["added"] == ["instances"]


# -- pruning and the schedule --------------------------------------------------------------------


def test_prune_keeps_the_newest_and_never_touches_anything_else(backups: Path) -> None:
    names = [f"qbt-rules-backup-2026120{d}T030000Z.tar.gz" for d in range(1, 6)]
    for name in names:
        (backups / name).write_bytes(b"x")
    keep = {
        "qbt-rules-pre-restore-20261101T000000Z.tar.gz",
        "qbt-rules-backup-manual.tar.gz",
        "notes.txt",
    }
    for name in keep:
        (backups / name).write_bytes(b"x")
    (backups / "qbt-rules-backup-20260101T000000Z.tar.gz").symlink_to(backups / "notes.txt")
    removed = prune(backups, 2)
    assert sorted(p.name for p in removed) == names[:3]
    left = {p.name for p in backups.iterdir()}
    assert left == {*names[3:], *keep, "qbt-rules-backup-20260101T000000Z.tar.gz"}


def test_the_pre_restore_archive_survives_pruning(db: StateDB, backups: Path) -> None:
    archive = create_backup(db, backups, now=WHEN)
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        done = restore_backup(
            db, checked, scope="rules", actor="cli", backup_dir=backups, source_name="a"
        )
    for day in range(1, 4):
        create_backup(db, backups, now=WHEN.replace(day=day))
    prune(backups, 1)
    assert done.pre_restore.exists()
    assert [e.kind for e in list_archives(backups)] == ["backup", "pre-restore"]


def test_scheduled_backup_writes_and_prunes(db: StateDB, tmp_path: Path) -> None:
    directory = tmp_path / "new" / "backups"
    (tmp_path / "new").mkdir()
    for day in range(1, 4):
        create_backup(db, tmp_path / "new", now=WHEN.replace(day=day))
    scheduled_backup(db, directory, keep=1)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert len(list_archives(directory)) == 1
    # Pruning stays inside backup.path: the archives beside it are not its own
    assert len(list_archives(tmp_path / "new")) == 3
    for day in range(1, 4):
        create_backup(db, directory, now=WHEN.replace(year=2025, day=day))
    prune(directory, 2)
    assert len(list_archives(directory)) == 2


def test_the_scheduler_runs_the_backup_task() -> None:
    import threading
    from unittest.mock import MagicMock

    from qbt_rules.scheduler import Scheduler, Task

    ran: list[int] = []
    stop = threading.Event()

    def task() -> None:
        ran.append(1)
        stop.set()  # one fire is enough

    scheduler = Scheduler(
        queue=MagicMock(), entries=[], poll_interval=0.01, tasks=[Task("b", "* * * * *", task)]
    )
    assert scheduler.has_entries
    scheduler._tasks[0]["next_fire"] = 0  # due now
    scheduler.run(stop)
    assert ran == [1]


def test_a_failing_task_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    from unittest.mock import MagicMock

    from qbt_rules.scheduler import Scheduler, Task

    def fail() -> None:
        raise BackupError("disk full")

    scheduler = Scheduler(queue=MagicMock(), entries=[], tasks=[Task("backup", "* * * * *", fail)])
    scheduler._run_task(scheduler._tasks[0]["task"])
    assert "Scheduled task failed: backup: disk full" in caplog.text


def test_build_services_schedules_backups_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qbt_rules.api import build_services

    env = {"QBT_RULES_STATE_DIR": str(tmp_path), "QBT_RULES_BACKUP_ENABLED": "true"}
    found = build_services(load_config(tmp_path / "config.yaml", env))
    try:
        assert found.scheduler is not None and found.scheduler.has_entries
        names = [t["task"].name for t in found.scheduler._tasks]  # type: ignore[attr-defined]  # the real Scheduler
        assert names == ["backup", "audit-prune"]
    finally:
        if found.close:
            found.close()
    off = build_services(
        load_config(tmp_path / "config.yaml", {"QBT_RULES_STATE_DIR": str(tmp_path)})
    )
    try:
        assert off.scheduler is not None
        # The audit log's pruning (audit.cleanup_after) is the one task left
        names = [t["task"].name for t in off.scheduler._tasks]  # type: ignore[attr-defined]  # the real Scheduler
        assert names == ["audit-prune"]
    finally:
        if off.close:
            off.close()


# -- settings -----------------------------------------------------------------------------------


def test_backup_settings_defaults_and_paths(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "config.yaml", {"QBT_RULES_STATE_DIR": str(tmp_path)})
    assert cfg.backup_enabled is False
    assert cfg.backup_path == tmp_path / "backups"
    assert cfg.backup_keep == 7
    assert cfg.backup_schedule == "0 3 * * *"
    assert cfg.backup_max_upload_mb == 64
    cfg = load_config(
        tmp_path / "config.yaml",
        {
            "QBT_RULES_STATE_DIR": str(tmp_path),
            "QBT_RULES_BACKUP_PATH": "elsewhere",
            "QBT_RULES_BACKUP_KEEP": "3",
            "QBT_RULES_BACKUP_SCHEDULE": "*/5 * * * *",
            "QBT_RULES_BACKUP_MAX_UPLOAD_MB": "8",
        },
    )
    assert cfg.backup_path == tmp_path / "elsewhere"
    assert (cfg.backup_keep, cfg.backup_schedule, cfg.backup_max_upload_mb) == (3, "*/5 * * * *", 8)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QBT_RULES_BACKUP_KEEP", "0"),
        ("QBT_RULES_BACKUP_SCHEDULE", "every day"),
        ("QBT_RULES_BACKUP_MAX_UPLOAD_MB", "0"),
        ("QBT_RULES_BACKUP_PATH", "/config/backups"),
    ],
)
def test_bad_backup_settings_are_refused(tmp_path: Path, name: str, value: str) -> None:
    from qbt_rules.config import ConfigError

    with pytest.raises(ConfigError):
        load_config(tmp_path / "config.yaml", {"QBT_RULES_STATE_DIR": str(tmp_path), name: value})


# -- the CLI ------------------------------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: StateDB) -> Path:
    monkeypatch.setenv("QBT_RULES_STATE_DIR", str(db.path.parent))
    monkeypatch.setenv("QBT_RULES_CONFIG", str(tmp_path / "config.yaml"))
    return db.path.parent


def test_cli_create_list_verify_restore(cli_env: Path, db: StateDB) -> None:
    result = runner.invoke(app, ["backup", "create"])
    assert result.exit_code == 0, result.output
    (archive,) = (cli_env / "backups").iterdir()
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600

    result = runner.invoke(app, ["backup", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert [e["name"] for e in json.loads(result.stdout)] == [archive.name]

    result = runner.invoke(app, ["backup", "verify", str(archive)])
    assert result.exit_code == 0, result.output
    assert "2 rule(s)" in result.stdout

    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    result = runner.invoke(app, ["backup", "restore", str(archive), "--yes"])
    assert result.exit_code == 0, result.output
    assert "rules added: stop-all, tag-hd" in result.stdout
    assert "revision 3" in result.stdout
    assert [r["id"] for r in db.load()["rules"]] == ["tag-hd", "stop-all"]
    kinds = sorted(e.kind for e in list_archives(cli_env / "backups"))
    assert kinds == ["backup", "pre-restore"]


def test_cli_restore_declined_changes_nothing(cli_env: Path, db: StateDB) -> None:
    archive = create_backup(db, cli_env)
    db.replace(yaml.safe_load(OTHER), actor="test", source="test")
    before = _fingerprint(db)
    result = runner.invoke(app, ["backup", "restore", str(archive)], input="n\n")
    assert result.exit_code == 1
    assert "nothing changed" in result.output
    assert _fingerprint(db) == before
    assert not list_archives(cli_env / "backups")


@pytest.mark.parametrize("command", ["verify", "restore"])
def test_cli_a_bad_archive_is_one_line_and_exit_2(
    cli_env: Path, db: StateDB, tmp_path: Path, command: str
) -> None:
    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(b"garbage")
    before = _fingerprint(db)
    result = runner.invoke(
        app, ["backup", command, str(bad), "--yes"][: 3 + (command == "restore")]
    )
    assert result.exit_code == 2
    assert len(result.output.strip().splitlines()) == 1
    assert result.output.startswith("error: ")
    assert _fingerprint(db) == before


def test_cli_create_into_a_file_and_list_empty(cli_env: Path, tmp_path: Path) -> None:
    result = runner.invoke(app, ["backup", "list"])
    assert result.exit_code == 0
    assert "No backup archives" in result.stdout
    target = tmp_path / "mine.tar.gz"
    result = runner.invoke(app, ["backup", "create", str(target)])
    assert result.exit_code == 0, result.output
    assert target.is_file()
    result = runner.invoke(app, ["backup", "create", str(target)])
    assert result.exit_code == 2
    assert "already exists" in result.output


def test_cli_create_prunes_backup_path(cli_env: Path) -> None:
    directory = cli_env / "backups"
    directory.mkdir()
    for day in range(1, 9):
        (directory / f"qbt-rules-backup-2020010{day}T000000Z.tar.gz").write_bytes(b"x")
    result = runner.invoke(app, ["backup", "create"])
    assert result.exit_code == 0, result.output
    assert len(list_archives(directory)) == 7


def test_a_damaged_page_with_a_matching_checksum_is_refused(db: StateDB, tmp_path: Path) -> None:
    # The checksum can't catch damage done before it was computed: integrity_check does
    damaged = tmp_path / "damaged.db"
    db.backup_to(damaged)
    with closing(sqlite3.connect(damaged)) as conn:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        (root,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'rules'").fetchone()
    data = bytearray(damaged.read_bytes())
    offset = (root - 1) * page_size
    data[offset + 3 : offset + 5] = b"\xff\xff"  # the page's cell count
    damaged.write_bytes(bytes(data))
    archive = _archive_of(tmp_path / "d.tar.gz", damaged)
    _refused(db, archive, "integrity_check|not a usable database")


def test_scope_all_restores_the_daily_rollup(db: StateDB, backups: Path) -> None:
    db.record_job(day="2026-12-23", context="nightly", failed=False, seconds=1.0, result=None)
    archive = create_backup(db, backups, now=WHEN)
    db.record_job(day="2026-12-24", context="nightly", failed=False, seconds=1.0, result=None)
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        restore_backup(db, checked, scope="rules", actor="cli", backup_dir=backups, source_name="a")
    assert len(db.daily_stats("2026-12-01", "2026-12-31")) == 2
    with checked_archive(archive, max_bytes=LIMIT) as checked:
        done = restore_backup(
            db, checked, scope="all", actor="cli", backup_dir=backups, source_name="a"
        )
    assert [r["day"] for r in db.daily_stats("2026-12-01", "2026-12-31")] == ["2026-12-23"]
    assert {"daily_rollup", "daily_rule_rollup"} <= set(done.tables)


def test_a_name_that_is_not_a_real_time_is_skipped_not_fatal(db: StateDB, backups: Path) -> None:
    fake = backups / "qbt-rules-backup-20261399T999999Z.tar.gz"
    fake.write_bytes(b"x")
    (backups / "qbt-rules-backup-٢٢0101T000000Z.tar.gz").write_bytes(b"x")
    create_backup(db, backups, now=WHEN)
    assert [e.path.name for e in list_archives(backups)] == [
        "qbt-rules-backup-20261224T030000Z.tar.gz"
    ]
    prune(backups, 1)
    assert fake.exists()


def test_a_deeply_nested_manifest_is_refused(db: StateDB, tmp_path: Path) -> None:
    data = db.path.read_bytes()
    archive = _tar(
        tmp_path / "deep.tar.gz", [("manifest.json", b"[" * 200_000), ("state.db", data)]
    )
    _refused(db, archive, "not JSON")


def test_a_chain_of_pax_headers_is_refused(db: StateDB, tmp_path: Path) -> None:
    # Each extended header is small, but tarfile recurses once per header
    header = tarfile.TarInfo("x")
    header.type = tarfile.XHDTYPE
    record = b"10 a=bcde\n"
    header.size = len(record)
    block = header.tobuf(format=tarfile.USTAR_FORMAT) + record.ljust(512, b"\0")
    raw = block * 5000 + b"\0" * 1024
    archive = tmp_path / "chain.tar.gz"
    archive.write_bytes(gzip.compress(raw))
    _refused(db, archive, "not restorable")


@pytest.mark.parametrize("pax", [False, True])
def test_a_sparse_member_is_refused_before_its_map_is_read(
    db: StateDB, tmp_path: Path, pax: bool
) -> None:
    archive = tmp_path / "sparse.tar.gz"
    if pax:
        info = tarfile.TarInfo("state.db")
        info.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
        info.size = 512
        with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(info, io.BytesIO(b"9" * 512))
    else:
        info = tarfile.TarInfo("state.db")
        info.type = tarfile.GNUTYPE_SPARSE
        info.size = 0
        raw = info.tobuf(format=tarfile.GNU_FORMAT) + b"\0" * 1024
        archive.write_bytes(gzip.compress(raw))
    _refused(db, archive, "sparse member|not restorable")


def test_no_scratch_directory_is_one_line(db: StateDB, backups: Path, tmp_path: Path) -> None:
    archive = create_backup(db, backups)
    missing = tmp_path / "missing"
    with (
        pytest.raises(BackupError, match="cannot make a scratch directory"),
        checked_archive(archive, max_bytes=LIMIT, workdir=missing),
    ):
        pass


def test_cli_list_of_an_unreadable_directory_is_exit_2(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(directory: Path) -> list[Any]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(backup, "list_archives", denied)
    result = runner.invoke(app, ["backup", "list"])
    assert result.exit_code == 2
    assert "Permission denied" in result.output
