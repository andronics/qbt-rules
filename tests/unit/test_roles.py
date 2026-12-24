"""Roles on every route (records 0010, 0011): the role x route matrix, the sign-in routes, the
audit rows, the security headers, and the key form as the way back in.

The app is the real one, with a real state database; OIDC sign-ins go through
/login/oidc and /auth/callback against the fake provider (tests/unit/fake_idp.py).
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi.testclient import TestClient

from qbt_rules import api
from qbt_rules.config import Config, load_config
from qbt_rules.config_loader import Config as RulesConfig
from qbt_rules.queue_manager import QueueManager
from qbt_rules.state import StateDB, open_state
from tests.unit.fake_idp import (
    CLIENT_ID,
    CLIENT_SECRET,
    GROUP_ROLES_ENV,
    ISSUER,
    FakeIdP,
    begin,
    sign_in,
)
from tests.unit.test_api_routes import API_KEY, KEY, StubWorker
from tests.unit.test_api_routes import queue as queue

RULES = """\
version: 1
rules:
  - id: first
    context: weekly
    conditions: {all: [{field: info.name, operator: "==", value: x}]}
    actions: [{type: stop}]
"""

OIDC_ENV = {
    "QBT_RULES_OIDC_ISSUER": ISSUER,
    "QBT_RULES_OIDC_CLIENT_ID": CLIENT_ID,
    "QBT_RULES_OIDC_CLIENT_SECRET": CLIENT_SECRET,
    "QBT_RULES_OIDC_GROUP_ROLES": GROUP_ROLES_ENV,
}


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "rules.yml").write_text(RULES)
    return directory


@pytest.fixture
def db(state_dir: Path) -> StateDB:
    return open_state(state_dir / "state.db", state_dir / "rules.yml")


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


Make = Callable[..., TestClient]


@pytest.fixture
def make(state_dir: Path, db: StateDB, queue: MagicMock, idp: FakeIdP) -> Make:
    def build(env: dict[str, str] | None = None, root_path: str = "", **changes: Any) -> TestClient:
        environ = {
            "QBT_RULES_STATE_DIR": str(state_dir),
            "QBT_RULES_SERVER_API_KEY": API_KEY,
            "QBT_RULES_METRICS_ENABLED": "true",
            **OIDC_ENV,
            **(env or {}),
        }
        settings: Config = load_config(state_dir / "missing.yaml", environ)
        if changes:
            settings = dataclasses.replace(settings, **changes)
        rules = RulesConfig(settings, state=db)
        services = api.Services(queue=cast(QueueManager, queue), worker=StubWorker(), rules=rules)
        app = api.create_app(settings, services, environ=environ)
        if app.state.oidc is not None:
            app.state.oidc = idp.provider()
        # https: the session cookie is Secure (auth.secure_cookie), so never sent over http
        return TestClient(
            app, base_url="https://testserver", follow_redirects=False, root_path=root_path
        )

    return build


@pytest.fixture
def client(make: Make) -> TestClient:
    return make()


def csrf(client: TestClient) -> str:
    token = client.get("/api/me").json()["csrf"]
    assert isinstance(token, str)
    return token


def key_form(client: TestClient, key: str = API_KEY) -> httpx2.Response:
    page = client.get("/login").text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    assert match is not None
    return client.post("/login", data={"key": key, "next": "/", "csrf_token": match.group(1)})


# -- the matrix ----------------------------------------------------------------------------------

# Every authenticated route that exists, with the least role it needs (record 0011)
ROUTES: list[tuple[str, str, str, dict[str, Any]]] = [
    ("GET", "/api/me", "viewer", {}),
    ("GET", "/api/jobs", "viewer", {}),
    ("GET", "/api/jobs/job-1", "viewer", {}),
    ("GET", "/api/stats", "viewer", {}),
    ("POST", "/api/execute", "operator", {}),
    ("DELETE", "/api/jobs/job-1", "operator", {}),
    ("GET", "/api/rules", "viewer", {}),
    ("GET", "/api/rules/first", "viewer", {}),
    ("GET", "/api/refs", "viewer", {}),
    ("GET", "/api/refs/conditions/none", "viewer", {"allowed": 404}),
    ("GET", "/api/analysis/refs", "viewer", {}),
    ("GET", "/api/stats/daily", "viewer", {}),
    ("GET", "/api/contexts", "viewer", {}),
    ("GET", "/api/rules/source", "viewer", {}),
    ("GET", "/api/rules/history", "viewer", {}),
    ("GET", "/api/rules/history/none", "viewer", {"allowed": 404}),
    ("GET", "/api/rules/catalog", "viewer", {}),
    ("POST", "/api/rules/validate", "viewer", {"json": {"content": RULES}}),
    ("PUT", "/api/rules/source", "editor", {"json": {"content": RULES + "\n"}, "if_match": True}),
    ("GET", "/api/config/source", "admin", {}),
    ("GET", "/api/audit", "admin", {}),
    ("POST", "/api/backup", "admin", {}),
    ("POST", "/api/backup/restore?preview=1", "admin", {"archive": True}),
    ("GET", "/api/settings", "admin", {}),
    ("PUT", "/api/settings/backup.keep", "admin", {"json": {"value": 3}}),
    ("DELETE", "/api/settings/backup.keep", "admin", {}),
    ("GET", "/", "viewer", {"page": True}),
    ("GET", "/jobs", "viewer", {"page": True}),
    ("GET", "/jobs/job-1", "viewer", {"page": True}),
    ("GET", "/rules", "viewer", {"page": True}),
    ("GET", "/rules/edit", "viewer", {"page": True}),
    ("POST", "/jobs", "operator", {"page": True, "form": {"context": "weekly"}}),
]
CALLERS = ["anonymous", "viewer", "operator", "editor", "admin"]
ORDER = ["viewer", "operator", "editor", "admin"]


def _call(
    client: TestClient, method: str, path: str, extra: dict[str, Any], headers: dict[str, str]
) -> httpx2.Response:
    headers = dict(headers)
    if extra.get("if_match"):
        headers["If-Match"] = client.get("/api/rules/source", headers=KEY).headers["ETag"]
    if extra.get("archive"):
        return client.request(method, path, content=archive_bytes(client), headers=headers)
    if extra.get("form") is not None:
        token = headers.pop("X-CSRF-Token", "")
        return client.request(
            method, path, data={**extra["form"], "csrf_token": token}, headers=headers
        )
    return client.request(method, path, json=extra.get("json"), headers=headers)


def _expect(caller: str, minimum: str) -> str:
    if caller == "anonymous":
        return "signin"
    return "allowed" if ORDER.index(caller) >= ORDER.index(minimum) else "forbidden"


def archive_bytes(client: TestClient) -> bytes:
    """A backup archive of the app's own state database, as an upload body."""
    import tempfile

    from qbt_rules.backup import create_backup

    app: Any = client.app
    with tempfile.TemporaryDirectory() as tmp:
        return create_backup(app.state.services.rules.state, Path(tmp)).read_bytes()


def _check(
    response: httpx2.Response, expected: str, page: bool, allowed: int | None = None
) -> None:
    if expected == "signin":
        assert response.status_code == (302 if page else 401), response.text
        if page:
            assert "login" in response.headers["Location"]
    elif expected == "forbidden":
        assert response.status_code == 403, response.text
    elif allowed is not None:
        assert response.status_code == allowed, response.text
    else:
        assert response.status_code < 400, response.text


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize(("method", "path", "minimum", "extra"), ROUTES)
def test_role_by_route_for_oidc_sessions(
    client: TestClient,
    idp: FakeIdP,
    caller: str,
    method: str,
    path: str,
    minimum: str,
    extra: dict[str, Any],
) -> None:
    headers: dict[str, str] = {}
    if caller != "anonymous":
        assert sign_in(client, idp, [f"qbtr-{caller}"]).status_code == 302
        headers["X-CSRF-Token"] = csrf(client)
    response = _call(client, method, path, extra, headers)
    _check(response, _expect(caller, minimum), bool(extra.get("page")), extra.get("allowed"))


@pytest.mark.parametrize("key_role", ORDER)
@pytest.mark.parametrize(
    ("method", "path", "minimum", "extra"), [r for r in ROUTES if not r[3].get("page")]
)
def test_role_by_route_for_the_api_key(
    make: Make,
    key_role: str,
    method: str,
    path: str,
    minimum: str,
    extra: dict[str, Any],
) -> None:
    client = make({"QBT_RULES_AUTH_API_KEY_ROLE": key_role})
    response = _call(client, method, path, extra, KEY)
    _check(response, _expect(key_role, minimum), page=False, allowed=extra.get("allowed"))


# Routes outside the matrix, each with why. Anything else the app serves must be in ROUTES.
NO_ROLE = {
    ("GET", "/healthz"): "liveness probe",
    ("GET", "/readyz"): "readiness probe",
    ("GET", "/api/health"): "health, no data",
    ("GET", "/api/version"): "version, no data",
    ("GET", "/login"): "the sign-in page",
    ("POST", "/login"): "the key form (CSRF-checked)",
    ("GET", "/login/oidc"): "starts an OIDC sign-in",
    ("GET", "/auth/callback"): "the provider's redirect back",
    ("POST", "/logout"): "sign-out (CSRF-checked)",
    ("GET", "/openapi.json"): "the schema",
    ("GET", "/docs"): "Swagger UI",
    ("GET", "/docs/oauth2-redirect"): "Swagger UI",
    ("GET", "/redoc"): "ReDoc",
}
# The API key only, never a session: test_metrics_take_the_key_only
KEY_ONLY = {("GET", "/metrics")}


def _app_routes(routes: Any) -> list[Any]:
    """Every route the app answers, in the order it tries them, routers' routes included."""
    found = []
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            found += _app_routes(included.routes)
        elif getattr(route, "methods", None):
            found.append(route)
    return found


def _route_for(app: Any, method: str, path: str) -> Any:
    from starlette.routing import Match

    scope = {"type": "http", "method": method, "path": path.partition("?")[0]}
    for route in _app_routes(app.routes):
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return route
    return None


def test_the_matrix_covers_every_route_the_app_serves(client: TestClient) -> None:
    """A route added without a line in ROUTES (or NO_ROLE, with its reason) fails here."""
    app: Any = client.app
    covered = {id(_route_for(app, method, path)) for method, path, _, _ in ROUTES}
    missing = [
        (method, route.path)
        for route in _app_routes(app.routes)
        for method in sorted(route.methods - {"HEAD"})
        if id(route) not in covered and (method, route.path) not in NO_ROLE.keys() | KEY_ONLY
    ]
    assert missing == [], "add these to ROUTES (with their role) or NO_ROLE (with why)"


def test_every_matrix_and_no_role_line_is_a_real_route(client: TestClient) -> None:
    app: Any = client.app
    for method, path, _, _ in ROUTES:
        assert _route_for(app, method, path) is not None, (method, path)
    served = {(m, r.path) for r in _app_routes(app.routes) for m in r.methods}
    assert (NO_ROLE.keys() | KEY_ONLY) <= served


@pytest.mark.parametrize(("method", "path"), sorted(NO_ROLE))
def test_the_no_role_routes_need_no_sign_in(client: TestClient, method: str, path: str) -> None:
    assert client.request(method, path).status_code not in (401, 403)


def test_a_wrong_key_is_401_on_every_api_route(client: TestClient) -> None:
    for method, path, _, extra in ROUTES:
        if not extra.get("page"):
            assert client.request(method, path, headers={"X-API-Key": "wrong"}).status_code == 401


def test_metrics_take_the_key_only(client: TestClient, idp: FakeIdP) -> None:
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=KEY).status_code == 200
    sign_in(client, idp, ["qbtr-admin"])
    assert client.get("/metrics").status_code == 401


def test_a_session_write_without_csrf_is_403(client: TestClient, idp: FakeIdP) -> None:
    sign_in(client, idp, ["qbtr-admin"])
    response = client.post("/api/execute")
    assert response.status_code == 403
    assert "CSRF" in response.json()["message"]
    entry = client.get("/api/audit").json()["entries"][0]
    assert (entry["action"], entry["detail"]["reason"]) == ("auth.denied", "no valid X-CSRF-Token")


def test_the_editor_is_read_only_below_editor(client: TestClient, idp: FakeIdP) -> None:
    sign_in(client, idp, ["qbtr-operator"])
    data = client.get("/api/rules/source").json()
    assert data["editable"] is False
    assert "editor role" in data["readonly_reason"]
    sign_in(client, idp, ["qbtr-editor"])
    assert client.get("/api/rules/source").json()["editable"] is True


def test_the_forbidden_page_still_shows_who_is_signed_in(client: TestClient, idp: FakeIdP) -> None:
    sign_in(client, idp, ["qbtr-viewer"])
    response = client.post("/jobs", data={"context": "weekly", "csrf_token": csrf(client)})
    assert response.status_code == 403
    assert "needs the operator role" in response.text
    assert "Sign out" in response.text


def test_the_ui_hides_the_start_form_below_operator(client: TestClient, idp: FakeIdP) -> None:
    sign_in(client, idp, ["qbtr-viewer"])
    page = client.get("/jobs").text
    assert 'class="start-form"' not in page
    assert "needs the operator role" in page


# -- signing in ----------------------------------------------------------------------------------


def test_an_oidc_sign_in_starts_a_session_with_sub_name_and_role(
    client: TestClient, idp: FakeIdP
) -> None:
    response = sign_in(
        client, idp, ["qbtr-operator", "qbtr-editor"], next_url="/jobs?status=failed"
    )
    assert response.status_code == 302
    assert response.headers["Location"] == "../jobs?status=failed"  # from /auth/callback
    me = client.get("/api/me").json()
    assert (me["sub"], me["name"], me["role"], me["via"]) == (
        "user-sub-1",
        "Test User",
        "editor",
        "oidc",
    )
    assert "Test User" in client.get("/").text


def test_no_matching_group_is_refused_not_viewer(client: TestClient, idp: FakeIdP) -> None:
    response = sign_in(client, idp, ["somebody-else"])
    assert "error=nogroup" in response.headers["Location"]
    assert client.get("/api/me").status_code == 401
    assert (
        "no group that has a role"
        in client.get(response.headers["Location"].replace("./", "/")).text
    )


@pytest.mark.parametrize(
    "claims",
    [{"iss": "https://evil.test/"}, {"aud": "other"}, {"nonce": "forged"}, {"exp": 1, "iat": 0}],
)
def test_a_bad_token_is_no_session(
    client: TestClient, idp: FakeIdP, claims: dict[str, Any]
) -> None:
    response = sign_in(client, idp, ["qbtr-admin"], **claims)
    assert "error=sso" in response.headers["Location"]
    assert client.get("/api/me").status_code == 401


def test_a_callback_with_a_forged_state_is_refused(client: TestClient, idp: FakeIdP) -> None:
    params = begin(client)
    idp.id_token = idp.token(idp.claims(params["nonce"], groups=["qbtr-admin"]))
    response = client.get("/auth/callback", params={"code": "c", "state": "forged"})
    assert "error=sso" in response.headers["Location"]
    assert idp.token_requests == []
    assert client.get("/api/me").status_code == 401


def test_a_callback_is_used_once(client: TestClient, idp: FakeIdP) -> None:
    params = begin(client)
    idp.id_token = idp.token(idp.claims(params["nonce"], groups=["qbtr-admin"]))
    query = {"code": "c", "state": params["state"]}
    assert client.get("/auth/callback", params=query).headers["Location"] == "../"
    client.cookies.clear()
    assert "error=sso" in client.get("/auth/callback", params=query).headers["Location"]


def test_two_tabs_signing_in_at_once_both_work(client: TestClient, idp: FakeIdP) -> None:
    first, second = begin(client), begin(client)
    for params in (first, second):
        idp.id_token = idp.token(idp.claims(params["nonce"], groups=["qbtr-viewer"]))
        response = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
        assert response.headers["Location"] == "../", params


def test_a_callback_from_another_browser_is_refused(make: Make, idp: FakeIdP) -> None:
    victim, attacker = make(), make()
    params = begin(attacker)
    idp.id_token = idp.token(idp.claims(params["nonce"], groups=["qbtr-admin"]))
    response = victim.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert "error=sso" in response.headers["Location"]
    assert victim.get("/api/me").status_code == 401


def test_sign_in_sanitises_next(client: TestClient, idp: FakeIdP) -> None:
    response = sign_in(client, idp, ["qbtr-viewer"], next_url="https://evil.test/x")
    assert response.headers["Location"] == "../x"


def test_the_session_lasts_session_hours(make: Make, idp: FakeIdP) -> None:
    import time

    client = make({"QBT_RULES_AUTH_SESSION_HOURS": "2"})
    before = time.time()
    sign_in(client, idp, ["qbtr-viewer"])
    app: Any = client.app
    import base64

    from itsdangerous import TimestampSigner

    cookie = client.cookies["qbt_rules_session"]
    data = json.loads(base64.b64decode(TimestampSigner(app.state.session_secret).unsign(cookie)))
    assert before + 2 * 3600 - 5 <= data["user"]["exp"] <= time.time() + 2 * 3600


def test_the_oidc_redirect_url_setting_is_sent(make: Make, idp: FakeIdP) -> None:
    client = make({"QBT_RULES_OIDC_REDIRECT_URL": "https://qbt.example/x/auth/callback"})
    assert begin(client)["redirect_uri"] == "https://qbt.example/x/auth/callback"


def test_the_redirect_url_follows_the_root_path(make: Make) -> None:
    client = make(root_path="/qbt")
    params = begin(client)
    assert params["redirect_uri"] == "https://testserver/qbt/auth/callback"


def test_logout_ends_the_session_and_goes_to_the_provider(client: TestClient, idp: FakeIdP) -> None:
    sign_in(client, idp, ["qbtr-viewer"])
    token = csrf(client)
    assert client.post("/logout", data={"csrf_token": "wrong"}).status_code == 303
    assert client.get("/api/me").status_code == 200  # a forged sign-out does nothing
    response = client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["Location"] == f"{ISSUER}end-session/?client_id={CLIENT_ID}"
    assert client.get("/api/me").status_code == 401


def test_logout_to_a_provider_on_another_host_is_a_page_that_goes_there(
    client: TestClient, idp: FakeIdP
) -> None:
    sign_in(client, idp, ["qbtr-viewer"])
    elsewhere = "https://logout.idp-other.test/end/"
    idp.adapter.register_uri(
        "GET",
        ISSUER.rstrip("/") + "/.well-known/openid-configuration",
        json={**idp.discovery(), "end_session_endpoint": elsewhere},
    )
    app: Any = client.app
    app.state.oidc._discovery = None  # read the provider's metadata again
    response = client.post("/logout", data={"csrf_token": csrf(client)})
    assert response.status_code == 200
    target = f"{elsewhere}?client_id={CLIENT_ID}"
    assert f'content="0; url={target}"' in response.text
    assert f'href="{target}"' in response.text
    assert client.get("/api/me").status_code == 401


def test_logout_after_the_key_form_stays_here(client: TestClient) -> None:
    key_form(client)
    response = client.post("/logout", data={"csrf_token": csrf(client)})
    assert response.headers["Location"] == "./login?signed_out=1"
    assert client.get("/api/me").status_code == 401


# -- the key form, the way back in ---------------------------------------------------------------


def test_the_key_form_gives_the_api_key_role(make: Make) -> None:
    client = make({"QBT_RULES_AUTH_API_KEY_ROLE": "operator"})
    assert key_form(client).status_code == 302
    me = client.get("/api/me").json()
    assert (me["sub"], me["role"], me["via"]) == ("api-key", "operator", "key")


@pytest.mark.parametrize(
    "env",
    [
        {"QBT_RULES_OIDC_GROUP_ROLES": "qbtr-admin=superuser"},
        {"QBT_RULES_OIDC_ISSUER": "http://idp.test/"},
        {"QBT_RULES_OIDC_CLIENT_ID": ""},
        {"QBT_RULES_OIDC_GROUP_ROLES": ""},
    ],
)
def test_wrong_oidc_settings_leave_the_key_form_working(make: Make, env: dict[str, str]) -> None:
    client = make(env)
    page = client.get("/login").text
    assert "Sign in with your identity provider" not in page
    assert 'name="key"' in page
    assert key_form(client).status_code == 302
    assert client.get("/api/me").json()["role"] == "admin"
    assert client.get("/login/oidc").headers["Location"].endswith("error=sso_off")
    assert any(
        "OIDC sign-in is off" in p for p in client.get("/api/health").json()["config_problems"]
    )


def test_an_unreachable_provider_leaves_the_key_form_working(
    client: TestClient, idp: FakeIdP
) -> None:
    import requests

    idp.adapter.register_uri(
        "GET", ISSUER.rstrip("/") + "/.well-known/openid-configuration", exc=requests.ConnectTimeout
    )
    assert "error=sso" in client.get("/login/oidc").headers["Location"]
    assert key_form(client).status_code == 302


def test_key_login_off_hides_and_refuses_the_form(make: Make) -> None:
    client = make({"QBT_RULES_AUTH_KEY_LOGIN": "false"})
    page = client.get("/login").text
    assert 'name="key"' not in page
    assert "Sign in with your identity provider" in page
    response = client.post("/login", data={"key": API_KEY, "next": "/", "csrf_token": "x"})
    assert "error=off" in response.headers["Location"]
    assert client.get("/api/me").status_code == 401
    # ?key= on a page no longer signs in; the key is still a service identity on the API
    assert "login" in client.get(f"/?key={API_KEY}").headers["Location"]
    assert client.get("/api/me", headers=KEY).json()["via"] == "api-key"


def test_a_key_form_session_ends_when_the_api_key_changes(make: Make, state_dir: Path) -> None:
    client = make()
    key_form(client)
    assert client.get("/api/me").status_code == 200
    cookies = client.cookies
    other = make({"QBT_RULES_SERVER_API_KEY": "test-api-key-12345-rotated"})
    other.cookies = cookies
    assert other.get("/api/me").status_code == 401


@pytest.mark.parametrize(
    ("env", "after"),
    [
        ({"QBT_RULES_AUTH_KEY_LOGIN": "false"}, None),
        ({"QBT_RULES_AUTH_API_KEY_ROLE": "viewer"}, "viewer"),
    ],
)
def test_a_key_form_session_follows_todays_settings(
    make: Make, env: dict[str, str], after: str | None
) -> None:
    client = make()
    key_form(client)
    assert client.get("/api/me").json()["role"] == "admin"
    restarted = make(env)
    restarted.cookies = client.cookies
    response = restarted.get("/api/me")
    assert (response.json()["role"] if response.status_code == 200 else None) == after


def test_an_oidc_session_ends_when_oidc_is_turned_off(make: Make, idp: FakeIdP) -> None:
    client = make()
    sign_in(client, idp, ["qbtr-admin"])
    restarted = make({"QBT_RULES_OIDC_ISSUER": ""})
    restarted.cookies = client.cookies
    assert restarted.get("/api/me").status_code == 401


def test_a_page_with_x_api_key_keeps_its_session(client: TestClient, db: StateDB) -> None:
    for _ in range(3):
        assert client.get("/", headers=KEY).status_code == 200
    assert [e["action"] for e in _audit(db)] == ["auth.login"]


def test_sessions_survive_a_restart_with_the_generated_key(
    make: Make, idp: FakeIdP, state_dir: Path
) -> None:
    client = make()
    sign_in(client, idp, ["qbtr-viewer"])
    assert (state_dir / "session.key").exists()
    again = make()
    again.cookies = client.cookies
    assert again.get("/api/me").json()["sub"] == "user-sub-1"


def test_the_session_secret_is_not_the_api_key(client: TestClient) -> None:
    app: Any = client.app
    assert API_KEY not in app.state.session_secret


# -- the audit log -------------------------------------------------------------------------------


def _audit(db: StateDB) -> list[dict[str, Any]]:
    return list(reversed(db.audit_entries(limit=200)))


def test_sign_in_denial_write_and_sign_out_are_audited(
    client: TestClient, idp: FakeIdP, db: StateDB
) -> None:
    sign_in(client, idp, ["qbtr-viewer"])
    token = csrf(client)
    assert client.post("/api/execute", headers={"X-CSRF-Token": token}).status_code == 403
    client.post("/logout", data={"csrf_token": token})
    sign_in(client, idp, ["qbtr-operator"])
    assert client.post("/api/execute", headers={"X-CSRF-Token": csrf(client)}).status_code == 202
    sign_in(client, idp, ["nobody"])
    entries = _audit(db)
    summary = [
        (e["actor"], e["action"], e["target"], (e["detail"] or {}).get("role")) for e in entries
    ]
    assert summary == [
        ("user-sub-1", "auth.login", "GET /auth/callback", "viewer"),
        ("user-sub-1", "auth.denied", "POST /api/execute", "viewer"),
        ("user-sub-1", "auth.logout", "POST /logout", "viewer"),
        ("user-sub-1", "auth.login", "GET /auth/callback", "operator"),
        ("user-sub-1", "http.write", "POST /api/execute", "operator"),
        ("user-sub-1", "auth.login_denied", "GET /auth/callback", ""),
    ]
    assert entries[1]["detail"]["needs"] == "operator"
    assert entries[4]["detail"]["status"] == 202
    assert all(e["created_at"] for e in entries)


def test_key_writes_and_failures_are_audited(client: TestClient, db: StateDB) -> None:
    etag = client.get("/api/rules/source", headers=KEY).headers["ETag"]
    client.put(
        "/api/rules/source", json={"content": RULES + "\n"}, headers={**KEY, "If-Match": etag}
    )
    client.get("/api/jobs", headers={"X-API-Key": "wrong-guess"})
    key_form(client, "another-wrong-guess")
    key_form(client)
    actions = [(e["actor"], e["action"], e["target"]) for e in _audit(db)]
    assert actions == [
        ("api-key:api-key", "http.write", "PUT /api/rules/source"),
        ("anonymous", "auth.login_failed", "GET /api/jobs"),
        ("anonymous", "auth.login_failed", "POST /login"),
        ("api-key:key", "auth.login", "POST /login"),
    ]


def test_a_failed_write_is_audited_with_its_status(client: TestClient, db: StateDB) -> None:
    client.put(
        "/api/rules/source", json={"content": "rules: [\n"}, headers={**KEY, "If-Match": '"1"'}
    )
    (entry,) = _audit(db)
    assert entry["detail"] == {"role": "admin", "status": 422}


def test_reads_and_validate_are_not_audited(client: TestClient, db: StateDB) -> None:
    client.get("/api/jobs", headers=KEY)
    client.get("/api/rules", headers=KEY)
    client.post("/api/rules/validate", json={"content": RULES}, headers=KEY)
    assert _audit(db) == []


def test_failed_sign_ins_are_throttled(client: TestClient, db: StateDB) -> None:
    from qbt_rules.auth import FailureThrottle

    app: Any = client.app
    app.state.failure_throttle = FailureThrottle(limit=3)
    for _ in range(10):
        assert client.get("/api/jobs", headers={"X-API-Key": "wrong"}).status_code == 401
    assert len(_audit(db)) == 3


def test_the_throttle_opens_again_after_its_window() -> None:
    from qbt_rules.auth import FailureThrottle

    throttle = FailureThrottle(limit=1, window=60)
    assert [throttle.allow(0), throttle.allow(1), throttle.allow(61)] == [True, False, True]


def test_no_secret_reaches_the_audit_log(client: TestClient, idp: FakeIdP, db: StateDB) -> None:
    key_form(client)
    client.get(f"/?key={API_KEY}")
    client.get("/api/jobs?key=wrong-guess-in-the-url")
    sign_in(client, idp, ["qbtr-admin"])
    sign_in(client, idp, ["qbtr-admin"], nonce="forged")
    client.post("/api/execute", headers={"X-CSRF-Token": csrf(client)})
    text = json.dumps(_audit(db))
    for secret in (
        API_KEY,
        CLIENT_SECRET,
        "wrong-guess-in-the-url",
        "fixture-code",
        "fixture-access-token",
    ):
        assert secret not in text
    assert "eyJ" not in text  # no JWT


def test_the_audit_route_pages(client: TestClient, db: StateDB) -> None:
    for _ in range(3):
        client.post("/api/execute", headers=KEY)
    data = client.get("/api/audit?limit=2&offset=1", headers=KEY).json()
    assert (data["total"], data["limit"], data["offset"], len(data["entries"])) == (3, 2, 1, 2)
    assert data["entries"][0]["id"] > data["entries"][1]["id"]
    assert client.get("/api/audit?limit=999", headers=KEY).json()["limit"] == 200


# -- the session cookie --------------------------------------------------------------------------


def _session_cookie(response: httpx2.Response) -> str:
    (cookie,) = [c for c in response.headers.get_list("set-cookie") if "qbt_rules_session" in c]
    return cookie.lower()


def test_the_session_cookie_is_https_only(client: TestClient) -> None:
    cookie = _session_cookie(key_form(client))
    assert "; secure" in cookie
    assert "httponly" in cookie
    assert "samesite=lax" in cookie


def test_a_sign_in_over_plain_http_says_why_it_fails(make: Make) -> None:
    client = make()
    client.base_url = httpx2.URL("http://qbt.lan")
    response = key_form(client)
    assert "error=csrf" in response.headers["Location"]
    page = client.get("/login?error=csrf").text
    assert "QBT_RULES_AUTH_SECURE_COOKIE" in page
    client.base_url = httpx2.URL("http://localhost")
    assert "QBT_RULES_AUTH_SECURE_COOKIE" not in client.get("/login?error=csrf").text


def test_the_plain_http_hint_trusts_a_proxys_forwarded_scheme(make: Make) -> None:
    # A proxy that ends TLS and says so (X-Forwarded-Proto), when uvicorn doesn't trust it
    client = make()
    client.base_url = httpx2.URL("http://qbt.lan")
    for header in ("X-Forwarded-Proto", "X-Forwarded-Scheme"):
        page = client.get("/login?error=csrf", headers={header: "https"}).text
        assert "QBT_RULES_AUTH_SECURE_COOKIE" not in page, header
    page = client.get("/login?error=csrf", headers={"Forwarded": "for=192.0.2.1;proto=https"}).text
    assert "QBT_RULES_AUTH_SECURE_COOKIE" not in page
    # A proxy that forwards plain http (or names it first) leaves the hint on
    for headers in (
        {"X-Forwarded-Proto": "http"},
        {"X-Forwarded-Proto": "http, https"},
        {"Forwarded": "for=192.0.2.1;proto=http"},
    ):
        page = client.get("/login?error=csrf", headers=headers).text
        assert "QBT_RULES_AUTH_SECURE_COOKIE" in page, headers


def test_the_plain_http_hint_only_says_what_is_true(make: Make) -> None:
    # A proxy that ends TLS and says nothing looks like plain http: the hint is conditional
    client = make()
    client.base_url = httpx2.URL("http://qbt.lan")
    page = client.get("/login?error=csrf").text
    assert "If this address starts with http://" in page
    assert "This page came over plain http" not in page


def test_auth_secure_cookie_false_allows_plain_http(make: Make) -> None:
    client = make({"QBT_RULES_AUTH_SECURE_COOKIE": "false"})
    client.base_url = httpx2.URL("http://testserver")
    assert "; secure" not in _session_cookie(key_form(client))
    assert client.get("/api/me").status_code == 200


# -- the old editor hides what the role can't use ------------------------------------------------


@pytest.mark.parametrize(
    ("role", "config_tab", "dry_run"),
    [
        ("viewer", False, False),
        ("operator", False, True),
        ("editor", False, True),
        ("admin", True, True),
    ],
)
def test_the_editor_shows_the_config_tab_and_dry_run_by_role(
    client: TestClient, idp: FakeIdP, role: str, config_tab: bool, dry_run: bool
) -> None:
    sign_in(client, idp, [f"qbtr-{role}"])
    page = client.get("/rules/edit").text
    assert ('id="tab-config"' in page) is config_tab
    assert ('id="btn-dryrun"' in page) is dry_run
    assert ("config: null" not in page) is config_tab
    assert ("execute: null" not in page) is dry_run


# -- security headers ----------------------------------------------------------------------------


def test_security_headers_on_pages_and_json(client: TestClient) -> None:
    key_form(client)
    for path in ("/", "/api/jobs", "/login", "/healthz"):
        headers = client.get(path).headers
        csp = headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in csp
        assert "script-src 'self' 'nonce-" in csp
        assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Referrer-Policy"] == "no-referrer"
    assert (
        "form-action 'self' https://idp.test" in client.get("/").headers["Content-Security-Policy"]
    )


def test_every_inline_script_carries_this_responses_nonce(client: TestClient) -> None:
    key_form(client)
    for path in ("/rules", "/rules/edit", "/jobs"):
        response = client.get(path)
        nonce = re.search(r"'nonce-([^']+)'", response.headers["Content-Security-Policy"])
        assert nonce is not None
        scripts = re.findall(r"<script([^>]*)>", response.text)
        assert scripts, path
        for attrs in scripts:
            assert f'nonce="{nonce.group(1)}"' in attrs, (path, attrs)
        assert not re.search(r"\son[a-z]+=", response.text), path  # no inline handlers
    first = client.get("/jobs").headers["Content-Security-Policy"]
    assert first != client.get("/jobs").headers["Content-Security-Policy"]
