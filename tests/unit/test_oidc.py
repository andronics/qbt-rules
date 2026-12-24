"""OIDC sign-in (oidc.py, record 0013) against a fake provider: no network.

Every bad token is refused: a wrong signature, issuer or audience, an expired token, a wrong
nonce or state, an unknown key, alg none and HS256; and a user in no group gets no role.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import jwt
import pytest
import requests

from qbt_rules import oidc
from qbt_rules.config import ROLES
from tests.unit.fake_idp import CLIENT_ID, CLIENT_SECRET, GROUP_ROLES, ISSUER, FakeIdP


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


@pytest.fixture
def provider(idp: FakeIdP) -> oidc.Provider:
    return idp.provider()


def _pending(provider: oidc.Provider) -> tuple[str, dict[str, Any]]:
    url, pending = provider.begin("https://qbt.test/auth/callback")
    return url, pending


def _finish(
    idp: FakeIdP, provider: oidc.Provider, token: str, pending: dict[str, Any] | None = None
) -> dict[str, Any]:
    if pending is None:
        _, pending = _pending(provider)
    idp.id_token = token
    return provider.finish(pending, {"code": "c", "state": pending["state"]})


def _b64(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


# -- the authorization request -------------------------------------------------------------------


def test_begin_uses_pkce_s256_state_and_nonce(provider: oidc.Provider) -> None:
    from hashlib import sha256
    from urllib.parse import parse_qs, urlsplit

    url, pending = _pending(provider)
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith(ISSUER + "authorize/?")
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["scope"] == "openid profile email groups"
    assert query["state"] == pending["state"]
    assert query["nonce"] == pending["nonce"]
    assert query["code_challenge_method"] == "S256"
    expected = base64.urlsafe_b64encode(sha256(pending["verifier"].encode()).digest())
    assert query["code_challenge"] == expected.rstrip(b"=").decode()
    assert "verifier" not in url and pending["verifier"] not in url
    # Fresh each time
    assert _pending(provider)[1]["state"] != pending["state"]


def test_nothing_is_fetched_until_a_sign_in(idp: FakeIdP) -> None:
    idp.provider()
    assert idp.adapter.call_count == 0


def test_openid_is_always_asked_for(idp: FakeIdP) -> None:
    provider = idp.provider()
    provider.settings = oidc.Settings(
        ISSUER, CLIENT_ID, provider.settings.client_secret, "email", "groups"
    )
    url, _ = _pending(provider)
    assert "scope=openid+email" in url


def test_a_discovery_naming_another_issuer_is_refused(idp: FakeIdP) -> None:
    idp.adapter.register_uri(
        "GET",
        ISSUER.rstrip("/") + "/.well-known/openid-configuration",
        json={**idp.discovery(), "issuer": "https://evil.test/"},
    )
    with pytest.raises(oidc.OIDCError, match="another issuer"):
        idp.provider().begin("https://qbt.test/auth/callback")


def test_a_plain_http_endpoint_is_refused(idp: FakeIdP) -> None:
    idp.adapter.register_uri(
        "GET",
        ISSUER.rstrip("/") + "/.well-known/openid-configuration",
        json={**idp.discovery(), "token_endpoint": "http://idp.test/token/"},
    )
    with pytest.raises(oidc.OIDCError, match="no https token_endpoint"):
        idp.provider().begin("https://qbt.test/auth/callback")


def test_an_unreachable_provider_is_an_oidc_error(idp: FakeIdP) -> None:
    idp.adapter.register_uri(
        "GET",
        ISSUER.rstrip("/") + "/.well-known/openid-configuration",
        exc=requests.ConnectTimeout,
    )
    with pytest.raises(oidc.OIDCError, match="ConnectTimeout"):
        idp.provider().begin("https://qbt.test/auth/callback")


# -- the token -----------------------------------------------------------------------------------


def test_a_good_rs256_token(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    claims = _finish(idp, provider, idp.token(idp.claims(pending["nonce"])), pending)
    assert claims["sub"] == "user-sub-1"
    request = idp.token_requests[0]
    body = dict(p.split("=", 1) for p in request.text.split("&"))
    assert body["grant_type"] == "authorization_code"
    assert body["code_verifier"] == pending["verifier"]
    assert body["redirect_uri"] == "https%3A%2F%2Fqbt.test%2Fauth%2Fcallback"
    # client_secret_basic: in the header, never the body
    assert "client_secret" not in body
    assert request.headers["Authorization"].startswith("Basic ")


def test_a_good_es256_token(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    token = idp.token(idp.claims(pending["nonce"]), key="ec", kid="ec-1")
    assert _finish(idp, provider, token, pending)["sub"] == "user-sub-1"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"iss": "https://evil.test/"}, "another issuer"),
        ({"aud": "someone-else"}, "another client"),
        ({"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}, "expired"),
        ({"nonce": "not-this-one"}, "nonce"),
        ({"nonce": None}, "nonce"),
        ({"sub": None}, "not valid"),
        ({"aud": [CLIENT_ID, "other"]}, "azp"),
    ],
)
def test_a_bad_claim_is_refused(
    idp: FakeIdP, provider: oidc.Provider, changes: dict[str, Any], message: str
) -> None:
    _, pending = _pending(provider)
    token = idp.token(idp.claims(pending["nonce"], **changes))
    with pytest.raises(oidc.OIDCError, match=message):
        _finish(idp, provider, token, pending)


def test_several_audiences_with_our_azp_pass(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    token = idp.token(idp.claims(pending["nonce"], aud=[CLIENT_ID, "other"], azp=CLIENT_ID))
    assert _finish(idp, provider, token, pending)["azp"] == CLIENT_ID


def test_a_bad_signature_is_refused(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    # Signed by a key the provider doesn't hold, under its kid
    token = idp.token(idp.claims(pending["nonce"]), key="other", kid="rsa-1")
    with pytest.raises(oidc.OIDCError, match="signature"):
        _finish(idp, provider, token, pending)


def test_a_tampered_payload_is_refused(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    header, _, signature = idp.token(idp.claims(pending["nonce"])).split(".")
    forged = _b64(idp.claims(pending["nonce"], sub="admin-sub"))
    with pytest.raises(oidc.OIDCError, match="signature"):
        _finish(idp, provider, f"{header}.{forged}.{signature}", pending)


def test_alg_none_is_refused_before_any_key(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    token = f"{_b64({'alg': 'none', 'kid': 'rsa-1'})}.{_b64(idp.claims(pending['nonce']))}."
    with pytest.raises(oidc.OIDCError, match="algorithm is not allowed"):
        _finish(idp, provider, token, pending)
    assert idp.jwks_fetches == 0


def test_hs256_with_the_client_secret_is_refused(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    token = jwt.encode(idp.claims(pending["nonce"]), CLIENT_SECRET, algorithm="HS256")
    with pytest.raises(oidc.OIDCError, match="algorithm is not allowed"):
        _finish(idp, provider, token, pending)


def test_an_rs256_header_on_an_ec_kid_is_refused(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    token = idp.token(idp.claims(pending["nonce"]), key="rsa", kid="ec-1")
    with pytest.raises(oidc.OIDCError, match="does not publish"):
        _finish(idp, provider, token, pending)


def test_an_unknown_kid_refetches_the_keys_once_then_refuses(
    idp: FakeIdP, provider: oidc.Provider
) -> None:
    _, pending = _pending(provider)
    token = idp.token(idp.claims(pending["nonce"]), kid="rotated-away")
    with pytest.raises(oidc.OIDCError, match="does not publish"):
        _finish(idp, provider, token, pending)
    assert idp.jwks_fetches == 2


def test_a_rotated_key_is_found_by_the_refetch(idp: FakeIdP, provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    _finish(idp, provider, idp.token(idp.claims(pending["nonce"])), pending)  # caches the JWKS
    idp.published = [{**idp.published[0], "kid": "rsa-2"}]
    _, pending = _pending(provider)
    claims = _finish(idp, provider, idp.token(idp.claims(pending["nonce"]), kid="rsa-2"), pending)
    assert claims["sub"] == "user-sub-1"
    assert idp.jwks_fetches == 2


def test_a_not_a_jwt_is_refused(idp: FakeIdP, provider: oidc.Provider) -> None:
    with pytest.raises(oidc.OIDCError, match="not a JWT"):
        _finish(idp, provider, "not-a-token")


# -- the callback --------------------------------------------------------------------------------


def test_a_wrong_state_is_refused_before_the_code_is_used(
    idp: FakeIdP, provider: oidc.Provider
) -> None:
    _, pending = _pending(provider)
    with pytest.raises(oidc.OIDCError, match="state"):
        provider.finish(pending, {"code": "c", "state": "forged"})
    assert idp.token_requests == []


@pytest.mark.parametrize("pending", [None, {}, {"state": 1}])
def test_no_sign_in_started_is_refused(provider: oidc.Provider, pending: Any) -> None:
    with pytest.raises(oidc.OIDCError, match="No sign-in"):
        provider.finish(pending, {"code": "c", "state": "s"})


def test_a_stale_sign_in_is_refused(provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    pending["created"] -= oidc.PENDING_SECONDS + 1
    with pytest.raises(oidc.OIDCError, match="too long"):
        provider.finish(pending, {"code": "c", "state": pending["state"]})


def test_the_providers_error_is_reported(provider: oidc.Provider) -> None:
    _, pending = _pending(provider)
    with pytest.raises(oidc.OIDCError, match="access_denied"):
        provider.finish(pending, {"error": "access_denied", "state": pending["state"]})


def test_a_refused_code_is_reported_without_the_body(idp: FakeIdP, provider: oidc.Provider) -> None:
    idp.token_status = 400
    _, pending = _pending(provider)
    with pytest.raises(oidc.OIDCError, match=r"HTTP 400\)$"):
        _finish(idp, provider, idp.token(idp.claims(pending["nonce"])), pending)


def test_groups_come_from_userinfo_when_the_id_token_has_none(
    idp: FakeIdP, provider: oidc.Provider
) -> None:
    idp.userinfo = {"sub": "user-sub-1", "groups": ["qbtr-admin"]}
    _, pending = _pending(provider)
    claims = _finish(idp, provider, idp.token(idp.claims(pending["nonce"], groups=None)), pending)
    assert claims["groups"] == ["qbtr-admin"]


def test_userinfo_for_another_sub_is_ignored(idp: FakeIdP, provider: oidc.Provider) -> None:
    idp.userinfo = {"sub": "someone-else", "groups": ["qbtr-admin"]}
    _, pending = _pending(provider)
    claims = _finish(idp, provider, idp.token(idp.claims(pending["nonce"], groups=None)), pending)
    assert "groups" not in claims


def test_end_session_url(provider: oidc.Provider) -> None:
    assert provider.end_session_url() == f"{ISSUER}end-session/?client_id={CLIENT_ID}"


# -- groups to roles -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("groups", "role"),
    [
        (["qbtr-viewer"], "viewer"),
        (["qbtr-viewer", "qbtr-editor"], "editor"),
        (["qbtr-admin", "qbtr-operator"], "admin"),
        (["qbtr-operator", "other"], "operator"),
        (["other"], None),
        ([], None),
        (["QBTR-ADMIN"], None),  # group names are exact
    ],
)
def test_the_highest_matching_role_wins_and_no_match_is_none(
    groups: list[str], role: str | None
) -> None:
    assert oidc.role_for(groups, GROUP_ROLES, ROLES) == role


def test_groups_of() -> None:
    assert oidc.groups_of({"groups": ["a", "b"]}, "groups") == ["a", "b"]
    assert oidc.groups_of({"groups": "a"}, "groups") == ["a"]
    assert oidc.groups_of({"groups": {"a": 1}}, "groups") == []
    assert oidc.groups_of({}, "groups") == []
    assert oidc.groups_of({"roles": ["x"]}, "roles") == ["x"]


def test_display_name() -> None:
    assert oidc.display_name({"name": " Ann ", "sub": "s"}) == "Ann"
    assert oidc.display_name({"preferred_username": "ann", "sub": "s"}) == "ann"
    assert oidc.display_name({"sub": "s"}) == "s"
