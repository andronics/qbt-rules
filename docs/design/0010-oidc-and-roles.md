# 0010: Sign-in with OIDC (authentik) and roles

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: integrate authentik via OIDC, secure the UI by role)

## Context

One credential exists, `server.api_key`: the login form, the JSON API and every action share it, so anyone
signed in can do everything (record 0007 adds job start). The session secret derives from the key. No
security headers are sent. With editing, backup and settings coming (records 0008, 0009), roles are needed,
and authentik is the identity provider in use.

## Decision

1. **OIDC for browsers:** authorization code with PKCE, issuer discovery, ID-token verification (signature,
   `iss`, `aud`, `exp`, `nonce`), `state` checked. Routes `GET /login/oidc`, `GET /auth/callback`, `POST /logout`,
   all relative-URL safe under a sub-path. The key form stays unless `auth.key_login: false`. **Settings that gate sign-in (`oidc.*`, `auth.*`) are
   env and file only: read-only in the Settings UI, never in the database**, so a bad value cannot lock
   everyone out; recovery is editing the env or file and restarting.
2. **Settings** (all through `config.SETTINGS`): `oidc.issuer`, `oidc.client_id`, `oidc.client_secret`
   (`secret=True`, `_FILE`), `oidc.scopes` (default `openid profile email groups`), `oidc.group_claim`
   (default `groups`), `oidc.group_roles` (group name to role), `oidc.redirect_url` (optional override behind
   a proxy), `auth.key_login`, `auth.api_key_role` (default `admin`).
3. **Roles, fixed and ordered:** `viewer` (read all) < `operator` (+ start and cancel jobs) < `editor`
   (+ edit rules and refs, import, restore revisions) < `admin` (+ settings, backup and restore, audit,
   redacted config view). The highest matching group wins; no match is denied, not viewer.
4. **API key = service identity** (CLI, webhooks, scripts, `/metrics`), with `auth.api_key_role`. Not a
   browser session unless the key form is on.
5. **Enforcement on the server:** one dependency `require_role(minimum)` replaces `require_login`, `KeyOnly`
   and `KeyOrSession`. A session may now call `/api/jobs` and `/api/stats` (a public-interface change); the
   Prometheus route stays key only. The UI hides what a role cannot do, never relied on.
6. **Session:** carries `sub`, `name`, `role`; the role is re-derived at login only, lifetime configurable
   (`auth.session_hours`, default 12 for OIDC). The cookie signing secret becomes its own setting
   (`auth.session_secret`, secret, env or `_FILE`; if unset, generated once into `/var/lib/qbt-rules/session.key`,
   mode 0600, outside the state database so no backup archive carries it), not derived from the API key. CSRF as today.
7. **Hardening:** `Content-Security-Policy` (nonce or external files; the pages move off inline script in
   record 0008), `X-Content-Type-Options`, `Referrer-Policy`, `frame-ancestors 'none'`.
8. **Audit:** every write (and every login, denial, logout) is recorded with actor, role, route, time; never
   secrets.

## Alternatives considered

- **Reverse-proxy auth only (forward-auth headers):** simple, but roles and audit then trust a header; still
  documented in Security as a valid deployment.
- **Roles stored in qbt-rules:** a user table and screen; unnecessary when authentik owns groups.
- **Per-rule or per-context permissions, per-user API tokens:** larger; later if needed.
- **A bigger OIDC client library vs httpx + a JWT library:** see open questions.

## Consequences

Easier: individual accountability, least privilege, SSO and MFA from authentik. Harder: setup (client in
authentik, group mapping), a login dependency on the IdP (mitigated by the key form fallback), clock skew
issues. Changing group membership applies at the next login. Rollback: unset `oidc.issuer` in the env or file;
the key form returns (keep `auth.key_login` true until OIDC is proven). Wiki: Security, In-Depth-Configuration, Dashboard, HTTP-API-Reference, Troubleshooting, Deployment.

## Open questions

- Library: authlib or httpx plus PyJWT/joserfc; check `uv tree` for what is present. Recommend the smaller
  set if httpx exists, justified in the PR.
- Default `auth.api_key_role`: `admin` keeps today's behaviour; recommend it, with a Security note.
- Session revocation on group removal before expiry: accept (short lifetime) or add a periodic userinfo check?
  Recommend accept.
- Back-channel or front-channel logout with authentik: recommend RP-initiated logout only.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-23 | Approved by the user. The library choice is now record 0013. The HTTP routes are specified in record 0011. |
| 2026-12-24 | Settled by the user: `auth.api_key_role` defaults to `admin`; sessions are not revoked on group removal (short lifetime); RP-initiated logout only. Groups: `qbtr-viewer`, `qbtr-operator`, `qbtr-editor`, `qbtr-admin`. |
