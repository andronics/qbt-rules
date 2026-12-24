"""The dashboard: server-rendered pages (Jinja2), the login form, /static and /metrics.

The pages are FastAPI routes on the API's app (api.create_app calls ``register``), so they
share its session (Starlette's SessionMiddleware, sessions.py): logging in through the form
logs the browser in to the JSON API too, which is what the rules editor's script calls.

Links. Every URL a page or a redirect carries is relative to the page it is on
(``relative_url``), never absolute. So the dashboard works unchanged behind a reverse proxy
or an ingress that serves it under a path prefix (``/qbt/`` -> ``/``), with or without a
configured root path: the browser resolves ``../jobs`` against wherever it really is.

Auth (record 0010, auth.py). A page needs a signed-in session with at least the viewer role;
starting a job needs operator. Without a session it redirects to the sign-in page, carrying the
page as ``?next=`` (an app path, sanitised to a same-origin path). The sign-in page offers
OIDC (``/login/oidc``, then the provider, then ``/auth/callback``) when configured, and the
API-key form while ``auth.key_login`` is on; a valid ``?key=`` on a page URL signs the browser
in and redirects to the same URL without ``key=``, and an ``X-API-Key`` header signs in and
serves the page. Forms post with the session's CSRF token; ``POST /logout`` ends the session.

/metrics renders the app's metrics Registry (metrics.py). It needs the API key, as
``X-API-Key`` or ``?key=``, never the login session; it answers 404 while metrics.enabled is off.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import yaml
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from qbt_rules import __version__, api, auth, metrics, oidc, sessions
from qbt_rules.config import ROLES

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

# Messages the login form shows for its ?error= values
LOGIN_ERRORS = {
    "1": "Invalid API key.",
    "csrf": "The sign-in form expired. Try again.",
    "off": "Signing in with the API key is turned off (auth.key_login).",
    "sso": "Signing in with the identity provider did not work. Try again (the log says why).",
    "sso_off": "Signing in with the identity provider is not configured.",
    "nogroup": "Your account is in no group that has a role here. Ask an admin to add you.",
}
# The session key of an OIDC sign-in in progress (oidc.Provider.begin's pending state)
OIDC_PENDING = "oidc_pending"
# Sign-ins started and not finished that one browser keeps (one per tab)
MAX_PENDING = 3


# -- Links -----------------------------------------------------------------------------------------


def relative_url(from_path: str, to_path: str, query: str = "") -> str:
    """``to_path`` (and ``query``) as a URL relative to the page at ``from_path``.

    Both are paths as the server sees them. The result always starts with ``./`` or ``../``,
    so it can't be read as a scheme or a host, and resolves to ``to_path`` under whatever
    prefix the browser sees in front of both (a reverse proxy's, or the root path).
    """
    here = from_path.split("/")[1:-1]  # the page's directory
    there = to_path.split("/")[1:]
    # Directories both share (never the target's last segment, which may be a file)
    common = 0
    while common < min(len(here), len(there) - 1) and here[common] == there[common]:
        common += 1
    url = "../" * (len(here) - common) + "/".join(there[common:])
    if not url.startswith("../"):
        url = "./" + url
    return f"{url}?{query}" if query else url


def query_string(params: dict[str, Any] | None) -> str:
    """A query string from ``params``, leaving out the ones that are None."""
    return urlencode({k: v for k, v in (params or {}).items() if v is not None}, doseq=True)


def href(request: Request, name: str, query: dict[str, Any] | None = None, **path: Any) -> str:
    """The route ``name``'s URL, relative to this request's page (the templates' ``href``)."""
    return relative_url(request.url.path, request.url_for(name, **path).path, query_string(query))


def app_path(request: Request) -> str:
    """This request's path inside the app: without the root path, if one is set."""
    path = request.url.path
    root = str(request.scope.get("root_path", "")).rstrip("/")
    if root and (path == root or path.startswith(root + "/")):
        path = path[len(root) :]
    return path or "/"


def redirect(request: Request, to_app_path: str, query: str = "") -> RedirectResponse:
    """A 302 to an app path (``/jobs``), relative to this request's page."""
    root = str(request.scope.get("root_path", "")).rstrip("/")
    target = root + to_app_path if request.url.path.startswith(root + "/") else to_app_path
    return RedirectResponse(relative_url(request.url.path, target, query), status_code=302)


def sanitize_next(next_url: str | None) -> str:
    """Reduce a ``?next=`` value to a same-origin app path and query, without ``key=``.

    The scheme and host are dropped, and leading slashes and backslashes collapse to one
    slash, so ``https://evil.example/x``, ``//evil.example/x`` and ``/\\evil.example`` all
    become a path here (``/x``, ``/x``, ``/evil.example``). Applied when the form is rendered
    and again to the value the POST sends back, which is client input either way.
    """
    parsed = urlsplit(next_url or "")
    path = "/" + parsed.path.lstrip("/\\").replace("\\", "/")
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "key"]
    query = urlencode(params)
    return path + (f"?{query}" if query else "")


def without_key(request: Request) -> str:
    """This request's query string with every ``key=`` removed."""
    return urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "key"])


# -- Templates -------------------------------------------------------------------------------------


def _timeago(value: datetime | str | None) -> str:
    """
    Jinja filter: render a timestamp as relative time ("2 hours ago")

    Args:
        value: A timezone-aware datetime (as list_jobs()/get_job() return
            for created_at/started_at/completed_at), an ISO-8601 string
            (the shape some unit-test fixtures use directly), or None

    Returns:
        A human-readable relative time string, the original string
        unchanged if it isn't valid ISO-8601, or '' for None
    """
    if value is None:
        return ""

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return str(value)

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)

    seconds = (datetime.now(UTC) - value).total_seconds()
    if seconds < 60:
        return "just now"

    for unit_seconds, unit_name in (
        (86400 * 365, "year"),
        (86400 * 30, "month"),
        (86400, "day"),
        (3600, "hour"),
        (60, "minute"),
    ):
        count = int(seconds / unit_seconds)
        if count >= 1:
            return f"{count} {unit_name}{'' if count == 1 else 's'} ago"

    return "just now"


def csp_nonce(request: Request) -> str:
    """This response's Content-Security-Policy nonce (api.SecurityHeaders): every inline
    ``<script>`` carries it, or the browser refuses to run it."""
    return str(request.scope.get(api.CSP_NONCE_SCOPE, ""))


def _template_globals(request: Request) -> dict[str, Any]:
    """What every template can use, besides its own context.

    ``href(name, query={...}, **path_params)`` and ``static_href(path)`` (with ``?v=<version>``
    so an upgrade never runs a cached old script) give relative URLs; ``csrf_token()`` is the
    session's token, for forms and for the editor's API calls.
    """

    def page_href(name: str, query: dict[str, Any] | None = None, **path: Any) -> str:
        return href(request, name, query, **path)

    def static_href(path: str, versioned: bool = True) -> str:
        return href(request, "static", {"v": __version__} if versioned else None, path=path)

    def can(minimum: str) -> bool:
        """Whether the signed-in user's role reaches ``minimum``: the page hides what it
        can't do; the server refuses it anyway."""
        who = auth.current(request)
        return who is not None and auth.at_least(who.role, minimum)

    return {
        "version": __version__,
        "user": auth.current(request),
        "can": can,
        "csp_nonce": lambda: csp_nonce(request),
        "csrf_token": lambda: sessions.csrf_token(request.session),
        "href": page_href,
        "static_href": static_href,
    }


templates = Jinja2Templates(directory=TEMPLATES_DIR, context_processors=[_template_globals])
templates.env.filters["timeago"] = _timeago


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, context, status_code=status_code)


class Static(StaticFiles):
    """/static, revalidated on every use (``Cache-Control: no-cache``, as Flask served it).

    The pages ask for ``?v=<version>``, so a new release is a new URL; within one version the
    ETag and Last-Modified answers make a reload cheap.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


# -- Auth ------------------------------------------------------------------------------------------

# Every page needs a signed-in viewer (auth.require_role); a page action names its own role
Page = [Depends(auth.require_role("viewer", page=True))]
OperatorPage = [Depends(auth.require_role("operator", page=True))]


# -- Routes ----------------------------------------------------------------------------------------

_TRACEBACK_EXCEPTION_LINE = re.compile(
    r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning)\b.*:", re.MULTILINE
)


def _summarize_error(error: str) -> str:
    """
    Extract the final exception's summary line(s) from a full Python
    traceback, as the worker stored one in a failed job's error until #41 (it
    stores a one-line message now, which this returns unchanged)

    A traceback can be a chain of several exceptions ("During handling
    of the above exception..."), each contributing its own zero-indent
    "SomeError: message" line -- stack frame lines are always indented,
    so matching only zero-indent lines and taking the last match finds
    the final, most relevant exception, skipping past every earlier
    cause and every "File ..." frame line. Returns everything from that
    point to the end of the string (covering multi-line messages, like
    this project's own bulleted ConnectionError format).

    Falls back to the input's last non-empty line if it doesn't look
    like a Python traceback at all.
    """
    if not error:
        return error

    matches = list(_TRACEBACK_EXCEPTION_LINE.finditer(error))
    if not matches:
        lines = error.strip().splitlines()
        return lines[-1] if lines else error

    return error[matches[-1].start() :].strip()


def _int_param(request: Request, name: str, default: int) -> int:
    """A non-negative integer query parameter, or ``default`` when it isn't one."""
    try:
        return max(int(request.query_params.get(name, default)), 0)
    except ValueError:
        return default


async def _form(request: Request) -> dict[str, str]:
    """An urlencoded form body (the login form's), first value per field.

    Read here rather than through python-multipart: the form is three short fields, and the
    API's BodyLimit has already refused anything over 2 MB.
    """
    body = (await request.body()).decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}


def configured_contexts(found: api.Services) -> list[str]:
    """The contexts something refers to now: a rule's ``context`` or a schedule entry's.

    Read from the running rules config on every call (it hot-reloads), sorted and without
    duplicates. Empty when the app has no rules config. A job with no context is not one of them.
    """
    if found.rules is None:
        return []
    names: set[str] = {str(e["context"]) for e in found.rules.schedule if e.get("context")}
    for rule in found.rules.get_rules():
        value = rule.get("context")
        for item in value if isinstance(value, list) else [value]:
            if item:
                names.add(str(item))
    return sorted(names)


def _sign_in_next(request: Request, next_url: str) -> RedirectResponse:
    # 302, as the key form always answered: a browser GETs the page either way
    path, _, rest = next_url.partition("?")
    return redirect(request, path, rest)


def _callback_url(request: Request) -> str:
    """The redirect URI the provider sends the browser back to: oidc.redirect_url, or this
    server's /auth/callback as the request sees it (root path and forwarded scheme included)."""
    configured: str = request.app.state.config.oidc_redirect_url
    return configured or str(request.url_for("auth_callback"))


def _cookie_dropped(request: Request) -> bool:
    """Whether this browser would refuse the Secure session cookie: plain http to a host
    browsers don't count as secure (localhost they do), with auth.secure_cookie on, and no
    proxy header saying TLS was ended in front (_forwarded_https). Its
    sign-in then fails the CSRF (or OIDC state) check, which is all the server sees."""
    from qbt_rules.config import LOCAL_HOSTS

    return (
        request.app.state.config.secure_cookie
        and request.url.scheme == "http"
        and request.url.hostname not in LOCAL_HOSTS
        and not _forwarded_https(request)
    )


def _forwarded_https(request: Request) -> bool:
    """A proxy in front says it ended TLS (X-Forwarded-Proto, X-Forwarded-Scheme or
    Forwarded's proto), though uvicorn doesn't trust it enough to change the scheme. Read for
    the sign-in hint only, never for anything that decides access: a client can send these."""
    headers = request.headers
    for name in ("x-forwarded-proto", "x-forwarded-scheme"):
        first = headers.get(name, "").split(",")[0].strip().lower()
        if first == "https":
            return True
    forwarded = headers.get("forwarded", "").split(",")[0]
    return any(
        part.strip().lower() in ("proto=https", 'proto="https"') for part in forwarded.split(";")
    )


def _same_origin(url: str, other: str) -> bool:
    a, b = urlsplit(url), urlsplit(other)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def provider(request: Request) -> oidc.Provider | None:
    found: oidc.Provider | None = request.app.state.oidc
    return found


def register(app: FastAPI, metrics_on: bool) -> None:
    """Add the dashboard's pages, the sign-in routes, /static and (when on) /metrics to ``app``."""

    async def login_redirect(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, auth.LoginRedirect)  # noqa: S101  registered for it only
        return exc.response

    async def page_forbidden(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, auth.PageForbidden)  # noqa: S101  registered for it only
        return render(
            request, "forbidden.html", status_code=403, minimum=exc.minimum, role=exc.role
        )

    app.add_exception_handler(auth.LoginRedirect, login_redirect)
    app.add_exception_handler(auth.PageForbidden, page_forbidden)
    app.mount("/static", Static(directory=STATIC_DIR), name="static")

    @app.get("/login", include_in_schema=False)
    def login(request: Request) -> Response:
        """The sign-in page: OIDC when configured, and the API-key form while auth.key_login
        is on (the key posted in the body, never in a URL)."""
        error = request.query_params.get("error")
        config = request.app.state.config
        return render(
            request,
            "login.html",
            next=sanitize_next(request.query_params.get("next")),
            error=LOGIN_ERRORS.get(error or "", LOGIN_ERRORS["1"] if error else None),
            plain_http=error in ("csrf", "sso") and _cookie_dropped(request),
            key_login=config.key_login,
            oidc_on=provider(request) is not None,
            no_api_key=config.key_login and not request.app.state.api_key,
            signed_out=request.query_params.get("signed_out") == "1",
        )

    @app.post("/login", include_in_schema=False)
    async def login_submit(request: Request) -> Response:
        """Check the CSRF token and the key, then start the session and go to ``next``."""
        form = await _form(request)
        next_url = sanitize_next(form.get("next"))
        if not request.app.state.config.key_login:
            return redirect(request, "/login", query_string({"next": next_url, "error": "off"}))
        if not sessions.csrf_ok(request.session, form.get("csrf_token")):
            return redirect(request, "/login", query_string({"next": next_url, "error": "csrf"}))
        if not auth.key_matches(request, form.get("key")):
            await run_in_threadpool(auth.audit_failure, request, reason="wrong API key")
            return redirect(request, "/login", query_string({"next": next_url, "error": 1}))
        # A fresh session (and CSRF token) for the signed-in browser
        await run_in_threadpool(auth.start_key_session, request)
        return _sign_in_next(request, next_url)

    @app.get("/login/oidc", include_in_schema=False)
    def login_oidc(request: Request) -> Response:
        """Start an OIDC sign-in: keep state, nonce and the PKCE verifier in the session, then
        send the browser to the provider."""
        next_url = sanitize_next(request.query_params.get("next"))
        found = provider(request)
        if found is None:
            return redirect(request, "/login", query_string({"next": next_url, "error": "sso_off"}))
        try:
            url, pending = found.begin(_callback_url(request))
        except oidc.OIDCError as e:
            logger.warning(f"OIDC sign-in could not start: {e}")
            return redirect(request, "/login", query_string({"next": next_url, "error": "sso"}))
        # Keyed by state, so a sign-in started in a second tab doesn't break the first
        waiting = request.session.get(OIDC_PENDING)
        waiting = dict(waiting) if isinstance(waiting, dict) else {}
        waiting[pending["state"]] = {**pending, "next": next_url}
        request.session[OIDC_PENDING] = dict(list(waiting.items())[-MAX_PENDING:])
        # The one absolute redirect: to the provider, which is elsewhere by definition
        return RedirectResponse(url, status_code=302)

    @app.get("/auth/callback", include_in_schema=False)
    def auth_callback(request: Request) -> Response:
        """The provider's redirect back: verify, map the groups to a role, start the session."""
        waiting = request.session.get(OIDC_PENDING)
        waiting = dict(waiting) if isinstance(waiting, dict) else {}
        # Each pending sign-in is used once, whatever the outcome
        pending = waiting.pop(request.query_params.get("state") or "", None)
        request.session[OIDC_PENDING] = waiting
        next_url = sanitize_next(pending.get("next") if isinstance(pending, dict) else None)
        found = provider(request)
        if found is None:
            return redirect(request, "/login", query_string({"next": next_url, "error": "sso_off"}))
        config = request.app.state.config
        try:
            claims = found.finish(pending, dict(request.query_params))
        except oidc.OIDCError as e:
            logger.warning(f"OIDC sign-in refused: {e}")
            auth.audit_failure(request, via="oidc", reason=str(e))
            return redirect(request, "/login", query_string({"next": next_url, "error": "sso"}))
        sub, name = str(claims["sub"]), oidc.display_name(claims)
        groups = oidc.groups_of(claims, config.oidc_group_claim)
        role = oidc.role_for(groups, config.oidc_group_roles, ROLES)
        if role is None:
            who = auth.Identity(sub=sub, name=name, role="", via=sessions.VIA_OIDC)
            auth.audit(request, "auth.login_denied", who, reason="no group with a role")
            return redirect(request, "/login", query_string({"next": next_url, "error": "nogroup"}))
        user = sessions.User(sub=sub, name=name, role=role, via=sessions.VIA_OIDC)
        sessions.log_in(request.session, user, config.session_hours * 3600)
        if waiting:  # other tabs' sign-ins, still to finish in this browser
            request.session[OIDC_PENDING] = waiting
        auth.audit(request, "auth.login", auth.identity_of(user), via="oidc")
        return _sign_in_next(request, next_url)

    @app.post("/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        """End the session (with the form's CSRF token), then, after an OIDC sign-in, send the
        browser to the provider's end-session endpoint (RP-initiated logout only)."""
        form = await _form(request)
        if not sessions.csrf_ok(request.session, form.get("csrf_token")):
            response = redirect(request, "/")
            response.status_code = 303
            return response
        user = auth.session_user(request)
        sessions.log_out(request.session)
        if user is not None:
            await run_in_threadpool(auth.audit, request, "auth.logout", auth.identity_of(user))
        found = provider(request)
        if user is not None and user.via == sessions.VIA_OIDC and found is not None:
            end = await run_in_threadpool(found.end_session_url)
            if end and _same_origin(end, request.app.state.config.oidc_issuer):
                return RedirectResponse(end, status_code=303)
            if end:
                # The page's form-action allows the issuer's host only (api._form_action), and
                # browsers apply it to a form's redirects: a page that navigates there itself
                return render(request, "signing_out.html", end_url=end)
        response = redirect(request, "/login", "signed_out=1")
        response.status_code = 303
        return response

    @app.get("/", dependencies=Page, include_in_schema=False)
    def dashboard_overview(request: Request) -> Response:
        """Dashboard home: job counts by status, recent activity, rules summary"""
        found = api.services(request)
        rules = found.rules.get_rules() if found.rules is not None else None
        rules_summary = (
            {
                "total": len(rules),
                "enabled": sum(1 for r in rules if r.get("enabled", True)),
                "rules": rules,
            }
            if rules is not None
            else None
        )
        return render(
            request,
            "dashboard.html",
            active="overview",
            queue_stats=found.queue.get_stats(),
            recent_jobs=found.queue.list_jobs(limit=5),
            rules_summary=rules_summary,
        )

    def jobs_page(
        request: Request, status_code: int = 200, start_error: str | None = None
    ) -> Response:
        found = api.services(request)
        queue = found.queue
        status = request.query_params.get("status") or None
        limit = _int_param(request, "limit", 50) or 50
        offset = _int_param(request, "offset", 0)
        return render(
            request,
            "jobs.html",
            status_code=status_code,
            active="jobs",
            jobs=queue.list_jobs(status=status, limit=limit, offset=offset),
            total=queue.count_jobs(status=status),
            limit=limit,
            offset=offset,
            status=status,
            contexts=configured_contexts(found),
            start_error=start_error,
        )

    @app.get("/jobs", dependencies=Page, include_in_schema=False)
    def dashboard_jobs(request: Request) -> Response:
        """Paginated job list, optionally filtered by status, with the start-a-job form"""
        return jobs_page(request)

    @app.post("/jobs", dependencies=OperatorPage, include_in_schema=False)
    async def dashboard_start_job(request: Request) -> Response:
        """Queue a job for one of the configured contexts, then show it.

        The same ``queue.enqueue`` the API's /api/execute and the scheduler call. The session
        rides on a cookie, so the form's CSRF token is checked first (403); a context that is not
        configured right now is a 400, and nothing is queued in either case.
        """
        form = await _form(request)
        if not sessions.csrf_ok(request.session, form.get("csrf_token")):
            return jobs_page(request, 403, "The form expired. Reload the page and try again.")
        found = api.services(request)
        context = form.get("context", "")
        if context not in configured_contexts(found):
            return jobs_page(request, 400, "Unknown context. Choose one from the list.")
        job_id = found.queue.enqueue(context=context)
        logger.info(f"Job queued from the dashboard: {job_id} (context={context})")
        response = redirect(request, f"/jobs/{job_id}")
        response.status_code = 303  # the result is a page to GET, not to re-POST
        return response

    @app.get("/jobs/{job_id}", dependencies=Page, include_in_schema=False)
    def dashboard_job_detail(request: Request, job_id: str) -> Response:
        """Single job's full detail, including result/error if present"""
        job = api.services(request).queue.get_job(job_id)
        error_summary = _summarize_error(job["error"]) if job and job.get("error") else None
        return render(
            request,
            "job_detail.html",
            status_code=200 if job else 404,
            active="jobs",
            job=job,
            job_id=job_id,
            error_summary=error_summary,
        )

    @app.get("/rules", dependencies=Page, include_in_schema=False)
    def dashboard_rules(request: Request) -> Response:
        """Read-only rules.yml view, from the same hot-reloading Config.get_rules() the engine
        uses"""
        config = api.services(request).rules
        rules = config.get_rules() if config is not None else None
        # Each rule beside its own YAML for the "Show resolved YAML" panel, without changing
        # the dicts get_rules() returns (they may be the engine's cached rules)
        rules_with_yaml = (
            [(rule, yaml.dump(rule, default_flow_style=False, sort_keys=False)) for rule in rules]
            if rules
            else []
        )
        return render(
            request,
            "rules.html",
            active="rules",
            rules=rules,
            rules_with_yaml=rules_with_yaml,
            config_available=config is not None,
        )

    @app.get("/rules/edit", dependencies=Page, include_in_schema=False)
    def dashboard_rules_edit(request: Request) -> Response:
        """The rules.yml editor: everything it shows comes from the JSON API (api_rules.py)"""
        return render(
            request,
            "rules_edit.html",
            active="rules",
            config_available=api.services(request).rules is not None,
        )

    def metrics_enabled() -> None:
        if not metrics_on:
            raise api.ApiError(404, "Endpoint not found")

    @app.get(
        "/metrics",
        summary="Prometheus metrics (text exposition)",
        tags=["meta"],
        response_class=Response,
        # In this order: off is a 404 whatever the key, as if the route didn't exist
        dependencies=[
            Depends(metrics_enabled),
            Depends(auth.require_role("viewer", key_only=True)),
        ],
        responses={
            200: {"content": {metrics.CONTENT_TYPE: {}}, "description": "The metrics"},
            **api.error_responses(404),
            **api.AUTH_ERRORS,
        },
    )
    def metrics_endpoint(request: Request) -> Response:
        """The app's metrics in Prometheus text format, when `metrics.enabled` is on (404 when
        off). Needs the API key, as `X-API-Key` (preferred: Prometheus's `http_headers`) or
        `?key=`; the login session isn't accepted. The wiki's Metrics page lists the metrics.
        """
        # Sync (unlike the template's async route), so the queue reads behind the state gauges
        # run in the threadpool, not on the event loop; metrics.LOCK makes the render safe
        # beside the worker and scheduler threads and the HTTP middleware.
        found = api.services(request)
        worker_status = found.worker.get_status()
        body = request.app.state.qbt_metrics.scrape(
            queue_backend=found.queue.__class__.__name__,
            queue_depth=found.queue.get_queue_depth(),
            job_counts=found.queue.get_stats(),
            worker_running=worker_status["running"],
            worker_last_job_completed=worker_status["last_job_completed"],
            schedule_entry_count=len(found.rules.schedule) if found.rules is not None else 0,
        )
        return Response(body, media_type=metrics.CONTENT_TYPE)
