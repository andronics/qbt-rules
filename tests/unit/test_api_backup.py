"""The backup routes (records 0011, 0012): download, restore with preview then confirm, the
upload cap, the audit rows; and the audit log's pruning (audit.cleanup_after)."""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qbt_rules import api
from qbt_rules.config import load_config
from qbt_rules.state import SCHEDULE_IMPORT_ACTION, StateDB
from tests.unit.fake_idp import FakeIdP, sign_in
from tests.unit.test_api_routes import API_KEY, KEY
from tests.unit.test_api_routes import queue as queue
from tests.unit.test_roles import Make, archive_bytes, csrf
from tests.unit.test_roles import client as client
from tests.unit.test_roles import db as db
from tests.unit.test_roles import idp as idp
from tests.unit.test_roles import make as make
from tests.unit.test_roles import state_dir as state_dir

OTHER = "rules:\n  - id: other\n    conditions: []\n    actions: [{type: stop}]\n"
GZIP = {"Content-Type": "application/gzip"}


def _audit(db: StateDB) -> list[dict[str, Any]]:
    return list(reversed(db.audit_entries(limit=200)))


def _rule_ids(client: TestClient) -> list[str]:
    return [r["id"] for r in client.get("/api/rules", headers=KEY).json()["rules"]]


def _replace_rules(client: TestClient, text: str) -> None:
    etag = client.get("/api/rules/source", headers=KEY).headers["ETag"]
    response = client.put(
        "/api/rules/source", json={"content": text}, headers={**KEY, "If-Match": etag}
    )
    assert response.status_code == 200, response.text


# -- download -----------------------------------------------------------------------------------


def test_download_is_a_verifiable_archive(client: TestClient, db: StateDB, tmp_path: Path) -> None:
    response = client.post("/api/backup", headers=KEY)
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/gzip"
    assert response.headers["Cache-Control"] == "no-store"
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith('attachment; filename="qbt-rules-backup-')
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as tar:
        assert tar.getnames() == ["manifest.json", "state.db"]
        manifest = json.loads(tar.extractfile("manifest.json").read())  # type: ignore[union-attr]  # a regular member
    assert manifest["contents"]["rules"] == 1
    (entry,) = [e for e in _audit(db) if e["action"] == "backup.download"]
    assert entry["detail"]["archive"] in disposition
    assert len(entry["detail"]["sha256"]) == 64


def test_download_leaves_nothing_behind(client: TestClient, state_dir: Path) -> None:
    before = sorted(p.name for p in state_dir.iterdir())
    client.post("/api/backup", headers=KEY)
    assert sorted(p.name for p in state_dir.iterdir()) == before
    assert not (state_dir / "backups").exists()  # not backup.path: never pruned, never kept


def test_download_without_a_state_database_is_503(make: Make) -> None:
    client = make()
    app: Any = client.app
    app.state.services.rules = None
    assert client.post("/api/backup", headers=KEY).status_code == 503


# -- restore ------------------------------------------------------------------------------------


@pytest.fixture
def archive(client: TestClient) -> Iterator[bytes]:
    """An archive of today's rules; the test then changes them, so a restore has work to do."""
    body = archive_bytes(client)
    _replace_rules(client, OTHER)
    yield body


def _preview(client: TestClient, body: bytes, **params: str) -> Any:
    return client.post(
        "/api/backup/restore",
        params={"preview": "1", **params},
        content=body,
        headers={**KEY, **GZIP},
    )


def test_preview_shows_the_change_and_changes_nothing(
    client: TestClient, db: StateDB, archive: bytes, state_dir: Path
) -> None:
    response = _preview(client, archive)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["scope"] == "rules"
    assert data["diff"]["rules"]["added"] == ["first"]
    assert data["diff"]["rules"]["removed"] == ["other"]
    assert data["archive"]["counts"]["rules"] == 1
    assert len(data["sha256"]) == 64
    assert _rule_ids(client) == ["other"]
    assert not (state_dir / "backups").exists()  # no pre-restore archive for a preview


def test_restore_needs_the_previews_sha256(client: TestClient, archive: bytes) -> None:
    response = client.post("/api/backup/restore", content=archive, headers={**KEY, **GZIP})
    assert response.status_code == 428
    assert "preview=1" in response.json()["message"]
    response = client.post(
        "/api/backup/restore", params={"confirm": "0" * 64}, content=archive, headers=KEY
    )
    assert response.status_code == 412
    assert _rule_ids(client) == ["other"]


def test_confirm_restores_takes_the_pre_restore_archive_and_audits(
    client: TestClient, db: StateDB, archive: bytes, state_dir: Path
) -> None:
    sha = _preview(client, archive).json()["sha256"]
    response = client.post(
        "/api/backup/restore", params={"confirm": sha}, content=archive, headers={**KEY, **GZIP}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["restored"] is True
    assert data["pre_restore"].startswith("qbt-rules-pre-restore-")
    assert (state_dir / "backups" / data["pre_restore"]).is_file()
    assert _rule_ids(client) == ["first"]
    actions = [(e["action"], e["target"]) for e in _audit(db)]
    assert ("backup.restore", f"upload sha256:{sha}") in actions
    assert actions[-1] == ("http.write", "POST /api/backup/restore")
    assert _audit(db)[-1]["detail"]["status"] == 200


def test_a_restore_keeps_the_admins_session(
    client: TestClient, idp: FakeIdP, archive: bytes
) -> None:
    sign_in(client, idp, ["qbtr-admin"])
    headers = {"X-CSRF-Token": csrf(client), **GZIP}
    sha = client.post(
        "/api/backup/restore?preview=1&scope=all", content=archive, headers=headers
    ).json()["sha256"]
    response = client.post(
        "/api/backup/restore",
        params={"confirm": sha, "scope": "all"},
        content=archive,
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert "audit_log" in response.json()["tables"]
    assert client.get("/api/me").json()["role"] == "admin"


def test_a_bad_archive_is_422_and_changes_nothing(client: TestClient) -> None:
    for body in (b"not an archive", b"\x1f\x8b" + b"\0" * 64):
        response = _preview(client, body)
        assert response.status_code == 422, response.text
        message = response.json()["message"]
        assert message.startswith("the archive: not restorable")
        assert "upload.tar.gz" not in message and "/" not in message.split(":")[0]
    assert client.post("/api/backup/restore?preview=1", headers=KEY).status_code == 400


def test_a_restore_of_another_scope_is_refused(client: TestClient, archive: bytes) -> None:
    assert _preview(client, archive, scope="everything").status_code == 400


@pytest.fixture
def small(make: Make) -> TestClient:
    return make({"QBT_RULES_BACKUP_MAX_UPLOAD_MB": "1"})


def test_the_upload_is_capped_by_backup_max_upload_mb(small: TestClient) -> None:
    big = b"x" * (1024 * 1024 + 1)
    response = _preview(small, big)  # with Content-Length
    assert response.status_code == 413
    assert "backup.max_upload_mb" in response.json()["message"]

    def chunks() -> Iterator[bytes]:
        for _ in range(3):
            yield b"x" * (512 * 1024)

    response = small.post(
        "/api/backup/restore?preview=1", content=chunks(), headers={**KEY, **GZIP}
    )
    assert response.status_code == 413


def test_other_routes_keep_the_2_mb_cap(client: TestClient) -> None:
    body = b"x" * (api.MAX_REQUEST_BYTES + 1)
    response = client.post("/api/rules/validate", content=body, headers=KEY)
    assert response.status_code == 413


def test_an_archive_over_2_mb_is_accepted_by_the_restore_route(client: TestClient) -> None:
    # Past the JSON routes' 2 MB, under backup.max_upload_mb: the archive's own checks decide
    body = b"\x1f\x8b" + b"\0" * (api.MAX_REQUEST_BYTES + 10)
    assert _preview(client, body).status_code == 422


def test_anonymous_and_below_admin_are_refused_before_the_body_is_read(
    client: TestClient, idp: FakeIdP, archive: bytes
) -> None:
    assert client.post("/api/backup/restore?preview=1", content=archive).status_code == 401
    sign_in(client, idp, ["qbtr-editor"])
    response = client.post(
        "/api/backup/restore?preview=1",
        content=archive,
        headers={"X-CSRF-Token": csrf(client), **GZIP},
    )
    assert response.status_code == 403


def test_no_secret_in_the_backup_audit_rows(
    client: TestClient, db: StateDB, archive: bytes
) -> None:
    client.post("/api/backup", headers=KEY)
    sha = _preview(client, archive).json()["sha256"]
    client.post("/api/backup/restore", params={"confirm": sha}, content=archive, headers=KEY)
    assert API_KEY not in json.dumps(_audit(db))


# -- pruning the audit log ----------------------------------------------------------------------


def _add_aged(db: StateDB, action: str, days: int) -> None:
    import sqlite3

    when = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute(
            "INSERT INTO audit_log (created_at, actor, action, target, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            (when, "someone", action, None, None),
        )


def test_prune_audit_deletes_old_entries_but_the_schedule_import_marker(db: StateDB) -> None:
    _add_aged(db, "http.write", 400)
    _add_aged(db, SCHEDULE_IMPORT_ACTION, 400)
    _add_aged(db, "auth.login", 10)
    before = [e["action"] for e in _audit(db)]
    removed = db.prune_audit(datetime.now(UTC) - timedelta(days=365))
    assert removed == 1
    after = [e["action"] for e in _audit(db)]
    assert "http.write" not in after
    assert SCHEDULE_IMPORT_ACTION in after and "auth.login" in after
    assert after[-1] == "audit.prune"
    assert len(after) == len(before)  # one went, the prune's own entry came
    assert _audit(db)[-1]["detail"]["removed"] == 1
    assert db.prune_audit(datetime.now(UTC) - timedelta(days=365)) == 0  # nothing: no entry


def test_audit_cleanup_after_defaults_to_a_year_and_0_keeps_all(tmp_path: Path) -> None:
    assert load_config(tmp_path / "x.yaml", {}).audit_cleanup_after == 365 * 86400
    env = {"QBT_RULES_AUDIT_CLEANUP_AFTER": "0"}
    assert load_config(tmp_path / "x.yaml", env).audit_cleanup_after is None
    env = {"QBT_RULES_AUDIT_CLEANUP_AFTER": "90d"}
    assert load_config(tmp_path / "x.yaml", env).audit_cleanup_after == 90 * 86400


def test_the_server_prunes_at_start_and_schedules_it(tmp_path: Path) -> None:
    from qbt_rules.state import open_state

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "rules.yml").write_text(OTHER)
    db = open_state(state_dir / "state.db", state_dir / "rules.yml")
    _add_aged(db, "http.write", 30)
    env = {"QBT_RULES_STATE_DIR": str(state_dir), "QBT_RULES_AUDIT_CLEANUP_AFTER": "7d"}
    found = api.build_services(load_config(state_dir / "missing.yaml", env))
    try:
        assert "http.write" not in [e["action"] for e in _audit(db)]
        assert found.scheduler is not None
        assert "audit-prune" in [t["task"].name for t in found.scheduler._tasks]  # type: ignore[attr-defined]  # the real Scheduler
    finally:
        if found.close is not None:
            found.close()


def test_a_prune_failure_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        def prune_audit(self, older_than: datetime) -> int:
            raise OSError("disk full")

    assert api.prune_audit(Broken(), 60) == 0
    assert "Could not prune the audit log" in caplog.text


def test_confirm_needs_a_preview_on_this_server(client: TestClient, archive: bytes) -> None:
    import hashlib

    sha = hashlib.sha256(archive).hexdigest()
    response = client.post(
        "/api/backup/restore", params={"confirm": sha}, content=archive, headers=KEY
    )
    assert response.status_code == 412
    assert "not previewed" in response.json()["message"]
    assert _rule_ids(client) == ["other"]


def test_a_preview_expires() -> None:
    from qbt_rules.api_backup import Previews

    previews = Previews(ttl=60)
    previews.add("a", "rules", now=0)
    previews.add("a", "all", now=10)
    assert previews.scopes("a", now=59) == {"rules", "all"}
    assert previews.scopes("a", now=65) == {"all"}
    assert previews.scopes("b", now=1) == set()
    previews.discard("a")
    assert previews.scopes("a", now=11) == set()


def test_a_failed_restore_hides_server_paths(
    client: TestClient, archive: bytes, state_dir: Path
) -> None:
    sha = _preview(client, archive).json()["sha256"]
    (state_dir / "backups").write_text("a file where backup.path's directory should be")
    response = client.post(
        "/api/backup/restore", params={"confirm": sha}, content=archive, headers=KEY
    )
    assert response.status_code == 500
    assert str(state_dir) not in response.text
    assert "nothing changed" in response.json()["message"]
    assert _rule_ids(client) == ["other"]


def test_leftover_scratch_directories_are_swept_at_start(tmp_path: Path) -> None:
    from qbt_rules.api_backup import SCRATCH_PREFIX, sweep_scratch

    left = tmp_path / f"{SCRATCH_PREFIX}abc"
    left.mkdir()
    (left / "upload.tar.gz").write_bytes(b"x")
    other = tmp_path / "keep-me"
    other.mkdir()
    sweep_scratch(tmp_path)
    assert not left.exists() and other.exists()


def test_a_cleanup_after_past_the_calendar_keeps_everything(db: StateDB) -> None:
    _add_aged(db, "http.write", 400)
    assert api.prune_audit(db, 10**15) == 0
    assert "http.write" in [e["action"] for e in _audit(db)]


def test_a_rules_preview_cannot_be_confirmed_as_all(
    client: TestClient, db: StateDB, archive: bytes
) -> None:
    sha = _preview(client, archive, scope="rules").json()["sha256"]
    audit_before = db.audit_entries(limit=200)
    response = client.post(
        "/api/backup/restore",
        params={"confirm": sha, "scope": "all"},
        content=archive,
        headers={**KEY, **GZIP},
    )
    assert response.status_code == 409, response.text
    assert "scope rules" in response.json()["message"]
    assert _rule_ids(client) == ["other"]
    # Nothing restored: the audit log keeps every entry it had (the refusal adds its own)
    after = {e["id"] for e in db.audit_entries(limit=200)}
    assert {e["id"] for e in audit_before} <= after
    assert "backup.restore" not in [e["action"] for e in db.audit_entries(limit=200)]


def test_a_confirm_in_the_previewed_scope_restores(client: TestClient, archive: bytes) -> None:
    sha = _preview(client, archive, scope="all").json()["sha256"]
    response = client.post(
        "/api/backup/restore",
        params={"confirm": sha, "scope": "all"},
        content=archive,
        headers={**KEY, **GZIP},
    )
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "all"


def test_a_restore_uses_its_preview_up(client: TestClient, archive: bytes) -> None:
    sha = _preview(client, archive).json()["sha256"]

    def confirm() -> int:
        response = client.post(
            "/api/backup/restore", params={"confirm": sha}, content=archive, headers={**KEY, **GZIP}
        )
        return response.status_code

    assert confirm() == 200
    # A retry of the same call (after a timeout) restores nothing a second time
    assert confirm() == 412


def test_both_scopes_previewed_can_each_be_confirmed(client: TestClient, archive: bytes) -> None:
    sha = _preview(client, archive, scope="rules").json()["sha256"]
    _preview(client, archive, scope="all")
    response = client.post(
        "/api/backup/restore",
        params={"confirm": sha, "scope": "rules"},
        content=archive,
        headers={**KEY, **GZIP},
    )
    assert response.status_code == 200, response.text
