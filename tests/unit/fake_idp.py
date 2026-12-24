"""A fake OIDC provider for the tests: no network, keys generated per test run.

``FakeIdP`` answers discovery, the JWKS, the token and userinfo endpoints through a
requests-mock adapter mounted on its own ``requests.Session``, which ``provider()`` hands to
``oidc.Provider``. ``sign_in`` drives a TestClient through ``/login/oidc`` and
``/auth/callback`` as a browser would. Every key and secret here is a generated test fixture.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
import requests
import requests_mock
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from interpose.secret import Secret

from qbt_rules import oidc

ISSUER = "https://idp.test/application/o/qbt-rules/"
CLIENT_ID = "qbt-rules-test-client"
# A generated fixture, not a secret
CLIENT_SECRET = "fixture-client-secret-" + "0" * 16
# Stephen's groups (2026-12-24): exactly these four
GROUP_ROLES = (
    ("qbtr-viewer", "viewer"),
    ("qbtr-operator", "operator"),
    ("qbtr-editor", "editor"),
    ("qbtr-admin", "admin"),
)
GROUP_ROLES_ENV = ",".join(f"{g}={r}" for g, r in GROUP_ROLES)


def _jwk(public: Any, kid: str, alg: str) -> dict[str, Any]:
    data: dict[str, Any] = jwt.algorithms.get_default_algorithms()[alg].to_jwk(public, as_dict=True)
    return {**data, "kid": kid, "use": "sig", "alg": alg}


class FakeIdP:
    def __init__(self) -> None:
        self.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.ec = ec.generate_private_key(ec.SECP256R1())
        self.published = [
            _jwk(self.rsa.public_key(), "rsa-1", "RS256"),
            _jwk(self.ec.public_key(), "ec-1", "ES256"),
        ]
        self.jwks_fetches = 0
        self.token_requests: list[Any] = []
        # What the token endpoint answers: set by sign_in, or by a test
        self.id_token: str | None = None
        self.token_status = 200
        self.userinfo: dict[str, Any] | None = None
        self.adapter = requests_mock.Adapter()
        self.adapter.register_uri(
            "GET", ISSUER.rstrip("/") + "/.well-known/openid-configuration", json=self.discovery()
        )
        self.adapter.register_uri("GET", ISSUER + "jwks/", json=self._jwks)
        self.adapter.register_uri("POST", ISSUER + "token/", json=self._token)
        self.adapter.register_uri("GET", ISSUER + "userinfo/", json=self._userinfo)
        self.http = requests.Session()
        self.http.mount("https://idp.test/", self.adapter)

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": ISSUER,
            "authorization_endpoint": ISSUER + "authorize/",
            "token_endpoint": ISSUER + "token/",
            "jwks_uri": ISSUER + "jwks/",
            "userinfo_endpoint": ISSUER + "userinfo/",
            "end_session_endpoint": ISSUER + "end-session/",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        }

    def _jwks(self, request: Any, context: Any) -> dict[str, Any]:
        self.jwks_fetches += 1
        return {"keys": self.published}

    def _token(self, request: Any, context: Any) -> dict[str, Any]:
        self.token_requests.append(request)
        context.status_code = self.token_status
        return {"id_token": self.id_token, "access_token": "fixture-access-token"}

    def _userinfo(self, request: Any, context: Any) -> dict[str, Any]:
        return self.userinfo or {}

    def provider(self, group_claim: str = "groups") -> oidc.Provider:
        return oidc.Provider(
            oidc.Settings(
                issuer=ISSUER,
                client_id=CLIENT_ID,
                client_secret=Secret(CLIENT_SECRET),
                scopes="openid profile email groups",
                group_claim=group_claim,
            ),
            http=self.http,
        )

    def claims(self, expected_nonce: str, **changes: Any) -> dict[str, Any]:
        now = int(time.time())
        base: dict[str, Any] = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "user-sub-1",
            "name": "Test User",
            "iat": now,
            "exp": now + 300,
            "nonce": expected_nonce,
            "groups": ["qbtr-viewer"],
        }
        base.update(changes)
        return {k: v for k, v in base.items() if v is not None}

    def token(
        self, claims: dict[str, Any], key: str = "rsa", kid: str | None = "rsa-1", **header: Any
    ) -> str:
        alg = {"rsa": "RS256", "ec": "ES256"}.get(key, "RS256")
        signing: Any = {"rsa": self.rsa, "ec": self.ec}.get(key)
        if key == "other":
            signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        headers = {"kid": kid, **header} if kid else dict(header)
        return jwt.encode(claims, signing, algorithm=alg, headers=headers)


def begin(client: TestClient, next_url: str = "/") -> dict[str, str]:
    """GET /login/oidc: the authorization request's parameters."""
    response = client.get("/login/oidc", params={"next": next_url})
    assert response.status_code == 302, response.text
    url = urlsplit(response.headers["Location"])
    assert url.netloc == "idp.test"
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def sign_in(
    client: TestClient,
    idp: FakeIdP,
    groups: list[str] | None = None,
    next_url: str = "/",
    **claims: Any,
) -> httpx2.Response:
    """A whole OIDC sign-in; returns the callback's response."""
    params = begin(client, next_url)
    idp.id_token = idp.token(
        idp.claims(
            params["nonce"], groups=groups if groups is not None else ["qbtr-viewer"], **claims
        )
    )
    return client.get("/auth/callback", params={"code": "fixture-code", "state": params["state"]})
