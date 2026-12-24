"""The dashboard's sign-in session: one cookie, read by the JSON API and the dashboard alike.

Starlette's SessionMiddleware (added by api.create_app) signs and writes the cookie, and
exposes it as ``request.session`` (``scope["session"]``). Everything that reads or changes
the session goes through the helpers here, so the JSON API, the dashboard pages and the
sign-in routes agree on what "signed in" means (record 0010):

- ``log_in(session, ...)`` after the API key matched (the key form, or a ``?key=`` on a page)
  or an OIDC sign-in was verified: the session carries ``sub``, ``name`` and ``role`` from then
  on, and when it ends. The role is set here only, at sign-in.
- ``current(session, ...)`` before serving a request that has no API key: the signed-in user,
  or None when there is none, it has ended, or (a key-form sign-in) the API key has changed.
- ``csrf_token(session)`` for a page that calls the JSON API with the session cookie: the page
  sends it back as ``X-CSRF-Token`` on POST, PUT and DELETE, which ``csrf_ok`` checks. The
  forms carry it as a hidden ``csrf_token`` field, checked the same way.

The cookie is signed, not encrypted: it never holds a secret. The signing key is
``auth.session_secret``, or one generated once into ``session.key`` in the state directory
(``session_secret``), never derived from the API key.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# A new name: a 0.10.x (Flask) session cookie is simply ignored (one logout on upgrade)
SESSION_COOKIE = "qbt_rules_session"
# The cookie's own lifetime, and a key-form sign-in's (Flask's PERMANENT_SESSION_LIFETIME,
# which 0.10.x logins used); an OIDC sign-in ends sooner, at auth.session_hours
SESSION_MAX_AGE = 31 * 24 * 3600
SESSION_KEY_FILENAME = "session.key"

_USER = "user"
_CSRF = "csrf_token"
VIA_KEY = "key"
VIA_OIDC = "oidc"


@dataclass(frozen=True)
class User:
    """Who a session belongs to: ``sub`` and ``name`` from the provider, or the API key's."""

    sub: str
    name: str
    role: str
    via: str


def session_secret(configured: str, state_dir: Path) -> str:
    """The key that signs the session cookie.

    ``auth.session_secret`` when set. Otherwise the one in ``state_dir/session.key``, generated
    there (mode 0600) on the first start, so a restart keeps everyone signed in. It lives beside
    the state database, never in it, so no backup archive carries it. When the file can't be
    written, a random secret for this process only: everyone signs in again after a restart.
    """
    if configured:
        return configured
    path = state_dir / SESSION_KEY_FILENAME
    try:
        return _read_key(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"Cannot read {path} ({e.strerror}): sessions end at every restart")
        return secrets.token_hex(32)
    key = secrets.token_hex(32)
    try:
        # A first start: the state database creates state_dir later, so make it here
        state_dir.mkdir(parents=True, exist_ok=True)
        # O_EXCL: two processes starting at once never overwrite each other's key
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process made it a moment ago; it may still be writing
        for _ in range(20):
            try:
                return _read_key(path)
            except OSError:
                time.sleep(0.05)
        logger.warning(f"Cannot read {path}: sessions end at every restart")
        return key
    except OSError as e:
        logger.warning(
            f"Cannot create {path} ({e.strerror}): sessions end at every restart. Set "
            "auth.session_secret (QBT_RULES_AUTH_SESSION_SECRET_FILE) or make state_dir writable"
        )
        return key
    with os.fdopen(fd, "w", encoding="ascii") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(key + "\n")
    logger.info(f"Generated the session signing key in {path}")
    return key


def _read_key(path: Path) -> str:
    key = path.read_text(encoding="ascii").strip()
    if len(key) < 32:
        raise OSError(0, "it holds no key of at least 32 characters")
    if path.stat().st_mode & 0o077:
        logger.warning(f"{path} is readable by others: chmod 600 it")
    return key


def key_fingerprint(secret: str, api_key: str) -> str:
    """A key-form session's tie to the API key it signed in with: changing the key ends it.

    An HMAC under the signing secret, since the cookie is readable: without the secret the
    fingerprint says nothing about the key.
    """
    return hmac.new(secret.encode(), api_key.encode(), hashlib.sha256).hexdigest()[:32]


def log_in(
    session: MutableMapping[str, Any],
    user: User,
    lifetime: int,
    key_fp: str | None = None,
    now: float | None = None,
) -> None:
    """Start a session for ``user``, ending in ``lifetime`` seconds. Clears what was there, so
    a session made before sign-in (its CSRF token included) never carries over."""
    session.clear()
    session[_USER] = {
        "sub": user.sub,
        "name": user.name,
        "role": user.role,
        "via": user.via,
        "exp": int((time.time() if now is None else now) + lifetime),
        **({"key": key_fp} if key_fp else {}),
    }


def log_out(session: MutableMapping[str, Any]) -> None:
    session.clear()


def current(
    session: MutableMapping[str, Any],
    roles: tuple[str, ...],
    key_fp: str | None,
    now: float | None = None,
) -> User | None:
    """The session's user, or None: no sign-in, ended, a role not in ``roles``, or a key-form
    sign-in whose API key is not the one configured now (``key_fp``)."""
    data = session.get(_USER)
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if not isinstance(exp, int) or exp <= (time.time() if now is None else now):
        return None
    role, via = data.get("role"), data.get("via")
    if role not in roles or via not in (VIA_KEY, VIA_OIDC):
        return None
    if via == VIA_KEY:
        sent = data.get("key")
        if not (key_fp and isinstance(sent, str) and secrets.compare_digest(sent, key_fp)):
            return None
    return User(sub=str(data.get("sub")), name=str(data.get("name")), role=role, via=via)


def csrf_token(session: MutableMapping[str, Any]) -> str:
    """This session's CSRF token, created on first use."""
    token = session.get(_CSRF)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session[_CSRF] = token
    return token


def csrf_ok(session: MutableMapping[str, Any], sent: str | None) -> bool:
    """Whether ``sent`` (the X-CSRF-Token header) is this session's token."""
    expected = session.get(_CSRF)
    return bool(
        sent and isinstance(expected, str) and expected and secrets.compare_digest(sent, expected)
    )
