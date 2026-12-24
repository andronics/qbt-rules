"""The sign-in session helpers shared by the JSON API and the dashboard (record 0010)."""

from __future__ import annotations

import logging
import stat
from pathlib import Path
from typing import Any

import pytest

from qbt_rules import sessions
from qbt_rules.config import ROLES

USER = sessions.User(sub="s-1", name="Ann", role="editor", via=sessions.VIA_OIDC)


# -- the signing secret ----------------------------------------------------------------------------


def test_the_configured_secret_wins(tmp_path: Path) -> None:
    assert sessions.session_secret("from-settings" * 3, tmp_path) == "from-settings" * 3
    assert not (tmp_path / "session.key").exists()


def test_generated_once_into_session_key_mode_0600(tmp_path: Path) -> None:
    first = sessions.session_secret("", tmp_path)
    path = tmp_path / sessions.SESSION_KEY_FILENAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text().strip() == first
    assert len(first) == 64
    # A restart reads it back: everyone stays signed in
    assert sessions.session_secret("", tmp_path) == first


def test_not_derived_from_the_api_key(tmp_path: Path) -> None:
    one, two = tmp_path / "a", tmp_path / "b"
    one.mkdir()
    two.mkdir()
    assert sessions.session_secret("", one) != sessions.session_secret("", two)


def test_a_missing_state_dir_is_made_first(tmp_path: Path) -> None:
    first = sessions.session_secret("", tmp_path / "new" / "state")
    assert sessions.session_secret("", tmp_path / "new" / "state") == first


def test_an_unwritable_state_dir_gets_a_process_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "a-file"
    blocked.write_text("")
    missing = blocked / "state"
    with caplog.at_level(logging.WARNING):
        a = sessions.session_secret("", missing)
        b = sessions.session_secret("", missing)
    assert a != b and len(a) == 64
    assert "sessions end at every restart" in caplog.text
    assert a not in caplog.text


def test_a_short_key_file_is_not_used(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "session.key").write_text("short\n")
    with caplog.at_level(logging.WARNING):
        secret = sessions.session_secret("", tmp_path)
    assert secret != "short" and len(secret) == 64  # noqa: S105  a generated test value
    assert "Cannot read" in caplog.text
    # The file is left for the admin to fix, never overwritten
    assert (tmp_path / "session.key").read_text() == "short\n"


def test_a_key_file_others_can_read_is_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "session.key"
    path.write_text("k" * 64)
    path.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        assert sessions.session_secret("", tmp_path) == "k" * 64
    assert "chmod 600" in caplog.text
    assert "k" * 64 not in caplog.text


# -- the session ---------------------------------------------------------------------------------


def test_log_in_and_current() -> None:
    session: dict[str, Any] = {"csrf_token": "before"}
    sessions.log_in(session, USER, 3600, now=1000)
    assert "csrf_token" not in session  # a fresh session: nothing carries over
    assert sessions.current(session, ROLES, None, now=1000) == USER
    assert sessions.current(session, ROLES, None, now=4599) == USER


def test_a_session_ends_at_its_lifetime() -> None:
    session: dict[str, Any] = {}
    sessions.log_in(session, USER, 3600, now=1000)
    assert sessions.current(session, ROLES, None, now=4600) is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        "x",
        {"sub": "s", "name": "n", "role": "root", "via": "oidc", "exp": 10**12},
        {"sub": "s", "name": "n", "role": "admin", "via": "magic", "exp": 10**12},
        {"sub": "s", "name": "n", "role": "admin", "via": "oidc", "exp": "never"},
        {"sub": "s", "name": "n", "role": "admin", "via": "oidc"},
    ],
)
def test_anything_else_is_no_session(data: Any) -> None:
    assert sessions.current({"user": data}, ROLES, None) is None


def test_the_0_11_flag_is_no_session() -> None:
    assert sessions.current({"authenticated": True}, ROLES, None) is None


def test_a_key_form_session_ends_when_the_key_changes() -> None:
    fp = sessions.key_fingerprint("secret", "key-1")
    user = sessions.User(sub="api-key", name="API key", role="admin", via=sessions.VIA_KEY)
    session: dict[str, Any] = {}
    sessions.log_in(session, user, 3600, key_fp=fp)
    assert sessions.current(session, ROLES, fp) == user
    assert sessions.current(session, ROLES, sessions.key_fingerprint("secret", "key-2")) is None
    assert sessions.current(session, ROLES, None) is None


def test_the_key_fingerprint_needs_the_secret() -> None:
    fp = sessions.key_fingerprint("secret", "key-1")
    assert "key-1" not in fp
    assert fp != sessions.key_fingerprint("other-secret", "key-1")


def test_log_out() -> None:
    session: dict[str, Any] = {}
    sessions.log_in(session, USER, 3600)
    sessions.log_out(session)
    assert session == {}


# -- CSRF ----------------------------------------------------------------------------------------


def test_csrf_token_is_created_once() -> None:
    session: dict[str, Any] = {}
    token = sessions.csrf_token(session)
    assert len(token) >= 32
    assert sessions.csrf_token(session) == token
    assert sessions.csrf_ok(session, token)


def test_csrf_check_refuses_anything_else() -> None:
    session: dict[str, Any] = {}
    token = sessions.csrf_token(session)
    assert not sessions.csrf_ok(session, None)
    assert not sessions.csrf_ok(session, "")
    assert not sessions.csrf_ok(session, token + "x")
    assert not sessions.csrf_ok({}, token)
    assert not sessions.csrf_ok({"csrf_token": 1}, "1")
