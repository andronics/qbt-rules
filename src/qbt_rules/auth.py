"""Who is asking, and may they (record 0010): roles, ``require_role``, the audit of sign-in.

Two kinds of caller. The API key (``X-API-Key`` or ``?key=``) is a service identity, the CLI,
scripts and webhooks, with the role ``auth.api_key_role``. A browser signs in, with OIDC or
(while ``auth.key_login`` is on) the key form, and its session carries ``sub``, ``name`` and
``role`` (sessions.py). The roles are fixed and ordered: viewer < operator < editor < admin.

``require_role(minimum)`` is the one dependency every authenticated route takes, JSON or page:
401 with no caller, 403 below ``minimum`` (audited), 403 for a session's write without its
``X-CSRF-Token`` as before. ``key_only`` refuses sessions (``/metrics``). ``page`` answers the
way a page does: a redirect to the sign-in form instead of a 401, and a ``?key=`` or
``X-API-Key`` that matches starts a key-form session (while ``auth.key_login`` is on).

Every write that passes is audited by ``AuditWrites`` after it is answered; sign-in, sign-out
and refusals are audited where they happen (``audit``). An entry has the actor, role, route and
time, never a key, token or secret.
"""

from __future__ import annotations

import dataclasses
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Security
from fastapi.responses import RedirectResponse
from fastapi.security import APIKeyHeader, APIKeyQuery
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from qbt_rules import sessions
from qbt_rules.config import ROLES

logger = logging.getLogger(__name__)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
API_KEY_SUB = "api-key"
API_KEY_NAME = "API key"
# The scope key AuditWrites puts its holder under; require_role fills it
_AUDIT_SCOPE = "qbt_rules.audit"

_query_key = APIKeyQuery(
    name="key", auto_error=False, description="The API key (or send X-API-Key instead)"
)
_header_key = APIKeyHeader(name="X-API-Key", auto_error=False, description="The API key")


@dataclass(frozen=True)
class Identity:
    """The caller of one request: the API key, or a signed-in session's user."""

    sub: str
    name: str
    role: str
    via: str  # "api-key", or the session's: "key" (the key form) or "oidc"

    @property
    def actor(self) -> str:
        return self.sub if self.via == sessions.VIA_OIDC else f"{API_KEY_SUB}:{self.via}"


def at_least(role: str, minimum: str) -> bool:
    return ROLES.index(role) >= ROLES.index(minimum)


class LoginRedirect(Exception):
    """A page's answer instead of the page: to the sign-in form, or back without ``?key=``."""

    def __init__(self, response: RedirectResponse) -> None:
        super().__init__("login required")
        self.response = response


class PageForbidden(Exception):
    """A signed-in user's role is below what a page action needs: a 403 page."""

    def __init__(self, minimum: str, role: str) -> None:
        super().__init__(f"needs {minimum}")
        self.minimum = minimum
        self.role = role


# -- what the app knows -------------------------------------------------------------------------


def _api_key(request: Request) -> str:
    key: str = request.app.state.api_key
    return key


def key_matches(request: Request, key: str | None) -> bool:
    configured = _api_key(request)
    return bool(key and configured and secrets.compare_digest(key.encode(), configured.encode()))


def key_fp(request: Request) -> str | None:
    """The fingerprint a key-form session must carry: None while no API key is configured."""
    configured = _api_key(request)
    return (
        sessions.key_fingerprint(request.app.state.session_secret, configured)
        if configured
        else None
    )


def session_user(request: Request) -> sessions.User | None:
    """The session's user, as the configuration stands now: a key-form session only while
    auth.key_login is on, with today's auth.api_key_role; an OIDC one only while OIDC is on."""
    user = sessions.current(request.session, ROLES, key_fp(request))
    config = request.app.state.config
    if user is None:
        return None
    if user.via == sessions.VIA_KEY:
        if not config.key_login:
            return None
        return dataclasses.replace(user, role=config.api_key_role)
    return user if config.oidc_enabled else None


def identity_of(user: sessions.User) -> Identity:
    return Identity(sub=user.sub, name=user.name, role=user.role, via=user.via)


def key_identity(request: Request) -> Identity:
    role: str = request.app.state.config.api_key_role
    return Identity(sub=API_KEY_SUB, name=API_KEY_NAME, role=role, via="api-key")


def current(request: Request) -> Identity | None:
    """What require_role found for this request, for the routes and the templates."""
    found = getattr(request.state, "identity", None)
    return found if isinstance(found, Identity) else None


def start_key_session(request: Request) -> None:
    """A key-form sign-in (or a page's ?key=): a session with the API key's role."""
    ident = key_identity(request)
    user = sessions.User(sub=API_KEY_SUB, name=API_KEY_NAME, role=ident.role, via=sessions.VIA_KEY)
    sessions.log_in(request.session, user, sessions.SESSION_MAX_AGE, key_fp(request))
    audit(request, "auth.login", Identity(user.sub, user.name, user.role, user.via), via="key")


# -- the audit ----------------------------------------------------------------------------------


def route_of(request: Request) -> str:
    """The audit's target: the method and the route's path template"""
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.scope.get("path", "")
    return f"{request.method} {path}"


_route = route_of


class FailureThrottle:
    """At most ``limit`` audit rows a minute for failed sign-ins: anyone can cause one, so a
    loop of wrong keys must not grow the state database without bound. The rest are counted
    and logged once a minute."""

    def __init__(self, limit: int = 30, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self._lock = threading.Lock()
        self._start = 0.0
        self._count = 0
        self._dropped = 0

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            if now - self._start >= self.window:
                if self._dropped:
                    logger.warning(
                        f"{self._dropped} more failed sign-in(s) in the last minute were not "
                        "written to the audit log"
                    )
                self._start, self._count, self._dropped = now, 0, 0
            if self._count < self.limit:
                self._count += 1
                return True
            self._dropped += 1
            return False


def audit_failure(request: Request, **detail: Any) -> None:
    """A failed sign-in (a wrong key, a refused token), throttled (FailureThrottle)."""
    throttle: FailureThrottle | None = getattr(request.app.state, "failure_throttle", None)
    if throttle is None or throttle.allow():
        audit(request, "auth.login_failed", None, **detail)


def audit(request: Request, action: str, who: Identity | None, **detail: Any) -> None:
    """One audit entry: ``action`` by ``who`` (None: nobody signed in) on this request's route.

    ``detail`` holds the role and whatever the caller adds: never a key, token or secret. A
    server without a state database (an embedding caller, a test) audits to the log only.
    """
    record = {"role": who.role if who else None, **detail}
    actor = who.actor if who else "anonymous"
    target = _route(request)
    logger.info(f"Audit: {action} by {actor} ({record.get('role')}) on {target}")
    write_audit(request.app, actor, action, target, record)


def write_audit(app: Any, actor: str, action: str, target: str, detail: dict[str, Any]) -> None:
    found = getattr(app.state, "services", None)
    state = getattr(getattr(found, "rules", None), "state", None)
    add = getattr(state, "add_audit", None)
    if add is None:
        return
    try:
        add(actor, action, target, detail)
    except Exception:  # an audit failure is logged, never the request's failure
        logger.exception(f"Could not write the audit entry for {action} on {target}")


class AuditWrites:
    """Audit every write (POST, PUT, PATCH, DELETE) that passed require_role, once answered,
    with its status. Sign-in and sign-out routes audit themselves."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        holder: dict[str, Any] = {}
        scope[_AUDIT_SCOPE] = holder
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            who = holder.get("identity")
            if isinstance(who, Identity):
                await run_in_threadpool(
                    write_audit,
                    scope["app"],
                    who.actor,
                    "http.write",
                    holder.get("route", f"{scope['method']} {scope['path']}"),
                    {"role": who.role, "status": status},
                )


# -- require_role -------------------------------------------------------------------------------


def require_role(
    minimum: str, *, page: bool = False, key_only: bool = False, audited: bool = True
) -> Callable[..., None]:
    """The dependency for a route that needs ``minimum`` (a role in ROLES). ``audited=False``
    for a POST that changes nothing (validate), which AuditWrites then leaves out."""
    if minimum not in ROLES:
        raise ValueError(f"unknown role {minimum!r}")

    def dependency(
        request: Request,
        query_key: str | None = Security(_query_key),
        header_key: str | None = Security(_header_key),
    ) -> None:
        from qbt_rules import api

        if page:
            api.services(request)  # 503 while starting, as for the JSON routes
        who = (
            _page_caller(request)
            if page
            else _api_caller(request, query_key or header_key, key_only)
        )
        if not at_least(who.role, minimum):
            audit(request, "auth.denied", who, needs=minimum)
            request.state.identity = who  # the 403 page still shows who is signed in
            if page:
                raise PageForbidden(minimum, who.role)
            raise api.ApiError(403, f"This needs the {minimum} role; you have {who.role}")
        request.state.identity = who
        holder = request.scope.get(_AUDIT_SCOPE)
        if audited and isinstance(holder, dict):
            holder["identity"] = who
            holder["route"] = _route(request)

    dependency.__name__ = f"require_{minimum}{'_key' if key_only else ''}{'_page' if page else ''}"
    return dependency


def _api_caller(request: Request, key: str | None, key_only: bool) -> Identity:
    from qbt_rules import api

    if key:
        if not _api_key(request):
            raise api.ApiError(503, api.NO_API_KEY_MESSAGE)
        if key_matches(request, key):
            return key_identity(request)
        audit_failure(request, reason="wrong API key")
        raise api.ApiError(401, "Invalid or missing API key")
    if key_only:
        if not _api_key(request):
            raise api.ApiError(503, api.NO_API_KEY_MESSAGE)
        raise api.ApiError(401, "Invalid or missing API key")
    user = session_user(request)
    if user is None:
        if not _api_key(request) and not request.app.state.config.oidc_enabled:
            raise api.ApiError(503, api.NO_API_KEY_MESSAGE)
        raise api.ApiError(401, "Invalid or missing API key")
    # A session is a cookie the browser attaches by itself, so a write riding on one must also
    # carry the page's X-CSRF-Token header, which another site can neither read nor set
    if request.method not in SAFE_METHODS and not sessions.csrf_ok(
        request.session, request.headers.get("X-CSRF-Token")
    ):
        audit(request, "auth.denied", identity_of(user), reason="no valid X-CSRF-Token")
        raise api.ApiError(
            403, "Missing or invalid X-CSRF-Token header -- reload the page and try again"
        )
    return identity_of(user)


def _page_caller(request: Request) -> Identity:
    """A page's caller: the session, or the API key once (which starts a key-form session).

    - ``?key=`` that matches (and auth.key_login on): sign in, and redirect to this URL
      without ``key=``.
    - ``X-API-Key`` that matches (and auth.key_login on): sign in and serve the page.
    - A session: serve the page.
    - Otherwise: redirect to the sign-in form with ``?next=`` this page (and ``error=1`` when a
      key was sent but was wrong).
    """
    from qbt_rules import web

    query_key = request.query_params.get("key")
    key = query_key or request.headers.get("X-API-Key")
    key_login = request.app.state.config.key_login
    if key and key_login and key_matches(request, key):
        current_user = session_user(request)
        if current_user is None or current_user.via != sessions.VIA_KEY:
            start_key_session(request)
        if query_key:
            raise LoginRedirect(
                web.redirect(request, web.app_path(request), web.without_key(request))
            )
    elif key and key_login:
        audit_failure(request, reason="wrong API key")
    user = session_user(request)
    if user is not None:
        return identity_of(user)
    rest = web.without_key(request)
    login = {
        "next": web.app_path(request) + (f"?{rest}" if rest else ""),
        "error": 1 if key and key_login else None,
    }
    raise LoginRedirect(web.redirect(request, "/login", web.query_string(login)))
