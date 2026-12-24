"""OIDC sign-in (records 0010 and 0013): the authorization code flow with PKCE, our own.

``Provider.begin`` gives the provider's authorization URL and the pending sign-in (``state``,
``nonce``, the PKCE verifier) that the session keeps; ``Provider.finish`` checks the callback
against it, redeems the code at the token endpoint and verifies the ID token: the signature
against the issuer's JWKS, ``iss``, ``aud`` (and ``azp``), ``exp``, ``iat`` and ``nonce``.

The algorithms are an allow-list of ours (RS256, ES256), never the token header's: ``none``,
HS256 and anything else is refused before a key is looked up. Discovery and the JWKS are
fetched with ``requests`` and a timeout on the first sign-in, never at import or start, and
cached; an unknown ``kid`` refetches the JWKS once (the provider rotated its keys). Errors are
``OIDCError``, whose message is safe to log: never a token, a code or the client secret.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import jwt
import requests
from interpose.secret import Secret

logger = logging.getLogger(__name__)

ALGORITHMS = ("RS256", "ES256")
# The key type each allowed algorithm needs: an RSA key never verifies an ES256 header
_KEY_TYPES = {"RS256": "RSA", "ES256": "EC"}
TIMEOUT = 10.0
CACHE_SECONDS = 3600
# Clock skew allowed between us and the provider on exp and iat
LEEWAY = 60
# A sign-in not finished in this long is refused (the pending state in the session)
PENDING_SECONDS = 600


class OIDCError(Exception):
    """A sign-in that can't go on. The message is safe to log and names no secret."""


@dataclass(frozen=True)
class Settings:
    issuer: str
    client_id: str
    client_secret: Secret
    scopes: str
    group_claim: str


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _secure(url: object, issuer: str) -> bool:
    """https, or plain http only when the issuer itself is a local http URL (a test provider):
    the client secret and the code travel to these endpoints"""
    if not isinstance(url, str):
        return False
    if url.startswith("https://"):
        return True
    from urllib.parse import urlsplit

    from qbt_rules.config import LOCAL_HOSTS

    local = urlsplit(issuer).scheme == "http" and urlsplit(issuer).hostname in LOCAL_HOSTS
    return local and url.startswith("http://")


def _same_issuer(a: str, b: str) -> bool:
    # authentik's issuer ends in "/"; a configured one may not
    return a.rstrip("/") == b.rstrip("/")


class Provider:
    """One OIDC provider. Thread-safe: the routes run in the thread pool."""

    def __init__(
        self,
        settings: Settings,
        http: requests.Session | None = None,
        clock: Any = time.time,
    ) -> None:
        self.settings = settings
        self.http = http or requests.Session()
        self.clock = clock
        self._lock = threading.Lock()
        self._discovery: tuple[float, dict[str, Any]] | None = None
        self._jwks: tuple[float, jwt.PyJWKSet] | None = None

    # -- the provider's documents -----------------------------------------------------------------

    def _get(self, url: str, what: str) -> dict[str, Any]:
        try:
            response = self.http.get(url, timeout=TIMEOUT)
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as e:
            raise OIDCError(f"Could not read the provider's {what}: {type(e).__name__}") from None
        if not isinstance(data, dict):
            raise OIDCError(f"The provider's {what} is not a JSON object")
        return data

    def discovery(self) -> dict[str, Any]:
        with self._lock:
            if self._discovery and self.clock() - self._discovery[0] < CACHE_SECONDS:
                return self._discovery[1]
        url = self.settings.issuer.rstrip("/") + "/.well-known/openid-configuration"
        doc = self._get(url, "discovery document")
        if not _same_issuer(str(doc.get("issuer", "")), self.settings.issuer):
            raise OIDCError("The discovery document names another issuer than oidc.issuer")
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not _secure(doc.get(name), self.settings.issuer):
                raise OIDCError(f"The discovery document has no https {name}")
        with self._lock:
            self._discovery = (self.clock(), doc)
        return doc

    def _keys(self, refresh: bool = False) -> jwt.PyJWKSet:
        with self._lock:
            if not refresh and self._jwks and self.clock() - self._jwks[0] < CACHE_SECONDS:
                return self._jwks[1]
        data = self._get(self.discovery()["jwks_uri"], "keys (JWKS)")
        try:
            keys = jwt.PyJWKSet.from_dict(data)
        except jwt.PyJWTError:
            raise OIDCError("The provider's JWKS holds no usable key") from None
        with self._lock:
            self._jwks = (self.clock(), keys)
        return keys

    def _key(self, kid: str | None, alg: str) -> Any:
        """The signing key for ``kid``, refetching the JWKS once when it isn't there."""
        for refresh in (False, True):
            keys = self._keys(refresh=refresh)
            matching = [
                k
                for k in keys.keys
                if k.key_type == _KEY_TYPES[alg]
                and (kid is None or k.key_id == kid)
                and k.public_key_use in (None, "sig")
            ]
            if kid is None and len(matching) > 1:
                raise OIDCError("The ID token names no key (kid) and the JWKS has several")
            if matching:
                return matching[0].key
        raise OIDCError("The ID token is signed with a key the provider does not publish")

    # -- the flow ---------------------------------------------------------------------------------

    def begin(self, redirect_uri: str) -> tuple[str, dict[str, Any]]:
        """The authorization URL to send the browser to, and the pending sign-in to keep."""
        doc = self.discovery()
        verifier = _b64(secrets.token_bytes(48))
        pending = {
            "state": _b64(secrets.token_bytes(24)),
            "nonce": _b64(secrets.token_bytes(24)),
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "created": int(self.clock()),
        }
        scopes = self.settings.scopes.split()
        if "openid" not in scopes:
            scopes.insert(0, "openid")
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.settings.client_id,
                "redirect_uri": redirect_uri,
                "scope": " ".join(scopes),
                "state": pending["state"],
                "nonce": pending["nonce"],
                "code_challenge": _b64(hashlib.sha256(verifier.encode("ascii")).digest()),
                "code_challenge_method": "S256",
            }
        )
        endpoint = doc["authorization_endpoint"]
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}", pending

    def finish(
        self, pending: Mapping[str, Any] | None, params: Mapping[str, str]
    ) -> dict[str, Any]:
        """The verified ID token's claims, with the group claim from userinfo when the ID token
        has none. ``params`` is the callback's query; ``pending`` what ``begin`` returned."""
        if not isinstance(pending, Mapping) or not isinstance(pending.get("state"), str):
            raise OIDCError("No sign-in was started in this browser (or it was already used)")
        if self.clock() - int(pending.get("created", 0)) > PENDING_SECONDS:
            raise OIDCError("The sign-in took too long: start again")
        state = params.get("state") or ""
        if not secrets.compare_digest(state.encode(), str(pending["state"]).encode()):
            raise OIDCError("The callback's state does not match this browser's sign-in")
        if params.get("error"):
            # The provider's own error code (access_denied, ...): short and not secret
            raise OIDCError(f"The provider refused the sign-in: {params['error'][:64]}")
        code = params.get("code")
        if not code:
            raise OIDCError("The callback has no code")
        tokens = self._redeem(code, pending)
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str):
            raise OIDCError("The token response has no ID token")
        claims = self.verify(id_token, str(pending.get("nonce", "")))
        access = tokens.get("access_token")
        if self.settings.group_claim not in claims and isinstance(access, str):
            claims = {**claims, **self._userinfo_groups(access, str(claims["sub"]))}
        return claims

    def _redeem(self, code: str, pending: Mapping[str, Any]) -> dict[str, Any]:
        doc = self.discovery()
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": str(pending.get("redirect_uri", "")),
            "code_verifier": str(pending.get("verifier", "")),
            "client_id": self.settings.client_id,
        }
        auth = None
        secret = self.settings.client_secret.reveal()
        if secret:
            methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
            if "client_secret_basic" in methods:
                auth = (self.settings.client_id, secret)
            else:
                data["client_secret"] = secret
        try:
            response = self.http.post(doc["token_endpoint"], data=data, auth=auth, timeout=TIMEOUT)
        except requests.RequestException as e:
            raise OIDCError(f"Could not reach the token endpoint: {type(e).__name__}") from None
        if response.status_code != 200:
            raise OIDCError(f"The token endpoint refused the code (HTTP {response.status_code})")
        try:
            body = response.json()
        except ValueError:
            raise OIDCError("The token endpoint's answer is not JSON") from None
        if not isinstance(body, dict):
            raise OIDCError("The token endpoint's answer is not a JSON object")
        return body

    def verify(self, id_token: str, nonce: str) -> dict[str, Any]:
        """The ID token's claims, once every check has passed; OIDCError otherwise."""
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError:
            raise OIDCError("The ID token is not a JWT") from None
        alg = header.get("alg")
        if alg not in ALGORITHMS:
            # Before any key is looked up: "none", HS256 (the client secret as a key) and the
            # rest never reach jwt.decode
            raise OIDCError(f"The ID token's algorithm is not allowed ({str(alg)[:16]})")
        kid = header.get("kid")
        key = self._key(kid if isinstance(kid, str) else None, alg)
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key=key,
                algorithms=[alg],
                audience=self.settings.client_id,
                issuer=self.discovery()["issuer"],
                leeway=LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            raise OIDCError("The ID token has expired") from None
        except jwt.InvalidAudienceError:
            raise OIDCError("The ID token is for another client (aud)") from None
        except jwt.InvalidIssuerError:
            raise OIDCError("The ID token is from another issuer (iss)") from None
        except jwt.InvalidSignatureError:
            raise OIDCError("The ID token's signature does not verify") from None
        except jwt.PyJWTError as e:
            raise OIDCError(f"The ID token is not valid: {type(e).__name__}") from None
        aud = claims["aud"]
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.settings.client_id:
            raise OIDCError("The ID token has several audiences and is not for this client (azp)")
        sent = claims.get("nonce")
        if not (nonce and isinstance(sent, str) and secrets.compare_digest(sent, nonce)):
            raise OIDCError("The ID token's nonce does not match this sign-in")
        return claims

    def end_session_url(self) -> str | None:
        """Where to send the browser after signing out here (RP-initiated logout), or None
        when the provider has no end-session endpoint or can't be reached."""
        try:
            endpoint = self.discovery().get("end_session_endpoint")
        except OIDCError:
            return None
        if not isinstance(endpoint, str) or not _secure(endpoint, self.settings.issuer):
            return None
        query = urlencode({"client_id": self.settings.client_id})
        return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"

    def _userinfo_groups(self, access_token: str, sub: str) -> dict[str, Any]:
        url = self.discovery().get("userinfo_endpoint")
        if not isinstance(url, str) or not _secure(url, self.settings.issuer):
            return {}
        try:
            response = self.http.get(
                url, headers={"Authorization": f"Bearer {access_token}"}, timeout=TIMEOUT
            )
            response.raise_for_status()
            info = response.json()
        except (requests.RequestException, ValueError):
            logger.warning("OIDC: could not read the userinfo endpoint for the group claim")
            return {}
        # The userinfo answer counts only for the user the ID token names (OIDC Core 5.3.2)
        if not isinstance(info, dict) or info.get("sub") != sub:
            return {}
        claim = self.settings.group_claim
        return {claim: info[claim]} if claim in info else {}


def groups_of(claims: Mapping[str, Any], claim: str) -> list[str]:
    """The groups in ``claims[claim]``: a list of names, or one name."""
    value = claims.get(claim)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str | int)]
    return []


def role_for(
    groups: Iterable[str], group_roles: Iterable[tuple[str, str]], roles: tuple[str, ...]
) -> str | None:
    """The highest role any of ``groups`` has in ``group_roles``; None when none has one (a
    refusal, never ``viewer``)."""
    member = set(groups)
    found = [roles.index(role) for group, role in group_roles if group in member and role in roles]
    return roles[max(found)] if found else None


def display_name(claims: Mapping[str, Any]) -> str:
    for name in ("name", "preferred_username", "email", "sub"):
        value = claims.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return "unknown"
