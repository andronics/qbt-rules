# Troubleshooting

## Diagnostics

- **Configuration check:** `docker exec qbt-rules qbt-rules validate` checks the settings and `rules.yml` without running anything, with the line and column of every problem; `qbt-rules config` prints each setting's effective value and where it came from (a secret shows only `******** (set)` when you set it, or `(unset)` when you didn't, default included, never its value).
- **What the container resolved:** `docker exec qbt-rules env | grep QBT_RULES_`, and the files in the state directory (`/var/lib/qbt-rules`).
- **More logging:** `QBT_RULES_LOGGING_LEVEL=DEBUG` and `QBT_RULES_LOGGING_TRACE_MODE=true` on the server (the rules run in its worker, so the CLI's own output never shows them).
- **Health:** `curl http://127.0.0.1:5000/api/health`: `200` and `"status": "healthy"`, or `503` with an `errors` array naming what's wrong.
- **Container:** `docker logs qbt-rules`, and `docker inspect --format '{{json .State.Health}}' qbt-rules`. The image's healthcheck (`qbt-rules health`) polls `/healthz`, which only says the process answers HTTP; `/readyz` says whether the worker and scheduler threads are running, and `/api/health` gives the detail.

### Debugging Commands

#### Check qBittorrent API access

```bash
# Test authentication
curl -X POST "http://localhost:8080/api/v2/auth/login" \
  -d "username=admin&password=your_password"

# Get torrent list
curl -X GET "http://localhost:8080/api/v2/torrents/info" \
  --cookie "SID=your_session_id"

# Get specific torrent details
curl -X GET "http://localhost:8080/api/v2/torrents/properties?hash=TORRENT_HASH" \
  --cookie "SID=your_session_id"
```

#### Test config file syntax

```bash
# Use the built-in validator (checks both the settings and rules.yml)
docker exec qbt-rules qbt-rules validate
```

#### Test the server is healthy

```bash
# Server health endpoint
curl http://localhost:5000/api/health

# Reported version
docker exec qbt-rules qbt-rules version

# Which image tag is actually running
docker inspect qbt-rules --format '{{.Config.Image}}'
```

#### Run with maximum verbosity

```bash
# On the server: QBT_RULES_LOGGING_TRACE_MODE=true (and QBT_RULES_LOGGING_LEVEL=DEBUG), then restart it
# Run a job, and read the server's log
docker exec qbt-rules qbt-rules execute --dry-run --context manual --wait
docker logs qbt-rules
```

#### Check the container environment

```bash
# Confirm the container is running and its uptime
docker ps --filter name=qbt-rules

# Check what config/env values the container actually resolved
docker exec qbt-rules env | grep QBT_RULES_

# Tail container logs directly
docker logs -f qbt-rules
```

### Log Analysis

#### Understanding log levels

```text
[DEBUG]  # Development information (not shown by default)
[INFO]   # Normal operation messages
[WARNING]  # Potential issues that don't stop execution
[ERROR]  # Errors that prevent specific actions
[TRACE]  # Detailed execution flow (logging.trace_mode required)
```

#### Common log messages

**Normal operation:**

```text
[INFO] Loaded 5 rules from /var/lib/qbt-rules/rules.yml
[INFO] Processing 42 torrents
[INFO] Rule "Remove old torrents" matched torrent "Example.Torrent"
[INFO] Executing action: delete_torrent
[INFO] Deleted torrent: Example.Torrent (hash: abc123...)
```

**Idempotent skips (normal):**

```text
[INFO] Torrent already stopped, skipping
[INFO] Category already set to 'Movies', skipping
[INFO] Tag 'auto' already exists, skipping
```

**Errors:**

```text
[ERROR] Failed to delete torrent abc123: 404 Torrent not found
[ERROR] Invalid category name: 'Invalid/Category'
[ERROR] Connection timeout after 30s
```

**Trace mode (debugging):**

```text
[TRACE] Fetching trackers for torrent: abc123
[TRACE] API call: /api/v2/torrents/trackers?hash=abc123
[TRACE] Response: [{'url': 'udp://tracker.example.com:80', ...}]
[TRACE] Evaluating condition: trackers.url contains "example.com"
[TRACE] Result: True
```

## Common problems

### Settings, rules or jobs gone after upgrading

0.11 no longer reads `/config`, with no fallback: `config.yaml` is in `/etc/qbt-rules`, and state in `/var/lib/qbt-rules` (`rules.yml`, `qbt-rules.db`, `.history/`). A container that still mounts only `/config` starts with no rules, no API key and an empty queue. Copy each file to its new place: see [In-Depth Configuration](In-Depth-Configuration#migrating-from-010x). A setting left pointing under `/config`, `engine.dry_run`, `CONFIG_DIR`, `QBT_RULES_CONFIG_DIR` or a `rules.yml` left in `/etc/qbt-rules` stops the server at startup; one error lists every one of them, each with its fix.

### The server exits 2 at start about rules.yml or state.db

Two refusals stop `qbt-rules serve` with one line and change nothing (design record 0009):

- **`rules.yml:<line>: <message> (N error(s); qbt-rules validate lists them all)`**: the state database is empty and `rules.yml` would be imported, but it fails validation. Run `qbt-rules validate` for every problem, fix the file and start again. A value JSON can't hold (an unquoted date, `.nan`, a key like `1:`) is refused the same way: quote it.
- **`state.db has schema version N, newer than this qbt-rules knows`**: a newer image migrated the database. Run that image again, or restore an export (`qbt-rules rules export` from the newer image, then `rules import` here into a fresh `state.path`).

### A backup restore is refused

`qbt-rules backup verify` and `backup restore` print one line, `<file>: not restorable: <why>`, exit 2 and change nothing:

- **`schema version N is newer than this qbt-rules knows`**: the archive came from a newer image. Restore it with that image (the manifest names the version), or export the rules there (`qbt-rules rules export`) and import them here.
- **`does not match the manifest's sha256 (corrupt)`**, **`not a readable .tar.gz`**, **`fails integrity_check`**: the file was damaged (a partial copy or download). Use another archive; `backup list` shows the others, pre-restore ones included.
- **`over the N MB limit (backup.max_upload_mb)`** or **`larger than 512 MB`**: raise `backup.max_upload_mb` if the archive is genuinely yours; the 512 MB per-member cap is fixed.
- **`does not have the schema qbt-rules gives version N`** or **`an unexpected member`**: not an archive qbt-rules wrote, or one edited by hand.
- **`cannot write the pre-restore archive into …`**: `backup.path` must be writable, since a restore always saves the current state first.

### Edits to rules.yml have no effect

Since the state database, `rules.yml` is read once, on the first start, and never again. Change the rules in the dashboard's editor, or `qbt-rules rules import rules.yml` (one revision, validated first; the running server picks it up on its next job). `qbt-rules rules export` shows what the server runs.

### Container shows "unhealthy" after changing the port

The image's healthcheck runs `qbt-rules health`, which reads the config as the server does and polls `/healthz` on the listen port (default `5000`). `QBT_RULES_SERVER_PORT` is a deprecated alias both accept (with a warning at startup); set `QBT_RULES_LISTEN_PORT` instead. When the container shows unhealthy, `docker exec qbt-rules qbt-rules health` prints why.

### Logged out after upgrading to 0.11

Expected, once: the dashboard's session cookie changed (it's now `qbt_rules_session`, signed by the server's session middleware), so a 0.10.x login isn't recognised. Log in again with the API key.

### Signed out after the roles upgrade

Expected, once: the session cookie is now signed with its own key (`auth.session_secret`, or `session.key` in the state directory), no longer one derived from the API key, so every earlier sign-in ends. Sign in again. It also happens when `session.key` is lost (a new state volume, a restore onto a fresh one) or can't be written: the log then says "sessions end at every restart"; make the state directory writable or set `auth.session_secret`.

### Signing in over plain http keeps returning to the sign-in page

The session cookie is `Secure` (`auth.secure_cookie`, on by default since the backup routes release), so a browser on plain http drops it, and with it the form's CSRF token and an OIDC sign-in's state: the sign-in page comes back with "The sign-in form expired" (or the provider sign-in fails), with a note about http:// addresses. Behind a proxy that ends TLS, the note shows unless the proxy sends `X-Forwarded-Proto: https` (or `Forwarded: proto=https`); if your address is https://, the note isn't the cause: look at the proxy's cookie handling instead. Use https (a reverse proxy with TLS), `http://localhost`, or, on a test setup only, `QBT_RULES_AUTH_SECURE_COOKIE=false`.

### Setting up sign-in with authentik

In authentik (the steps name its admin interface; other providers have the same pieces):

1. **Groups:** create `qbtr-viewer`, `qbtr-operator`, `qbtr-editor` and `qbtr-admin` (Directory, Groups) and add people. Each role includes the ones before it, so a person needs one group.
2. **Provider:** Applications, Providers, create an **OAuth2/OpenID Provider**: client type **Confidential**; **Redirect URIs** `https://<your host>/<prefix>/auth/callback` (strict), exactly the URL the browser comes back to; signing key: a certificate (RS256) or an EC key (ES256), never none; scopes: the default `openid`, `email` and `profile` mappings. authentik's `profile` mapping puts the user's `groups` in the ID token; there is no separate `groups` scope there, and qbt-rules asks for `groups` anyway (harmless, for providers that have one).
3. **Application:** create one using that provider; its slug is in the issuer URL.
4. **qbt-rules:** set `QBT_RULES_OIDC_ISSUER` to the provider's **OpenID Configuration Issuer** (`https://<authentik>/application/o/<slug>/`), `QBT_RULES_OIDC_CLIENT_ID`, `QBT_RULES_OIDC_CLIENT_SECRET_FILE` (the client secret, in a file), and `QBT_RULES_OIDC_GROUP_ROLES=qbtr-viewer=viewer,qbtr-operator=operator,qbtr-editor=editor,qbtr-admin=admin`. Restart, open `/login`, and use **Sign in with your identity provider**. Keep `auth.key_login` on until it works.

Behind a proxy that strips a path prefix, or terminates TLS without passing `X-Forwarded-Proto` to uvicorn, the server can't work out its own callback URL: set `QBT_RULES_OIDC_REDIRECT_URL` to the one you registered.

### OIDC sign-in fails

The sign-in page says it didn't work; the server log has one line saying why ("OIDC sign-in refused: ...", or "could not start"), and `GET /api/audit` an `auth.login_failed` entry with the reason. Never a token or the secret. By the reason:

- **The sign-in button is missing**: OIDC is off. `GET /api/health` lists why under `config_problems` (an unknown role in `oidc.group_roles`, a non-https issuer, no client ID, no group mapped).
- **"Could not read the provider's discovery document"**: the server can't reach the issuer URL (DNS, a firewall, TLS), or it isn't the issuer. `curl <issuer>/.well-known/openid-configuration` from the server's container.
- **"names another issuer"** or **"from another issuer (iss)"**: `oidc.issuer` differs from the provider's own. Copy it from authentik's provider page, trailing slash and all.
- **"for another client (aud)"**: `oidc.client_id` is not this provider's client ID.
- **"The token endpoint refused the code (HTTP 400/401)"**: a wrong client secret, or a redirect URI that differs from the registered one (see `oidc.redirect_url`).
- **"algorithm is not allowed"**: the provider signs with something other than RS256 or ES256 (authentik with no signing key signs HS256): give the provider a signing key.
- **"has expired"**: the server's or the provider's clock is off by more than a minute.
- **"state does not match"**, **"No sign-in was started"** or **"took too long"**: the sign-in started in another browser or tab, took over 10 minutes, or the cookie was blocked; start again from `/login`.
- **"Your account is in no group that has a role here"**: the user is in none of the groups in `oidc.group_roles`, or the ID token carries no `groups` claim (check the `profile` scope mapping, or set `oidc.group_claim` to the claim your provider uses).

Locked out? With `auth.key_login` on, the API-key form on `/login` always works. If it's off, set `QBT_RULES_AUTH_KEY_LOGIN=true` in the environment (never in a database or the dashboard) and restart.

### `403` where it used to work

Since roles, every route needs a role. `GET /api/me` shows yours. The API key's role is `auth.api_key_role` (`admin` by default); a webhook given a key whose role was lowered to `viewer` can no longer queue jobs (`operator`).

### `docker stop` takes 10 seconds

0.10.x ignored SIGTERM, so Docker waited and then killed it. 0.11 stops within a few seconds: it finishes the request in flight, gives a running job a few seconds, and joins the worker and scheduler threads. If it still takes the full timeout, check `docker logs` for "did not stop in time".

### Every API request answers `503 No API key is configured`

While OIDC sign-in is off too: the server started without `server.api_key` (or with the 0.10.x placeholder key, which is public and so ignored). `/api/health` lists it under `config_problems`. Set `QBT_RULES_SERVER_API_KEY_FILE` (or `QBT_RULES_SERVER_API_KEY`) and restart.

### `PUID and PGID must be numeric`

The entrypoint refuses non-numeric `PUID`/`PGID`. Give numbers (`1000`, Unraid's `99`/`100`), not user names.

### A setting in `config.yaml` has no effect

Check the startup log (or `qbt-rules config`) for `unknown key '…' in /etc/qbt-rules/config.yaml: did you mean '…'?`: a misspelt or misplaced key is ignored, and the setting keeps its default. The same goes for `unknown variable 'QBT_RULES_…'` and for a schedule variable logged as `ignored variable`, which is past the end of the list: entries are numbered from 0 with no gaps.

### A `_FILE` variable's value isn't picked up

The file named by a `QBT_RULES_..._FILE` variable doesn't exist, or the process can't read it. Check the path inside the container, and the file's owner and mode: the server runs as `PUID:PGID` (default `1000:1000`).

### Issue: "Connection refused" to qBittorrent

**Symptoms:**

```text
ConnectionError: Failed to connect to qBittorrent at http://localhost:8080
```

**Solutions:**

1. **Check qBittorrent Web UI is running:**
   - Open `http://localhost:8080` in browser
   - If not accessible, enable Web UI in qBittorrent settings

2. **Verify host/port in config:**

   ```yaml
   qbittorrent:
     host: http://localhost:8080  # Match your qBittorrent Web UI
   ```

3. **Check firewall rules:**

   ```bash
   # Linux: Allow port 8080
   sudo ufw allow 8080
   ```

4. **For remote qBittorrent, use full URL:**

   ```yaml
   qbittorrent:
     host: http://192.168.1.100:8080
   ```

### Issue: "qBittorrent did not answer in time"

**Symptoms:** a job fails with

```text
RequestTimeoutError: qBittorrent did not answer in time (Host: http://qbittorrent:8080; Timeout: 10 s to connect, 30 s to answer; Fix: ...)
```

or an action is logged as failed with the same message.

Every request to qBittorrent has a timeout (from 0.11.1): 10 s to connect and 30 s for the answer. qbittorrent-api retries a failed request, so a qBittorrent that accepts connections but never answers fails the job after about 4 minutes, rather than holding the worker for good. Check that its Web UI loads and that it isn't overloaded (a very large library, a slow disk, a recheck of many torrents). The timeout isn't configurable.

### Issue: "`any` beside `$ref` is ignored"

`qbt-rules validate` or the rules editor reports, for example:

```text
rules.yml:12:11: error: `any` beside `$ref` is ignored: the reference replaces this whole mapping. Put the reference and the `any:` as separate items of an `all:` list. (rules[0].conditions.all[0])
```

and loading the file logs a warning like `Rule 'tidy-public': keys beside a $ref are ignored, the reference replaces the whole mapping -- rules['tidy-public'].conditions.all[0]: any beside $ref conditions.public. ...`.

A mapping with a `$ref:` holds only the `$ref:`; everything beside it is dropped, so the rule matches (or acts) more widely than it reads. For a condition, move the other keys into their own item of an `all:` list; for an action, write it out in full or give that version its own `refs.actions` block. See [Reusable References](Reusable-References#a-ref-stands-alone). The file still loads in 0.11.x, with the keys ignored; from 0.12 it will not load.

### Issue: Rules not matching expected torrents

**Symptoms:**

- Rule conditions look correct but torrents aren't matched
- No actions applied when they should be

**Debugging steps:**

1. **Enable trace mode** (`QBT_RULES_LOGGING_TRACE_MODE=true` on the server, then restart), and run a job:

   ```bash
   docker exec qbt-rules qbt-rules execute --dry-run --context manual --wait
   ```

2. **Check condition evaluation:**

   ```text
   [TRACE] Rule: "Remove old torrents"
   [TRACE]   Condition: info.ratio >= 2.0
   [TRACE]   Result: False (actual: 1.5)
   [TRACE]   Rule skipped
   ```

3. **Verify field values:**

   ```bash
   # Check actual field values
   curl -X GET "http://localhost:8080/api/v2/torrents/info" \
     --cookie "SID=your_session_id"
   ```

4. **Common mistakes:**
   - Wrong field name (`info.name` not `info.torrent_name`)
   - Wrong operator (`==` for exact match, `contains` for substring)
   - Wrong value type (string `"1.0"` vs float `1.0`)
   - Collection fields not understood (see [Conditions](Conditions#collection-field-behavior))

### Issue: Actions not being applied

**Symptoms:**

- Conditions match but actions don't execute
- Logs show "skipping" messages

**Possible causes:**

1. **Dry-run mode enabled:**

   ```bash
   # Remove --dry-run to apply changes
   docker exec qbt-rules qbt-rules execute --context manual --wait
   ```

2. **Idempotent action already applied:**

   ```text
   [INFO] Torrent already stopped, skipping
   [INFO] Category already set to 'Movies', skipping
   ```

   This is normal behavior - action was already applied previously.

3. **Earlier rule matched with `stop_on_match: true`:**

   ```yaml
   - id: first-rule
     stop_on_match: true  # Prevents later rules from running
   ```

4. **Invalid action parameters:**

   ```text
   [ERROR] Invalid category name: 'Invalid/Category'
   ```

   Check parameter validation in logs.

### Issue: Regex patterns not matching

**Symptoms:**

- `matches` operator not finding expected torrents
- Pattern works in regex tester but not in rules

**Solutions:**

1. **Use raw strings in YAML:**

   ```yaml
   # Wrong: Backslashes interpreted by YAML
   value: '\d+'

   # Right: Single quotes preserve backslashes
   value: '(?i).*\d+.*'
   ```

2. **Test regex patterns:**

   ```python
   import re

   pattern = r"(?i).*[Ss]\d{2}[Ee]\d{2}.*"
   test_string = "Show.Name.S01E05.1080p"
   print(re.match(pattern, test_string))  # Should match
   ```

3. **Use `(?i)` for case-insensitive:**

   ```yaml
   - field: info.name
     operator: matches
     value: '(?i).*sample.*'  # Matches "Sample", "SAMPLE", "sample"
   ```

4. **Escape special characters:**

   ```yaml
   # To match literal dots
   value: '.*\.mkv$'  # Matches ".mkv" extension
   ```

### Performance Issues

#### Slow execution with many torrents

**Symptoms:**

- Rules take minutes to run
- High API call volume

**Solutions:**

1. **Put cheap `info.*` checks first in `all:`** (no separate pre-filter exists — `all()` evaluation short-circuits, so expensive fields later in the list never run once an earlier check fails):

   ```yaml
   conditions:
     all:
       - field: info.category
         operator: "=="
         value: "Movies"
       - field: info.state
         operator: "=="
         value: "downloading"
   ```

2. **Avoid expensive fields:**

   ```yaml
   # Fast: Uses cached info.* data
   - field: info.ratio
     operator: ">="
     value: 2.0

   # Slow: Requires API call per torrent
   - field: files.name
     operator: contains
     value: "sample"
   ```

3. **Use `stop_on_match`:**

   ```yaml
   - id: first-match-wins
     stop_on_match: true  # Don't evaluate remaining rules
   ```

4. **Run less frequently:**

   ```bash
   # Cron: Every 6 hours instead of hourly
   0 */6 * * * curl -s -X POST -H "X-API-KEY: $QBT_RULES_API_KEY" "http://qbt-rules:5000/api/execute?context=scheduled"
   ```

5. **Scope jobs** if they queue up faster than they're processed: jobs run one at a time (the server is one process, and `server.workers` must be `1`), so a `&hash=%I` webhook job is far cheaper than a whole-library sweep.

#### High memory usage

**Symptoms:**

- Container using excessive RAM
- Out of memory errors

The engine already evaluates torrents one at a time rather than loading everything into memory for batch processing, so memory use should stay flat regardless of library size. If you're still seeing high memory:

1. **Check the queue backend** — a very large backlog of completed jobs in SQLite/Redis can grow the queue database over time; confirm `queue.cleanup_after` (in `config.yaml`) is set to prune old job records
2. **Check for a stuck/looping job** via `qbt-rules jobs list` — a job retried indefinitely will keep accumulating log data
3. **Check the log level** — `DEBUG` keeps a lot of per-torrent detail in flight; `INFO` is enough day to day
