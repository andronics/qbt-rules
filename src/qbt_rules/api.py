"""The HTTP API.

The wiki's HTTP-API-Reference endpoint table is generated from this app's OpenAPI
schema (scripts/gen-wiki.py): give every route a `summary`, and a docstring when
it needs more than a line.

The JSON is the Flask API's, byte for byte (sorted keys, compact, a final newline:
CompatJSONResponse), with timestamps in ISO 8601 for both queue backends, and every
error as ``{"error", "message"}`` (docs/design/0002-fastapi.md).

One process (template-python decision 0008): the worker and the scheduler are threads
the lifespan starts and stops (BackgroundThreads, decision 0006).

The dashboard pages, the login form, /static and /metrics are web.py's routes on the same
app (web.register). /metrics renders the app's metrics Registry (``app.state.metrics``,
template-python decision 0007), with qbt-rules' own metrics on it (metrics.py).
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Protocol

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from qbt_rules import __description__, __version__, metrics, sessions
from qbt_rules import api_models as m
from qbt_rules.config import Config
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.config_loader import file_schedule
from qbt_rules.queue_manager import JobStatus, QueueManager
from qbt_rules.utils import parse_bool

if TYPE_CHECKING:
    from qbt_rules.scheduler import Task
    from qbt_rules.state import StateDB

logger = logging.getLogger(__name__)

# Largest request body accepted: far beyond any real rules.yml, small enough that a
# validate or save request can't be used to exhaust memory
MAX_REQUEST_BYTES = 2 * 1024 * 1024
# The most jobs one GET /api/jobs returns (both queue backends cap it too)
MAX_JOBS_LIMIT = 100
# Accepted spellings for boolean query parameters (parse_bool's true set plus opposites)
BOOL_VALUES = frozenset({"true", "false", "1", "0", "yes", "no", "on", "off"})
# More jobs than this in "processing" at once makes /api/health unhealthy
STUCK_PROCESSING_JOBS = 5

NO_API_KEY_MESSAGE = (
    "No API key is configured on the server: set QBT_RULES_SERVER_API_KEY_FILE (or "
    "server.api_key) and restart"
)
NO_CONFIG_MESSAGE = "The server was started without a config directory"

# The "error" names the Flask API used, as an explicit table: never http.HTTPStatus, whose
# phrases Python 3.13 changed to RFC 9110's (413 "Content Too Large", 416 "Range Not
# Satisfiable", 422 "Unprocessable Content"). 414 and 416 never reached 0.10.x's JSON
# handlers; they get the names clients already know (Werkzeug's 416, RFC 7231's 414).
STATUS_NAMES = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    412: "Precondition Failed",
    413: "Payload Too Large",
    414: "URI Too Long",
    416: "Requested Range Not Satisfiable",
    422: "Unprocessable Entity",
    428: "Precondition Required",
    500: "Internal Server Error",
    503: "Service Unavailable",
}


class CompatJSONResponse(JSONResponse):
    """JSON exactly as the Flask API wrote it, so no client sees the port.

    Sorted keys, compact separators, non-ASCII escaped and a trailing newline: Flask's
    `jsonify`, byte for byte. A datetime (the SQLite backend's job timestamps) is written
    in ISO 8601, as the Redis backend's strings already are.
    """

    def render(self, content: Any) -> bytes:
        text = json.dumps(
            content, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=_iso
        )
        return f"{text}\n".encode()


def _iso(value: object) -> str:
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"{type(value).__name__} is not JSON serialisable")


class ApiError(Exception):
    """An error response: ``{"error": <status name>, "message": ..., **extra}``."""

    def __init__(
        self,
        status: int,
        message: str,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}
        self.headers = headers


def error_response(
    status: int,
    message: str,
    extra: dict[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> CompatJSONResponse:
    error = STATUS_NAMES.get(status, "Error")
    return CompatJSONResponse(
        {"error": error, "message": message, **(extra or {})}, status, headers=headers
    )


# -- Background threads --------------------------------------------------------------------------


class Target(Protocol):
    """A background thread's body: runs until `stop` is set."""

    def __call__(self, stop: threading.Event) -> None: ...


class BackgroundThreads:
    """Threads that run beside the API (pollers, workers, schedulers).

    `add` registers one before the app starts; the lifespan starts them all, and on
    shutdown sets `stop` and joins each for up to `join_timeout` seconds. A target
    runs until `stop` is set: loop on `while not stop.wait(interval):`. A thread
    that returns or raises is dead, and /readyz names it.
    """

    def __init__(self, join_timeout: float = 5.0) -> None:
        self.join_timeout = join_timeout
        self.stop = threading.Event()
        self._targets: dict[str, Target] = {}
        self._threads: list[threading.Thread] = []

    def add(self, name: str, target: Target) -> None:
        if name in self._targets:
            raise ValueError(f"background thread {name!r} is registered twice")
        self._targets[name] = target

    def start(self) -> None:
        self.stop.clear()
        # Daemon threads: one that misses its join timeout doesn't hold up the exit.
        self._threads = [
            threading.Thread(target=target, args=(self.stop,), name=name, daemon=True)
            for name, target in self._targets.items()
        ]
        for thread in self._threads:
            thread.start()

    def shutdown(self) -> None:
        self.stop.set()
        for thread in self._threads:
            thread.join(self.join_timeout)
            if thread.is_alive():
                logger.warning(f"Background thread {thread.name} did not stop in time")
            else:
                logger.info(f"Background thread {thread.name} stopped")

    def dead(self) -> list[str]:
        """The registered threads not running: never started, returned or raised."""
        alive = {t.name for t in self._threads if t.is_alive()}
        return [name for name in self._targets if name not in alive]


# -- What the routes serve -------------------------------------------------------------------------


class WorkerLike(Protocol):
    """The worker as the API sees it (worker.Worker; a stub in tests)."""

    def run(self, stop: threading.Event) -> None: ...

    def is_alive(self) -> bool: ...

    def get_status(self) -> dict[str, Any]: ...


class SchedulerLike(Protocol):
    @property
    def has_entries(self) -> bool: ...

    def run(self, stop: threading.Event) -> None: ...


@dataclass
class Services:
    """The queue, the worker and the running config the API serves.

    ``rules`` is None for a server started without a config directory: the rules
    editor's routes then answer 503. ``close`` runs when the app shuts down.
    """

    queue: QueueManager
    worker: WorkerLike
    rules: RulesConfig | None
    scheduler: SchedulerLike | None = None
    close: Callable[[], None] | None = field(default=None, repr=False)


def build_services(config: Config) -> Services:
    """The production services: the configured queue, a qBittorrent client, the worker
    and the scheduler. Nothing connects to qBittorrent until the first job."""
    from qbt_rules.qbittorrent import QBittorrentAPI
    from qbt_rules.queue_manager import create_queue
    from qbt_rules.scheduler import Scheduler
    from qbt_rules.state import open_state
    from qbt_rules.worker import Worker

    # The rules live in the state database (record 0009); rules.yml, and config.yaml's
    # schedule, are imported once, here
    state = open_state(
        config.state_path,
        config.rules_file,
        schedule=file_schedule(config),
        config_file=config.config_file,
    )
    rules = RulesConfig(config, state=state)
    queue = create_queue(
        backend=config.queue_backend,
        db_path=str(config.sqlite_path),
        redis_url=config.redis_url.reveal(),
    )
    logger.info(f"Queue backend: {queue.__class__.__name__}")
    api = QBittorrentAPI(
        host=config.qbt_host,
        username=config.qbt_username,
        password=config.qbt_password.reveal(),
        connect_now=False,
    )
    logger.info(f"qBittorrent: {config.qbt_host} (will connect on first job)")
    worker = Worker(
        queue=queue,
        api=api,
        config=rules,
        notifications_config=notifications(config),
        integrations_config=_integrations(config),
        cleanup_after=config.cleanup_after,
        state=rules.state,
    )
    tasks = backup_tasks(config, rules.state)
    if tasks:
        logger.info(
            f"Scheduled backups: {config.backup_schedule} into {config.backup_path}, keeping "
            f"{config.backup_keep}"
        )
    from qbt_rules.api_backup import sweep_scratch

    sweep_scratch(config.state_path.parent)
    if config.audit_cleanup_after and rules.state is not None:
        prune_audit(rules.state, config.audit_cleanup_after)
    tasks += audit_tasks(config, rules.state)
    # The database's schedule is read again every tick (an edit needs no restart); the
    # QBT_RULES_SCHEDULE_* variables' list is fixed for the run
    follow = rules.state is not None and rules.schedule_override is None
    scheduler = Scheduler(
        queue=queue,
        entries=rules.schedule,
        tasks=tasks,
        source=(lambda: rules.schedule) if follow else None,
    )
    close: Callable[[], None] | None = getattr(queue, "close", None)
    return Services(queue=queue, worker=worker, rules=rules, scheduler=scheduler, close=close)


# When the audit log is pruned (audit.cleanup_after), besides once at start: after the default
# backup.schedule, so the night's archive still holds what is about to go
AUDIT_PRUNE_CRON = "30 3 * * *"


def prune_audit(db: Any, keep_seconds: int) -> int:
    """Delete audit entries older than ``keep_seconds``; a failure is logged, never raised (a
    full disk must not stop the server or the scheduler thread)."""
    from datetime import timedelta

    try:
        cutoff = datetime.now(UTC) - timedelta(seconds=keep_seconds)
    except OverflowError:  # longer than the calendar: nothing is that old
        return 0
    try:
        removed: int = db.prune_audit(cutoff)
    except Exception:
        logger.exception("Could not prune the audit log (audit.cleanup_after)")
        return 0
    return removed


def audit_tasks(config: Config, state: StateDB | None) -> list[Task]:
    """The audit log's daily pruning (audit.cleanup_after), as a scheduler task: none when it
    keeps everything. A stored audit.cleanup_after rebuilds it (api_settings.apply_live)."""
    from qbt_rules.scheduler import Task

    keep = config.audit_cleanup_after
    if not keep or state is None:
        return []
    return [Task("audit-prune", AUDIT_PRUNE_CRON, lambda: prune_audit(state, keep))]


def backup_tasks(config: Config, state: StateDB | None) -> list[Task]:
    """The scheduled backup (backup.*), as a scheduler task: none when it is off. A stored
    backup.* setting rebuilds it (api_settings.apply_live)."""
    from qbt_rules.backup import scheduled_backup
    from qbt_rules.scheduler import Task

    if not config.backup_enabled or state is None:
        return []
    path, keep = config.backup_path, config.backup_keep
    return [Task("backup", config.backup_schedule, lambda: scheduled_backup(state, path, keep))]


def notifications(config: Config) -> dict[str, str]:
    """The worker's notify defaults: the webhook (a secret, revealed for the engine) and the
    service"""
    return {
        "webhook_url": config.webhook_url.reveal() or None,  # type: ignore[dict-item]
        "service": config.notify_service,
    }


def _integrations(config: Config) -> dict[str, Any]:
    return {
        "sonarr": {
            "url": config.sonarr_url or None,
            "api_key": config.sonarr_api_key.reveal() or None,
        },
        "radarr": {
            "url": config.radarr_url or None,
            "api_key": config.radarr_api_key.reveal() or None,
        },
        "trackie": {
            "url": config.trackie_url or None,
            "max_age": config.trackie_max_age,
            "timeout": config.trackie_timeout,
        },
    }


# -- Auth ----------------------------------------------------------------------------------------

# Every authenticated route takes auth.require_role(minimum) (record 0010). These name the roles
# of record 0011 for the routes here and in api_rules.py and api_studio.py.


def _role(minimum: str, audited: bool = True) -> list[Any]:
    from qbt_rules.auth import require_role

    return [Depends(require_role(minimum, audited=audited))]


Viewer = _role("viewer")
# A POST that changes nothing (validate): no audit row per keystroke of the editor
ViewerPost = _role("viewer", audited=False)
Operator = _role("operator")
Editor = _role("editor")
Admin = _role("admin")


def error_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    return {s: {"model": m.ErrorBody, "description": STATUS_NAMES[s]} for s in statuses}


AUTH_ERRORS = error_responses(401, 403, 503)


def services(request: Request) -> Services:
    found: Services | None = request.app.state.services
    if found is None:
        raise ApiError(503, "qbt-rules is starting")
    return found


# -- Middleware ----------------------------------------------------------------------------------


# The one route whose body may be larger than MAX_REQUEST_BYTES: a backup archive, up to
# backup.max_upload_mb (record 0012)
UPLOAD_PATH = "/api/backup/restore"


def app_path(scope: Scope) -> str:
    """The request's path inside the app, without the root path (a proxy's sub-path)."""
    path = str(scope.get("path", ""))
    root = str(scope.get("root_path", "")).rstrip("/")
    if root and path.startswith(root):
        path = path[len(root) :]
    return path


class BodyLimit:
    """413 for a declared body over MAX_REQUEST_BYTES (``upload_bytes`` for UPLOAD_PATH),
    before anything reads it.

    A body sent without Content-Length (chunked) is counted as it is read instead
    (read_json_body, and the restore route's own reader).
    """

    def __init__(self, app: ASGIApp, upload_bytes: int = MAX_REQUEST_BYTES) -> None:
        self.app = app
        self.upload_bytes = upload_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            upload = app_path(scope) == UPLOAD_PATH
            limit = self.upload_bytes if upload else MAX_REQUEST_BYTES
            for name, value in scope["headers"]:
                if name == b"content-length":
                    try:
                        too_large = int(value) > limit
                    except ValueError:
                        too_large = False
                    if too_large:
                        message = (
                            f"A backup archive may be at most {limit // (1024 * 1024)} MB "
                            "(backup.max_upload_mb)"
                            if upload
                            else TOO_LARGE_MESSAGE
                        )
                        await error_response(413, message)(scope, receive, send)
                        return
        await self.app(scope, receive, send)


TOO_LARGE_MESSAGE = f"Request body exceeds {MAX_REQUEST_BYTES // (1024 * 1024)} MB"


class CatchAll:
    """A 500 ``{"error", "message"}`` for any unhandled exception, with no detail.

    The exception and its traceback are logged; the body never carries its text.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # scope["path"] has no query string, so never the ?key=
            logger.exception(f"Unhandled error: {scope['method']} {scope['path']}")
            if started:
                raise
            await error_response(500, "An unexpected error occurred")(scope, receive, send)


# Metric labels kept from the Flask app, where GET and POST /login were one view
_ENDPOINT_ALIASES = {"login_submit": "login"}


def endpoint_name(scope: Scope) -> str | None:
    """A request's HTTP metrics label: its route function's name, ``static`` for a static
    file, ``unknown`` for no route, and None for /metrics (a scrape doesn't count itself)."""
    from starlette.staticfiles import StaticFiles

    endpoint = scope.get("endpoint")
    if isinstance(endpoint, StaticFiles):
        return "static"
    name = getattr(endpoint, "__name__", None) or "unknown"
    if name == "metrics_endpoint":
        return None
    return _ENDPOINT_ALIASES.get(name, name)


def route_names(routes: Iterable[Any]) -> Iterator[str]:
    """Every route function's name, including the routes of included routers (FastAPI 0.16x
    keeps those behind an ``original_router``; older versions copied them into the app)."""
    for route in routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is not None:
            yield getattr(endpoint, "__name__", "unknown")
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from route_names(included.routes)


class HttpMetrics:
    """qbt_rules_http_requests_total and its duration histogram, for every route but /metrics.

    Labelled with the route's name (endpoint_name), never the raw path, so traffic can't add
    series. Recorded on the event loop; ``recorder`` is None while metrics are off.
    """

    def __init__(self, app: ASGIApp, recorder: metrics.Metrics | None = None) -> None:
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.recorder is None:
            await self.app(scope, receive, send)
            return
        status = 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            name = endpoint_name(scope)
            if name is not None:
                self.recorder.http_request(
                    scope["method"], name, status, time.perf_counter() - start
                )


class SecurityHeaders:
    """Headers on every response (record 0010): a Content-Security-Policy with a nonce for
    this response's inline scripts, X-Content-Type-Options, Referrer-Policy and no framing.

    Scripts: only this server's files and the inline blocks carrying the nonce (``csp_nonce``
    in the templates); no inline event handlers. Styles may be inline: the pages' ``<style>``
    blocks and the rules editor (Ace injects its styles at run time and ships no CSS file).
    FastAPI's /docs and /redoc pages load Swagger UI and ReDoc from their CDN, so they get
    their own, looser policy; they hold no data.
    """

    DOCS = ("/docs", "/redoc")

    def __init__(self, app: ASGIApp, form_action: str = "'self'") -> None:
        self.app = app
        self.form_action = form_action

    def policy(self, nonce: str) -> str:
        return (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            f"form-action {self.form_action}; "
            "frame-ancestors 'none'"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        import secrets

        nonce = secrets.token_urlsafe(16)
        scope[CSP_NONCE_SCOPE] = nonce
        if app_path(scope).startswith(self.DOCS):
            policy = (
                "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "img-src 'self' data: https://fastapi.tiangolo.com; frame-ancestors 'none'"
            )
        else:
            policy = self.policy(nonce)
        extra = [
            (b"content-security-policy", policy.encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
        ]

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                present = {name.lower() for name, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (name, value) for name, value in extra if name not in present
                ]
            await send(message)

        await self.app(scope, receive, send_wrapper)


# The scope key SecurityHeaders keeps this response's nonce under (web.csp_nonce reads it)
CSP_NONCE_SCOPE = "qbt_rules.csp_nonce"


def _form_action(config: Config) -> str:
    """Where forms may go: here, and the provider (POST /logout redirects to its end-session
    endpoint after an OIDC sign-in, and browsers apply form-action to that redirect)."""
    if not config.oidc_enabled:
        return "'self'"
    from urllib.parse import urlsplit

    issuer = urlsplit(config.oidc_issuer)
    return f"'self' {issuer.scheme}://{issuer.netloc}"


def _oidc_provider(config: Config) -> Any:
    """The OIDC provider, or None while OIDC sign-in is off. Nothing is fetched here: discovery
    waits for the first sign-in."""
    if not config.oidc_enabled:
        return None
    from qbt_rules import oidc

    return oidc.Provider(
        oidc.Settings(
            issuer=config.oidc_issuer,
            client_id=config.oidc_client_id,
            client_secret=config.oidc_client_secret,
            scopes=config.oidc_scopes,
            group_claim=config.oidc_group_claim,
        )
    )


# -- The app -------------------------------------------------------------------------------------


def create_app(
    config: Config,
    services: Services | None = None,
    environ: Mapping[str, str] | None = None,
) -> FastAPI:
    """The app. Without `services`, the lifespan builds them from `config` (build_services),
    starts the worker and scheduler threads, and stops them on shutdown.

    `environ` is what the settings routes resolve against (None: the process's environment,
    read at each request), as `config` was loaded from it."""
    threads = BackgroundThreads()
    api_key = config.api_key.reveal()

    # Prometheus metrics (template-python decision 0007): the template's registry and build
    # info, with qbt-rules' own metrics on it. /metrics serves it when metrics.enabled is on.
    registry = metrics.build_registry(__version__)
    recorder = metrics.Metrics(registry)

    def attach(app: FastAPI, found: Services) -> None:
        app.state.services = found
        recorder.declare_backend(found.queue.__class__.__name__)
        threads.add("worker", found.worker.run)
        # A live scheduler (the database's schedule) runs with no entries yet: one may be added
        # getattr: a stand-in scheduler (tests) need not say
        if found.scheduler is not None and (
            found.scheduler.has_entries or getattr(found.scheduler, "live", False)
        ):
            threads.add("scheduler", found.scheduler.run)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = app.state.services is None
        if owned:
            attach(app, build_services(config))
        threads.start()
        try:
            yield
        finally:
            threads.shutdown()
            if owned and app.state.services.close is not None:
                app.state.services.close()

    app = FastAPI(
        title="qbt-rules",
        version=__version__,
        description=__description__,
        lifespan=lifespan,
        default_response_class=CompatJSONResponse,
    )
    metrics_on = config.metrics_enabled
    metrics.activate(recorder if metrics_on else None)
    app.state.config = config
    app.state.environ = environ
    app.state.threads = threads
    app.state.metrics = registry
    app.state.qbt_metrics = recorder
    app.state.api_key = api_key
    app.state.services = None
    if services is not None:
        attach(app, services)

    # The cookie's signing key: its own setting or file, never derived from the API key
    app.state.session_secret = sessions.session_secret(
        config.session_secret.reveal(), config.state_dir
    )
    app.state.oidc = _oidc_provider(config)
    from qbt_rules.auth import FailureThrottle

    app.state.failure_throttle = FailureThrottle()
    from qbt_rules.api_backup import Previews

    app.state.backup_previews = Previews()

    # Last added runs first: the security headers, the body limit, the session, the HTTP
    # metrics, the audit of writes (which sees the catch-all's 500), then the catch-all
    from qbt_rules.auth import AuditWrites

    app.add_middleware(CatchAll)
    app.add_middleware(AuditWrites)
    app.add_middleware(HttpMetrics, recorder=recorder if metrics_on else None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=app.state.session_secret,
        session_cookie=sessions.SESSION_COOKIE,
        max_age=sessions.SESSION_MAX_AGE,
        same_site="lax",
        # Secure: never sent over plain http, where it could be read and replayed on the way
        https_only=config.secure_cookie,
    )
    app.add_middleware(BodyLimit, upload_bytes=config.backup_max_upload_mb * 1024 * 1024)
    app.add_middleware(SecurityHeaders, form_action=_form_action(config))
    _register_error_handlers(app)

    @app.get(
        "/healthz",
        summary="Liveness: the process is up",
        tags=["health"],
        response_model=m.Probe,
    )
    def healthz() -> CompatJSONResponse:
        """Dependency-free: the image's HEALTHCHECK and a liveness probe poll it."""
        return CompatJSONResponse({"status": "ok"})

    @app.get(
        "/readyz",
        summary="Readiness: able to serve requests",
        tags=["health"],
        response_model=m.Probe,
        responses={503: {"model": m.ErrorBody, "description": "A background thread is down"}},
    )
    def readyz() -> CompatJSONResponse:
        """503 while starting, or when the worker or scheduler thread has died."""
        if app.state.services is None:
            raise ApiError(503, "qbt-rules is starting")
        if dead := threads.dead():
            raise ApiError(503, f"background thread not running: {', '.join(dead)}")
        return CompatJSONResponse({"status": "ready"})

    app.include_router(_jobs_router())
    app.include_router(_auth_router())
    from qbt_rules.api_rules import router as rules_router

    app.include_router(rules_router)
    # After the rules router: its fixed paths (/api/rules/source, ...) must win over {rule_id}
    from qbt_rules.api_studio import router as studio_router

    app.include_router(studio_router)
    from qbt_rules.api_backup import router as backup_router

    app.include_router(backup_router)
    from qbt_rules.api_settings import router as settings_router

    app.include_router(settings_router)

    from qbt_rules import web

    web.register(app, metrics_on)
    # Every route's name, for the HTTP metrics' endpoint label (endpoint_name)
    recorder.declare_endpoints(route_names(app.routes))

    return app


def _register_error_handlers(app: FastAPI) -> None:
    async def api_error(request: Request, exc: Exception) -> CompatJSONResponse:
        assert isinstance(exc, ApiError)  # noqa: S101  registered for ApiError only
        return error_response(exc.status, exc.message, exc.extra, exc.headers)

    async def http_error(request: Request, exc: Exception) -> CompatJSONResponse:
        assert isinstance(exc, StarletteHTTPException)  # noqa: S101  registered for it only
        if exc.status_code == 404:
            message = "Endpoint not found"
        elif exc.status_code == 405:
            message = f"{request.method} is not allowed for this endpoint"
        else:
            message = str(exc.detail)
        return error_response(exc.status_code, message, headers=exc.headers)

    async def validation_error(request: Request, exc: Exception) -> CompatJSONResponse:
        assert isinstance(exc, RequestValidationError)  # noqa: S101  registered for it only
        parts = []
        for error in exc.errors():
            where = ".".join(str(p) for p in error.get("loc", ())[1:]) or "request"
            parts.append(f"{where}: {error.get('msg', 'invalid')}")
        return error_response(400, "; ".join(parts) or "Invalid request")

    handlers: dict[type[Exception], Callable[[Request, Exception], Awaitable[JSONResponse]]] = {
        ApiError: api_error,
        StarletteHTTPException: http_error,
        RequestValidationError: validation_error,
    }
    for exc_class, handler in handlers.items():
        app.add_exception_handler(exc_class, handler)


# -- Jobs, health, stats, version ----------------------------------------------------------------


def _worker_status(found: Services) -> dict[str, Any]:
    status = found.worker.get_status()
    return {
        "status": "running" if status["running"] else "stopped",
        "last_job_completed": status["last_job_completed"],
    }


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _jobs_router() -> APIRouter:
    router = APIRouter()

    @router.post(
        "/api/execute",
        summary="Queue a job",
        tags=["jobs"],
        status_code=202,
        response_model=m.Job,
        dependencies=Operator,
        responses={**error_responses(400), **AUTH_ERRORS},
    )
    def execute(
        request: Request,
        context: str | None = Query(None, description="Run the rules with this context"),
        hash: str | None = Query(None, description="Only this torrent (its info hash)"),
        dry_run: str | None = Query(
            None,
            description="true to log what the rules would do and change nothing. It only "
            "adds dry-run: a server configured for dry-run stays in it",
        ),
    ) -> CompatJSONResponse:
        """Queues a job and answers at once; poll GET /api/jobs/{job_id} for its result."""
        if dry_run is not None and dry_run.lower() not in BOOL_VALUES:
            # Refuse rather than guess: a typo here must not run deletes for real
            raise ApiError(400, f"dry_run must be one of {', '.join(sorted(BOOL_VALUES))}")
        dry = parse_bool(dry_run)
        queue = services(request).queue
        job_id = queue.enqueue(context=context, hash_filter=hash, dry_run=dry)
        job = queue.get_job(job_id)
        logger.info(
            f"Job queued: {job_id} (context={context}, hash={hash}"
            f"{', dry_run=True' if dry else ''})"
        )
        return CompatJSONResponse(job, 202)

    @router.get(
        "/api/jobs",
        summary="List jobs, newest first",
        tags=["jobs"],
        response_model=m.JobList,
        dependencies=Viewer,
        responses={**error_responses(400), **AUTH_ERRORS},
    )
    def list_jobs(
        request: Request,
        status: str | None = Query(
            None, description="pending, processing, completed, failed or cancelled"
        ),
        context: str | None = Query(None, description="Only jobs with this context"),
        limit: int = Query(50, ge=0, description=f"At most {MAX_JOBS_LIMIT}"),
        offset: int = Query(0, ge=0),
    ) -> CompatJSONResponse:
        if status and not QueueManager.validate_status(status):
            raise ApiError(400, f"Invalid status: {status}")
        queue = services(request).queue
        limit = min(limit, MAX_JOBS_LIMIT)
        jobs = queue.list_jobs(status=status, context=context, limit=limit, offset=offset)
        total = queue.count_jobs(status=status, context=context)
        return CompatJSONResponse({"total": total, "limit": limit, "offset": offset, "jobs": jobs})

    @router.get(
        "/api/jobs/{job_id}",
        summary="One job",
        tags=["jobs"],
        response_model=m.Job,
        dependencies=Viewer,
        responses={**error_responses(404), **AUTH_ERRORS},
    )
    def get_job(request: Request, job_id: str) -> CompatJSONResponse:
        job = services(request).queue.get_job(job_id)
        if not job:
            raise ApiError(404, f"Job not found: {job_id}")
        return CompatJSONResponse(job)

    @router.delete(
        "/api/jobs/{job_id}",
        summary="Cancel a pending job",
        tags=["jobs"],
        response_model=m.CancelledJob,
        dependencies=Operator,
        responses={**error_responses(400, 404, 500), **AUTH_ERRORS},
    )
    def cancel_job(request: Request, job_id: str) -> CompatJSONResponse:
        """Only a pending job: 400 once it has started."""
        queue = services(request).queue
        job = queue.get_job(job_id)
        if not job:
            raise ApiError(404, f"Job not found: {job_id}")
        if job["status"] != JobStatus.PENDING:
            raise ApiError(400, f"Cannot cancel job in status: {job['status']}")
        if not queue.cancel_job(job_id):
            raise ApiError(500, "Failed to cancel job")
        logger.info(f"Job cancelled: {job_id}")
        return CompatJSONResponse(
            {
                "job_id": job_id,
                "status": JobStatus.CANCELLED,
                "message": "Job cancelled successfully",
            }
        )

    @router.get(
        "/api/health",
        summary="Queue and worker health",
        tags=["health"],
        response_model=m.Health,
        responses={503: {"model": m.Unhealthy, "description": "The queue or worker is down"}},
    )
    def health(request: Request) -> CompatJSONResponse:
        """No authentication. 503 when the queue backend is unreachable, the worker thread has
        died, or more than 5 jobs are processing at once. A setting the server started without
        (no API key) is listed in `config_problems` but doesn't fail it. The container
        HEALTHCHECK polls /healthz instead, which depends on nothing."""
        found = services(request)
        queue = found.queue
        errors = []
        if not queue.health_check():
            errors.append("Queue backend not accessible")
        if not found.worker.is_alive():
            errors.append("Worker thread not running")
        processing = queue.count_jobs(JobStatus.PROCESSING)
        if processing > STUCK_PROCESSING_JOBS:
            errors.append(f"Too many processing jobs: {processing}")
        if errors:
            return CompatJSONResponse(
                {"status": "unhealthy", "errors": errors, "timestamp": _now()}, 503
            )

        problems = list(request.app.state.config.problems)
        extra: dict[str, Any] = {"config_problems": problems} if problems else {}
        return CompatJSONResponse(
            {
                **extra,
                "status": "healthy",
                "version": __version__,
                "queue": {
                    "backend": queue.__class__.__name__,
                    "pending_jobs": queue.get_queue_depth(),
                    "processing_jobs": queue.count_jobs(JobStatus.PROCESSING),
                },
                "worker": _worker_status(found),
                "timestamp": _now(),
            }
        )

    @router.get(
        "/api/stats",
        summary="Job counts and timings",
        tags=["jobs"],
        response_model=m.Stats,
        dependencies=Viewer,
        responses=AUTH_ERRORS,
    )
    def stats(request: Request) -> CompatJSONResponse:
        found = services(request)
        queue = found.queue
        s = queue.get_stats()
        average = s["average_execution_time"]
        return CompatJSONResponse(
            {
                "jobs": {
                    "total": s["total_jobs"],
                    "pending": s["pending"],
                    "processing": s["processing"],
                    "completed": s["completed"],
                    "failed": s["failed"],
                    "cancelled": s["cancelled"],
                },
                "performance": {"average_execution_time": f"{average}s" if average else None},
                "queue": {"backend": queue.__class__.__name__, "depth": queue.get_queue_depth()},
                "worker": _worker_status(found),
                "timestamp": _now(),
            }
        )

    @router.get(
        "/api/version",
        summary="The running version",
        tags=["meta"],
        response_model=m.Version,
    )
    def version() -> CompatJSONResponse:
        """No authentication."""
        return CompatJSONResponse(
            {
                "version": __version__,
                "api_version": "1.0",
                "python_version": sys.version.split()[0],
            }
        )

    return router


# -- Who am I, and the audit log -----------------------------------------------------------------

MAX_AUDIT_LIMIT = 200


def _auth_router() -> APIRouter:
    from qbt_rules import auth

    router = APIRouter(tags=["auth"])

    @router.get(
        "/api/me",
        summary="Who is asking: sub, name, role and the session's CSRF token",
        response_model=m.Me,
        dependencies=Viewer,
        responses=AUTH_ERRORS,
    )
    def me(request: Request) -> CompatJSONResponse:
        """Any signed-in user or the API key. `csrf` is null for the API key, which needs none."""
        who = auth.current(request)
        assert who is not None  # noqa: S101  require_role set it
        csrf = sessions.csrf_token(request.session) if who.via != "api-key" else None
        return CompatJSONResponse(
            {"sub": who.sub, "name": who.name, "role": who.role, "via": who.via, "csrf": csrf},
            headers={"Cache-Control": "no-store"},
        )

    @router.get(
        "/api/audit",
        summary="The audit log, newest first",
        response_model=m.AuditList,
        dependencies=Admin,
        responses={**error_responses(503), **AUTH_ERRORS},
    )
    def audit_log(
        request: Request,
        limit: int = Query(50, ge=0, description=f"At most {MAX_AUDIT_LIMIT}"),
        offset: int = Query(0, ge=0),
    ) -> CompatJSONResponse:
        """Sign-ins, sign-outs, refusals and every write: actor, role, route and time. Never a
        key, token or secret."""
        rules = services(request).rules
        state = rules.state if rules is not None else None
        if state is None:
            raise ApiError(503, "The audit log is in the state database, which this server has no")
        limit = min(limit, MAX_AUDIT_LIMIT)
        return CompatJSONResponse(
            {
                "total": state.audit_count(),
                "limit": limit,
                "offset": offset,
                "entries": state.audit_entries(limit=limit, offset=offset),
            },
            headers={"Cache-Control": "no-store"},
        )

    return router
