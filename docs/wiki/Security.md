# Security

qbt-rules acts directly on your qBittorrent instance — deleting torrents, changing categories, throttling bandwidth — based on rules you write and jobs anyone with your API key can submit. This page covers what to lock down, what qbt-rules can and can't protect you from, and a known gap worth designing around.

## Threat model

qbt-rules is a **rules engine acting on metadata**, not a content scanner. It's useful for security-adjacent automation (blocking unwanted file types on import, quarantining suspicious torrents for review) but it has real limits:

- **It doesn't inspect file contents.** Every condition operates on metadata qBittorrent already exposes — file names, sizes, tracker URLs, state — never the bytes inside a file. A rule matching `files.name` against `.exe` catches a file *named* `installer.exe`; it can't detect a renamed or archived payload.
- **It's not a replacement for antivirus or a firewall.** Treat it as one layer in a defense-in-depth setup: automation that reduces exposure window and enforces policy, not a guarantee nothing bad gets through.
- **Its blast radius is qBittorrent-wide.** Anyone who can submit a job (see API Authentication below) can trigger any action any rule is capable of — including `delete_torrent`. Protecting job submission is as important as writing good rules.

**What's exposed:** one HTTP port (default `5000`) serving the JSON API, the dashboard and, when enabled, `/metrics`. Everything on it except the probes (`GET /healthz`, `/readyz`, `/api/health`), `GET /api/version`, the API's schema (`/openapi.json`, `/docs`), `/login` and `/static` needs the API key (or a dashboard session made with it). The server trusts the qBittorrent instance it's pointed at, the Sonarr/Radarr/trackie URLs you configure, and `rules.yml`, which anyone holding the key can rewrite through the rules editor.

### Content-Safety Rules

A common use of qbt-rules is blocking unwanted or dangerous file types before they finish downloading. A minimal pattern:

```yaml
- id: block-executable-payloads-on-import
  context: torrent-imported
  conditions:
    any:
      - field: files.name
        operator: matches
        value: '(?i)\.(exe|scr|bat|cmd|msi|vbs|js)$'
  actions:
    - type: stop
    - type: add_tag
      params:
        tags: ["quarantined", "needs-review"]
```

This only checks file *names* — it's a policy filter, not malware detection, and it inherits the metadata-timing gap described next. Pair it with a manual review step (the `needs-review` tag above) rather than auto-deleting; a false positive on a legitimately-named file is far less costly than an automated delete you can't undo.

### Known Limitation: Magnet-Link Metadata Timing

If a torrent is added by magnet link, its file list isn't known yet at the exact instant a `torrent-imported` webhook fires — qBittorrent hasn't fetched the metadata from peers/DHT. Any rule that inspects `files.*` (like the content-safety rule above) can get a false negative if it's *only* allowed to run in that context: the files simply aren't visible yet, so the condition never matches, and the torrent proceeds unblocked.

For security-sensitive rules that depend on file contents:

- **Omit `context:` entirely** so the rule re-evaluates on every job, including a recurring cron sweep that will catch it later once the file list is known, or
- **List every context that could plausibly re-check it** — `context: [torrent-imported, download-finished]` — so at least one later evaluation has the metadata available.

A `torrent-imported`-only content filter is a best-effort first pass, not a guarantee. See [Contexts](Contexts) for the full context-matching model this depends on.

## Secrets

- Give each secret through `QBT_RULES_<SECTION>_<FIELD>_FILE`, a mounted file. A secret setting is also read from its plain variable and `config.yaml`, like any setting, so keep it out of both: `docker inspect` and `ps` show variables. See [In-Depth Configuration](In-Depth-Configuration#secrets) for the list of secrets and what each grants.
- CI scans every commit with gitleaks, and secrets in history fail the build.
- The dashboard's config view (`/api/config/source`) masks credentials.
- A secret is never stored in the state database: the settings routes refuse to store one (409), and `GET /api/settings` shows only whether it is set, never its value or its default. So a backup archive holds none.

### API Authentication

`server.api_key` (or `QBT_RULES_SERVER_API_KEY`) gates every `/api/execute` call. Without it, anyone who can reach the server's port can queue jobs — which means they can trigger any action in `rules.yml` against your qBittorrent instance, including deletions. Treat this key like a qBittorrent Web UI password:

- Generate it with something like `openssl rand -hex 32` — don't hand-type a short string.
- Set it via the `_FILE`-suffixed env var (`QBT_RULES_SERVER_API_KEY_FILE`) from a Docker/Compose secret rather than a plaintext environment variable, so it never appears in `docker inspect` output or shell history.
- `client.api_key` (used by the CLI client) must match `server.api_key` exactly — a mismatch fails auth the same way a wrong password would.
- Rotate it by updating the secret and recreating the container; there's no separate revocation mechanism, so a leaked key is valid until you change it.

The key is a service identity with the role `auth.api_key_role` (`admin` by default: what the key could always do). Lower it (for example to `operator` for a webhook that only queues jobs) when nothing that holds the key needs more; the CLI's `rules` and `backup` commands read the state database directly and don't use it.

### Sign-in and roles

Design records 0010 and 0013. A browser signs in on the [Dashboard](Dashboard)'s `/login`:

- **OIDC** (authentik or any OpenID Connect provider), when `oidc.issuer`, `oidc.client_id` and `oidc.group_roles` are set: the authorization code flow with PKCE (S256), `state` and `nonce`. The ID token's signature is checked against the issuer's published keys, with RS256 or ES256 only (our allow-list, never the token's header: `none` and HS256 are refused); then `iss`, `aud` (and `azp` when there are several audiences), `exp` and `iat` (60 seconds of clock skew allowed) and the `nonce`. The client secret is sent as HTTP Basic, never in a URL, and only to https endpoints (plain http only for a provider on `localhost`). Discovery and the keys are fetched on the first sign-in (never at start), with a 10-second timeout, and cached for an hour; a token signed with an unknown key refetches them once.
- **The key form**, while `auth.key_login` is on (the default): the API key, posted in the body with a CSRF token and compared in constant time. A valid `?key=` on a dashboard URL also signs in, then redirects to the same URL without `key=`; see the Dashboard page for what that does and doesn't protect. The access log replaces every `key=` value with `[REDACTED]`.

**Roles** are fixed and ordered: `viewer` (read everything), `operator` (+ start and cancel jobs), `editor` (+ save the rules), `admin` (+ the redacted `config.yaml`, the audit log, the backup download and restore, and the stored settings). `oidc.group_roles` maps the provider's groups (the `oidc.group_claim` claim, `groups`; read from userinfo when the ID token lacks it) to roles, for example `qbtr-viewer=viewer,qbtr-operator=operator,qbtr-editor=editor,qbtr-admin=admin`. The highest match wins; **a user in no listed group is refused**, never given `viewer`. A key-form sign-in has the key's role. The role is set at sign-in only: removing someone from a group takes effect at their next sign-in, so an OIDC session lasts `auth.session_hours` (12) and a key-form one 31 days. Every route checks the role on the server ([HTTP API Reference](HTTP-API-Reference#endpoints) lists them), and a test walks every route the app serves so none can be added without its role; the pages hide what a role can't do (the editor's `config.yaml` tab below admin, its Dry run below operator), but that is a convenience, not the check.

**The session cookie** (`qbt_rules_session`, `HttpOnly`, `SameSite=Lax`, `Secure`) is signed, not encrypted: it carries `sub`, `name`, `role` and when it ends, never a secret. `Secure` means the browser sends it over https only, so it can't be read and replayed on the way; browsers count `http://localhost` as secure. To sign in over plain http from another machine (a test setup), set `auth.secure_cookie: false`, never on a network you don't trust. Its signing key is `auth.session_secret`, or one generated on first start into `session.key` in the state directory (mode `0600`), beside the state database and never in it, so no backup archive carries it. It is not derived from the API key. A key-form session also carries an HMAC of the key, so changing the key ends those sessions, and it follows today's settings: turning `auth.key_login` off ends them, and a new `auth.api_key_role` applies to them at once. Turning OIDC off ends OIDC sessions; an OIDC session ends when it expires, on sign-out, or when the signing key changes (delete `session.key`, or change `auth.session_secret`, and restart to sign everyone out). **Sign-out** (`POST /logout`, with the CSRF token) clears the session, then sends an OIDC user to the provider's end-session endpoint (RP-initiated logout; no back-channel logout): a redirect when that endpoint is on the issuer's host, else a page that goes there itself, since the pages' `form-action` allows only the issuer's host.

**A bad OIDC setting can't lock everyone out:** the `oidc.*` and `auth.*` settings are read from the environment and the config file only, never from the state database or the dashboard (a stored row for one is ignored, and `PUT /api/settings` refuses it). A wrong `oidc.*` value (an unknown role, a non-https issuer, no client ID, no group mapped) turns OIDC sign-in off and is listed in `/api/health`'s `config_problems`; an unreachable provider fails that sign-in only. While `auth.key_login` is on, the key form always works. Keep it on until OIDC sign-in is proven, then turn it off if you want the key to be a service identity only.

**The audit log** (in the state database, `GET /api/audit`, admin) records every sign-in, failed sign-in (a wrong key, a refused token, with the reason), sign-in refused for having no role, sign-out, request refused for its role, and every write with its status: the actor (the OIDC `sub`, or the key), the role, the route and the time. It never holds a key, token, code or secret, and the access log redacts the callback's `code=` and `state=` as it does `key=`. Reads (and `POST /api/rules/validate`, which changes nothing) aren't recorded. Failed sign-ins are recorded at most 30 a minute, since anyone can cause one; the rest are counted in the server log. Entries older than `audit.cleanup_after` (365 days by default; `0` keeps them all) are deleted at start and daily at 03:30, after the default backup time, and the deletion is itself an `audit.prune` entry with how many went; the entry that marks `config.yaml`'s schedule as imported is always kept. The backup download is audited as `backup.download` (its name, `sha256` and size) and a restore as `backup.restore`.

The optional [`/metrics`](Metrics) endpoint (off by default) also requires this same key, via query param or `X-API-Key` header, never the dashboard's session. Configure Prometheus to send the header (its `http_headers`, read from a file), not `?key=`, which shows on Prometheus's Targets page; the [Metrics](Metrics) page has the scrape config. The template's default `/metrics` is unauthenticated behind a NetworkPolicy; qbt-rules keeps the key because many installs (Unraid, Docker) have no NetworkPolicy and expose the port directly. What it exposes is operational counts (job throughput, error rates, HTTP request volume), not credentials — but that's still information you may not want reachable by anyone who can guess the port, hence the same API-key gate as everything else except the probes (`/healthz`, `/readyz`, `/api/health`) and `/api/version`.

### Credential Management

Never hardcode qBittorrent credentials in `config.yaml`. Every config key has a matching `QBT_RULES_*` environment variable, and every one of those has a `_FILE`-suffixed counterpart that reads the value from a file — the standard pattern for Docker/Compose secrets:

```bash
# Plaintext env var — fine for local testing, avoid in production
export QBT_RULES_QBITTORRENT_PASSWORD="secure_password"

# File-based secret — preferred for production
export QBT_RULES_QBITTORRENT_PASSWORD_FILE="/run/secrets/qbt_password"
```

Resolution order is `_FILE` env var → direct env var → stored in the state database (never a secret) → config file → default, so a secret always wins over whatever's left in `config.yaml`. See [In-Depth Configuration](In-Depth-Configuration) for the complete environment variable reference.

This applies beyond qBittorrent credentials too — a Discord/Slack webhook URL (set via `notifications.webhook_url` for the [`notify`](Actions#notify) action) embeds a bearer token in the URL path itself, just as sensitive as a password. Use the `_FILE` variant for it in production, the same as `qbittorrent.password`. The same goes for `integrations.sonarr.api_key`/`integrations.radarr.api_key` (used by the [`arr_blocklist`](Actions#arr_blocklist) action) — an arr API key grants full control over that instance's library and downloads, not just read access.

If you do keep any credential in `config.yaml` directly (not recommended), restrict the host file's permissions:

```bash
chmod 600 ./config/config.yaml
```

### Log Hygiene

`logging.trace_mode: true` (`QBT_RULES_LOGGING_TRACE_MODE=true`) logs every field access and API response, which can include tracker URLs with embedded passkeys, torrent names, and tag contents. Before sharing trace logs — in a bug report, a support channel, or a GitHub issue — scrub anything that looks like a tracker announce URL or credential, the same way you'd sanitize `config.yaml` before sharing it (see [Contributing](Contributing)'s issue-reporting guidance).

### Stored settings

`GET`, `PUT` and `DELETE /api/settings` are admin only. A save is audited (`settings.set`, `settings.reset`: the key, the old and new value, the actor and role); the server log names the key and the actor, never the value. A variable always wins over a stored value, so what the deployment sets can't be changed from the dashboard. See [In-Depth Configuration](In-Depth-Configuration#stored-settings) for what may be stored.

### Backup Archives

A backup archive (`qbt-rules backup create`, `POST /api/backup`, the scheduled backups, a restore's pre-restore archive) holds every rule, ref and revision and the audit log (who changed what): treat it as sensitive. It holds no secrets (they are never in the state database) and not the job queue. Archives are created mode `0600`, and `backup.path` is created `0700` when qbt-rules makes it (an existing directory keeps its mode: make it private yourself); keep copies elsewhere just as private. Archives are not encrypted.

The `sha256` in an archive's manifest detects corruption, **not tampering**: it travels inside the same archive, so anyone who can edit the archive can fix up the checksum. Restore only archives you made. A restore still treats every archive as hostile: the file size is capped (`backup.max_upload_mb`, 64 MB), the decompressed stream and each member are capped (512 MB), only `manifest.json` and `state.db` are read and nothing is extracted by a path taken from the archive, and the database is opened only as a scratch copy (with SQLite's defensive mode and an untrusted schema) where `PRAGMA integrity_check` runs and its tables, indexes and triggers must be exactly those qbt-rules creates for its schema version. The restored rules must pass the same checks as a save. Nothing on the live database changes until all of that passes, and the restore runs in one transaction after writing a pre-restore archive. Over HTTP (`POST /api/backup/restore`, admin only) the upload is refused past `backup.max_upload_mb` as it arrives, and a restore is two calls: a preview, then the same archive with the preview's `sha256` as `confirm`; the server remembers what it previewed, and in which scope, for 30 minutes and restores nothing else (another scope is refused, so a rules-only preview can't replace the audit log), so what is restored is what was previewed. Its error bodies never carry a server path: the log has the detail. A download or upload killed half-way leaves a scratch directory beside the state database, removed at the next start. The downloaded archive is never kept on the server.

## Hardening

- **Container:** the entrypoint starts as root only to `chown` the state directory to `PUID:PGID` (default `1000:1000`), then drops to that user for good. [contrib/docker/compose.yml](https://github.com/andronics/qbt-rules/blob/main/contrib/docker/compose.yml) adds a read-only root filesystem, `no-new-privileges`, and drops every capability except the few the entrypoint needs (`CHOWN`, `SETUID`, `SETGID`, `DAC_OVERRIDE`, `FOWNER`).
- **Supply chain:** dependencies are pinned in `uv.lock` and updated weekly by Dependabot. GitHub Actions are pinned to commit SHAs.
- **Headers:** every response carries a `Content-Security-Policy` (scripts only from this server, plus each page's inline blocks carrying a fresh per-response nonce; no inline event handlers; no framing, `frame-ancestors 'none'`; forms post only here and, for sign-out, to the OIDC provider), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY`. Inline styles are allowed (`style-src 'unsafe-inline'`): the rules editor's Ace injects its styles at run time and ships no stylesheet. FastAPI's `/docs` and `/redoc` get a looser policy, as they load Swagger UI and ReDoc from their CDN.
- **Input:** `rules.yml` saved through the editor is validated first and refused with errors (`422`); saves need the ETag of the version they started from, and a session-authenticated save also needs the page's CSRF token. Every form post (the login form) carries the session's CSRF token too. The login form's redirect target (`next`) is reduced to a same-origin path: a scheme, a host, `//host` and backslashes are dropped, as is any `key=` in it.
- **No rate limiting or IP allowlisting** in the server itself: that's the reverse proxy's job (below).

### Network Exposure

Don't publish the server's port (default `5000`) directly to the internet. There's no built-in rate limiting or IP allowlisting: the API key and the sign-in are the only gates, and a brute-forced or leaked key gives its role's control (`admin` by default). If you need to reach it remotely:

- Keep it on an internal Docker network alongside qBittorrent and only expose it to other containers that need it (Sonarr/Radarr, a cron sidecar).
- If remote access is genuinely required, put it behind a reverse proxy that adds its own authentication (Basic Auth, OAuth, mTLS) and TLS termination — don't rely on the API key as your only line of defense at the network edge.

## Reporting a vulnerability

Report privately through [GitHub security advisories](https://github.com/andronics/qbt-rules/security/advisories/new), never in a public issue.

If you find a security issue in qbt-rules itself (not a rule-writing mistake, but a flaw in the engine, server, or API), please don't file it as a public issue. Use GitHub's private "Report a vulnerability" flow under the repository's **Security** tab so it can be assessed before details are public. If that option isn't available, open a regular issue asking for a private contact channel rather than posting exploit details directly.
