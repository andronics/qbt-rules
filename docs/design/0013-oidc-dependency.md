# 0013: Dependencies for OIDC: PyJWT and cryptography

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: design records the implementation of 0008-0010 needs)

## Context

Record 0010 needs ID-token signature verification (RS256 or ES256 against the issuer's JWKS) and the code
flow with PKCE. Present runtime dependencies: `requests` (HTTP), `itsdangerous`, FastAPI and Starlette.
`httpx2` is dev only. No JOSE library is present. The standard library cannot verify RSA signatures.

## Decision

Add **`PyJWT[crypto]`** (MIT; pulls `cryptography`, Apache-2.0 or BSD) as a runtime dependency. Both names
and licences checked on PyPI today (PyJWT 2.15.1, cryptography 51.0.1). Use `requests` (existing) for
discovery, JWKS and the token request, with timeouts and a short cache of the discovery document and keys
(refetch once on an unknown `kid`). The flow, PKCE, `state` and `nonce` are ours, about 150 lines in
`oidc.py`, so that no client framework owns the session. Algorithms are an allow-list (`RS256`, `ES256`),
never taken from the token header; `none` refused. Network calls happen only on login and a key refresh,
never at import. Pinned in `pyproject.toml` with a lower bound; `uv.lock` updated; the Docker image and
`contrib/system-packages.txt` checked for a build need (`cryptography` ships wheels; verify on the target
architectures and Alpine/Debian).

## Alternatives considered

- **Authlib (BSD-3, 1.10.0):** complete client, but brings its own session and integration model and more
  surface than needed. Lost on size and control.
- **httpx plus joserfc:** `httpx` is dev only here; two new runtime packages. Lost.
- **Forward-auth at the reverse proxy only:** no dependency, but roles would trust a header; remains a
  documented option.

## Consequences

One new direct dependency and one transitive native one (`cryptography`): image size grows a few MB, and a
platform without a wheel needs a build toolchain (to verify before release). Security patches to both must be
tracked (Dependabot already runs). Rollback: remove the setting and the module. Wiki: Security, Deployment.

## Open questions

- Is the native dependency acceptable for every target (arm64, Alpine)? Recommend a CI image build check in
  the implementing PR before merge.
- Support HS256 (client-secret signed tokens)? Recommend no.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-24 | Approved by the user. |
