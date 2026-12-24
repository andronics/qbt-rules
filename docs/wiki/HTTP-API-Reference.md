# HTTP API Reference

Complete reference for the HTTP API the server exposes (`api.py`, FastAPI under uvicorn) — this is what the CLI client, webhooks, and cron submitters all talk to underneath. For the higher-level "how do I submit a job" walkthrough, see [Contexts](Contexts); this page is the endpoint-by-endpoint detail.

The server listens on port 5000 by default. The live OpenAPI schema is served at `/openapi.json`, and interactive docs at `/docs`. The same schema is committed as [`docs/openapi.json`](https://github.com/andronics/qbt-rules/blob/main/docs/openapi.json): CI fails when it's stale, and a pull request that breaks it must say so (`feat!:`).

The server also serves the human-facing dashboard at the site root (`/`, `/jobs`, `/rules`, `/rules/edit`, `/login`, `/static`; HTML, not JSON) — see [Dashboard](Dashboard) — and, when enabled, a Prometheus `/metrics` endpoint in text exposition format — see [Metrics](Metrics). They're routes on the same app (web.py); the dashboard is left out of the schema, `/metrics` is in it (404 while `metrics.enabled` is off).

**Base URL:** `http://localhost:5000` (or whatever `listen.host`/`listen.port` you've configured)

## Endpoints

Generated from the code: don't edit the table, run `uv run scripts/gen-wiki.py`.

<!-- generated:start http-api -->
| Method | Path | Summary |
|---|---|---|
| `GET` | `/api/analysis/refs` | Where refs are used, unused, copied inline or repeated, and the order check |
| `GET` | `/api/audit` | The audit log, newest first |
| `POST` | `/api/backup` | Download a new backup archive of the state database |
| `POST` | `/api/backup/restore` | Restore a backup archive: preview it, then confirm |
| `GET` | `/api/config/source` | config.yaml as text, read-only, with credentials masked |
| `GET` | `/api/contexts` | The contexts rules and the schedule refer to |
| `POST` | `/api/execute` | Queue a job |
| `GET` | `/api/health` | Queue and worker health |
| `GET` | `/api/jobs` | List jobs, newest first |
| `DELETE` | `/api/jobs/{job_id}` | Cancel a pending job |
| `GET` | `/api/jobs/{job_id}` | One job |
| `GET` | `/api/me` | Who is asking: sub, name, role and the session's CSRF token |
| `GET` | `/api/refs` | Every reusable ref, raw and resolved |
| `GET` | `/api/refs/{kind}/{name}` | One reusable ref, raw and resolved |
| `GET` | `/api/rules` | The ruleset as JSON, raw and resolved |
| `GET` | `/api/rules/catalog` | The fields, operators and actions rules can use |
| `GET` | `/api/rules/history` | Previous versions of rules.yml, newest first |
| `GET` | `/api/rules/history/{version_id}` | One previous version's content |
| `GET` | `/api/rules/source` | rules.yml as text, with its ETag |
| `PUT` | `/api/rules/source` | Save rules.yml |
| `POST` | `/api/rules/validate` | Validate a candidate rules.yml without saving it |
| `GET` | `/api/rules/{rule_id}` | One rule, raw and resolved |
| `GET` | `/api/settings` | Every setting: value, source, whether it is locked or needs a restart |
| `DELETE` | `/api/settings/{key}` | Remove a stored setting: back to the config file or the default |
| `PUT` | `/api/settings/{key}` | Store a setting's value in the state database |
| `GET` | `/api/stats` | Job counts and timings |
| `GET` | `/api/stats/daily` | The daily rollup of finished jobs |
| `GET` | `/api/version` | The running version |
| `GET` | `/healthz` | Liveness: the process is up |
| `GET` | `/metrics` | Prometheus metrics (text exposition) |
| `GET` | `/readyz` | Readiness: able to serve requests |
<!-- generated:end http-api -->

What each route needs (see [Authentication](#authentication)): the least role, from the API key (its role is `auth.api_key_role`, `admin` by default) or a signed-in session. Each role can do what the ones before it can.

| Role | Routes |
|------|--------|
| none | `GET /healthz`, `GET /readyz`, `GET /api/health`, `GET /api/version`; the sign-in routes `/login`, `GET /login/oidc`, `GET /auth/callback`, `POST /logout` (not in the schema) |
| the key only | `GET /metrics` (never a session) |
| viewer | every `GET` under `/api` below not named otherwise, `POST /api/rules/validate`, `GET /api/me`, and the dashboard pages |
| operator | `POST /api/execute`, `DELETE /api/jobs/{job_id}`, and starting a job from the Jobs page |
| editor | `PUT /api/rules/source` |
| admin | `GET /api/config/source` (the redacted `config.yaml`), `GET /api/audit`, `POST /api/backup`, `POST /api/backup/restore` |

A test walks every route the app serves and fails if one is missing from the role tests, so a new route cannot skip its role.

### Probes

`/healthz` (liveness) answers `200 {"status":"ok"}` as long as the process serves HTTP, and depends on nothing: it's what the image's `HEALTHCHECK` polls. `/readyz` (readiness) answers `503` while the server is starting, or when the worker or scheduler thread has died (the message names it). Orchestrators should restart on the first and route traffic on the second. [`/api/health`](#get-apihealth) is the detailed check: queue, worker and stuck jobs.

### Timestamps

Every timestamp is ISO 8601 in UTC (`"2026-01-15T10:30:00.123456+00:00"`), with either queue backend. *(Changed in 0.11: with the SQLite backend, job timestamps used to be RFC 822 dates such as `"Thu, 15 Jan 2026 10:30:00 GMT"`.)*

### POST /api/execute

Queue a job for execution.

| Query Parameter | Required | Description |
|------------------|----------|-------------|
| `context` | No | Context string to match against rules' `context:` field. Omit for context-agnostic rules only |
| `hash` | No | Restrict evaluation to a single torrent (its 40-char hex hash) |
| `dry_run` | No | `true` to run this job in dry-run mode: rules are evaluated and actions logged as "Would …", nothing changes. Accepts `true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`; anything else is a `400`. It can only add dry-run: on a server configured for dry-run, every job is dry-run *(v0.10.0+)* |
| `key` | Yes* | API key (*or use the `X-API-Key` header instead) |

**Response — `202 Accepted`:**

```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "context": "nightly",
  "hash": null,
  "dry_run": false,
  "status": "pending",
  "created_at": "2026-01-15T10:30:00.123456+00:00",
  "started_at": null,
  "completed_at": null,
  "result": null,
  "error": null
}
```

Errors: `400` invalid parameters, `401` unauthorized, `403` a session request without its CSRF token, `500` internal error.

A failed job's `error` is one line naming the exception, for example `ConnectionError: Cannot reach qBittorrent server (Host: http://qbittorrent:8080; Error: ...; Fix: Check that qBittorrent is running and the host/port are correct)`, at most 500 characters. The full traceback is in the server log (`docker logs`). *(Changed in 0.11: it used to hold the whole traceback, which `execute --wait` and `jobs status` printed.)*

### GET /api/jobs

List jobs with filtering and pagination.

| Query Parameter | Required | Description |
|------------------|----------|-------------|
| `status` | No | One of `pending`, `processing`, `completed`, `failed`, `cancelled` |
| `context` | No | Filter by context |
| `limit` | No | Max results, default `50`, at most `100` (a larger value is capped) |
| `offset` | No | Pagination offset, default `0` |
| `key` | Yes | API key |

**Response — `200 OK`:**

```json
{
  "total": 150,
  "limit": 50,
  "offset": 0,
  "jobs": [ { "job_id": "...", "context": "nightly", "status": "completed", "...": "..." } ]
}
```

`total` counts the jobs matching `status` and `context`, before `limit` and `offset`; `limit` is the limit applied. An invalid `status`, or a `limit` or `offset` that isn't a whole number of 0 or more, returns `400`. *(Changed in 0.11: `total` used to ignore `context`, `limit` echoed the value asked for, and a non-numeric `limit` was a `500`.)*

### GET /api/jobs/\<job_id\>

Fetch a single job by its UUID. `200` with the job object, or `404` if it doesn't exist.

A **completed** job's `result` (v0.7+) looks like:

```json
{
  "total_torrents": 42,
  "torrents_processed": 3,
  "rules_matched": 4,
  "actions_executed": 3,
  "actions_skipped": 1,
  "errors": 0,
  "dry_run": false,
  "by_rule": {
    "force-start-public-capped": { "matched": 2, "actions_executed": 2, "actions_skipped": 0, "errors": 0 },
    "tag-private-trackers": { "matched": 2, "actions_executed": 1, "actions_skipped": 1, "errors": 0 }
  }
}
```

`by_rule` is keyed by each rule's `id` --
see [Rules-Architecture](Rules-Architecture#rule-identity-id-and-metadescription). Every
enabled rule that ran appears here, even with all-zero counts, if it matched
nothing; a disabled rule never appears. Jobs completed before v0.7 won't have
this key at all -- treat its absence the same as an empty object.

### DELETE /api/jobs/\<job_id\>

Cancel a **pending** job. `200` on success; `400` if the job has already moved past `pending` (processing/completed/failed/cancelled jobs can't be cancelled); `404` if the job doesn't exist.

```json
{ "job_id": "550e8400-...", "status": "cancelled", "message": "Job cancelled successfully" }
```

### GET /api/health

No authentication required. The image's healthcheck polls [`/healthz`](#probes) instead, which depends on nothing; this one checks the queue and the worker.

**Response — `200 OK` (healthy):**

```json
{
  "status": "healthy",
  "version": "0.5.9",
  "queue": { "backend": "SQLiteQueue", "pending_jobs": 2, "processing_jobs": 0 },
  "worker": { "status": "running", "last_job_completed": "2026-01-15T10:25:00+00:00" },
  "timestamp": "2026-01-15T10:30:00.000000+00:00"
}
```

A server started without a setting it needs (no `server.api_key`) is still healthy, since restarting it wouldn't help, but adds `"config_problems": ["server.api_key is not set, ..."]`, one sentence per problem naming what to set. The key is absent when there are none.

**Response — `503` (unhealthy)** if the queue backend is unreachable, the worker thread has died, or more than 5 jobs are stuck in `processing` at once — the `errors` array names which.

### GET /api/stats

Aggregate counters and performance data.

```json
{
  "jobs": { "total": 500, "pending": 1, "processing": 0, "completed": 490, "failed": 8, "cancelled": 1 },
  "performance": { "average_execution_time": "1.24s" },
  "queue": { "backend": "SQLiteQueue", "depth": 1 },
  "worker": { "status": "running", "last_job_completed": "2026-01-15T10:25:00+00:00" },
  "timestamp": "2026-01-15T10:30:00.000000+00:00"
}
```

### GET /api/stats/daily

The daily rollup: every finished job is added to it when it completes, in the state database, so it outlives `queue.cleanup_after`. Days are UTC dates. 503 without the state database.

| Query Parameter | Default | Description |
|---|---|---|
| `from`, `to` | the last 30 days, ending today | `YYYY-MM-DD`, both included; at most 366 days (400 otherwise) |
| `by` | `day` | `day` or `context`: `jobs`, `failures`, `run_seconds`, `torrents_processed`, `actions_executed`, `actions_skipped`; `rule`: `rule`, `matched`, `actions_executed`, `actions_skipped`, `errors` (a rule that matched nothing and did nothing is not stored) |
| `context` | none | Only jobs with this context |

```json
{ "from": "2026-12-01", "to": "2026-12-03", "by": "day", "context": null,
  "rows": [ { "day": "2026-12-01", "jobs": 12, "failures": 1, "run_seconds": 14.2, "torrents_processed": 90, "actions_executed": 7, "actions_skipped": 0 } ] }
```

### GET /api/contexts

The contexts rules and the schedule refer to, each with its `source`: a list of `rule` and/or `schedule`.

```json
{ "contexts": [ { "name": "nightly", "source": ["schedule"] }, { "name": "weekly", "source": ["rule", "schedule"] } ] }
```

### GET /api/rules and GET /api/rules/{rule_id}

The ruleset from the state database, in execution order, with its `revision` (also the `ETag` header, the value a write will send as `If-Match`). Each rule has `id`, `position`, `enabled`, `raw` (as stored, `$ref`s and `${vars}` unexpanded) and `resolved` (expanded; `null` with `resolve_error` when it does not resolve). `GET /api/rules/{rule_id}` returns `{revision, rule}` or 404. The fixed paths under `/api/rules/` (`source`, `catalog`, `history`, `validate`) are served first, so a rule with one of those ids cannot be fetched by id; an id holding `/` cannot either.

### GET /api/refs and GET /api/refs/{kind}/{name}

The reusable blocks, as `{revision, refs: [{kind, name, raw, resolved, resolve_error}]}`; `kind` is the group in `refs:` (`conditions`, `actions`, `vars`, `meta`). `resolved` expands the block's own `$ref`s and `${vars.*}`; it is `null` with `resolve_error` when that fails, which includes a block that uses `${rule.*}` (only a rule can supply it). The second form returns `{revision, ref}` or 404.

### GET /api/analysis/refs

Computed on the server from the current ruleset: `where_used` (for each condition, action and var, the `rules` and `refs` using it), `undefined` (used, never defined), `unused` (no rule reaches it, directly or through another ref a rule reaches), `inline_copies` (a rule spells out a block a ref already holds), `repeated_blocks` (the same block written in several places and not yet a ref, outermost first) and `order_check` (a rule an earlier enabled `stop_on_match` rule always takes the torrent from, because it runs wherever this one does and has the same conditions or none). Plus `revision`.

### GET /api/version

No authentication required.

```json
{ "version": "0.5.9", "api_version": "1.0", "python_version": "3.11.7" }
```

### Job Lifecycle

`pending` → `processing` → `completed` **or** `failed`. A `pending` job can additionally move to `cancelled` via `DELETE /api/jobs/<job_id>`; once a job leaves `pending`, cancellation is no longer possible — let it finish and check the result instead.

### Polling for Completion

`/api/execute` returns immediately (`202`) with a `pending` job — it doesn't wait for the rules to actually run. To get the result synchronously, either use `qbt-rules execute --wait`, or poll:

```bash
JOB_ID=$(curl -s -X POST "http://localhost:5000/api/execute?context=nightly&key=$KEY" | jq -r .job_id)

until [ "$(curl -s "http://localhost:5000/api/jobs/$JOB_ID?key=$KEY" | jq -r .status)" != "pending" ] && \
      [ "$(curl -s "http://localhost:5000/api/jobs/$JOB_ID?key=$KEY" | jq -r .status)" != "processing" ]; do
  sleep 1
done

curl -s "http://localhost:5000/api/jobs/$JOB_ID?key=$KEY" | jq .result
```

### Rules editor endpoints

The dashboard's rules editor (`/rules/edit`) is a static page; everything it shows and saves goes through these JSON endpoints, which scripts can use too:

| Method and path | What it does |
|-----------------|--------------|
| `GET /api/rules/source` | The rules as YAML text, exported from the state database: `{content, etag, modified_at, size, path, editable, readonly_reason}`, with an `ETag` header. The ETag is the ruleset's revision number (`"0"` before the first), `path` the state database |
| `POST /api/rules/validate` | Validate a candidate without saving it. Body `{"content": "<yaml>"}`; returns `{valid, issues, counts, summary}`, each issue with its severity, message, path and line/column |
| `PUT /api/rules/source` | **Deprecated** (the Studio's structured edits replace it). Replace every rule and ref with the YAML text, as one new revision. Body `{"content": "<yaml>"}` plus an `If-Match` header (or `"etag"` in the body) holding the ETag the edit started from. `200` saved or unchanged; `400` no content; `403` saving is turned off (`server.editor_enabled: false`) or the state database isn't writable; `412` the rules changed since that ETag (the response carries the current version); `422` validation found errors, or a value the database can't hold; `428` no ETag sent; `503` the state database is busy (another write holds it): try again. The reply's ETag is the revision this save made, even if another save lands right after. Unchanged means the text parses to the rules already stored: no revision is added. Comments are kept only in the revision's own text, not in the next export |
| `GET /api/rules/history` | The earlier revisions, newest first: `{versions: [{id, saved_at, size}]}`, `id` the revision number |
| `GET /api/rules/history/<id>` | One revision's text: what it was saved or imported from, else its export (restore it by saving it); `404` if there's no such revision (any id that isn't a revision number, however long) |
| `GET /api/rules/catalog` | The fields, operators and action types the engine supports (the editor's autocomplete), plus the contexts `config.yaml`'s schedule fires |
| `GET /api/config/source` | `config.yaml` as text, read-only, with credentials masked |

They answer `503` when the server was started without a config to edit.

### POST /api/backup

Admin only. Answers with a new backup archive of the state database as a download (`application/gzip`, `Content-Disposition: attachment; filename="qbt-rules-backup-<time>.tar.gz"`, `Cache-Control: no-store`): the archive [`qbt-rules backup create`](CLI-Reference) writes (record 0012), `manifest.json` and an online-backup copy of the database, never the job queue or a secret. It holds the rules and the audit log: keep it private. It is not written to `backup.path`, so it is neither kept on the server nor pruned. Audited as `backup.download` with the archive's name, `sha256` and size.

```bash
curl -fsS -X POST -H "X-API-Key: $KEY" -o qbt-rules-backup.tar.gz http://localhost:5000/api/backup
```

### POST /api/backup/restore

Admin only. The archive is the raw request body (`Content-Type: application/gzip`), at most `backup.max_upload_mb` (64 MB; `413` past it, whether declared or streamed). Two calls, so a restore is always of the archive that was previewed:

1. `?preview=1`: the archive is checked as `qbt-rules backup verify` checks it (size, members, checksum, schema, integrity, ruleset) and the answer shows what a restore would change. Nothing changes.

   ```json
   {"archive": {"app_version": "0.12.0", "counts": {"audit": 40, "refs": 2, "revisions": 9, "rules": 5, "settings": 0}, "created": "2026-12-24T03:00:00+00:00", "schema_version": 4}, "current": {"counts": {"audit": 52, "refs": 2, "revisions": 12, "rules": 6, "settings": 0}}, "diff": {"other": {"added": [], "changed": [], "removed": []}, "refs": {"added": [], "changed": ["conditions.hd"], "removed": []}, "rules": {"added": [], "changed": ["tag-hd"], "removed": ["new-rule"], "reordered": false}}, "scope": "rules", "sha256": "<the archive's sha256>", "warnings": []}
   ```

2. The same archive again with `?confirm=<that sha256>` and the same `scope`: checked again, then `qbt-rules-pre-restore-<time>.tar.gz` (the state before, never pruned) is written into `backup.path`, and the rows are copied in one transaction as a new revision, with a `backup.restore` audit entry.

   ```json
   {"pre_restore": "qbt-rules-pre-restore-20261224T101500Z.tar.gz", "restored": true, "revision": 13, "scope": "rules", "sha256": "<the archive's sha256>", "tables": ["rules", "refs", "vars", "schedule", "ruleset_extra"]}
   ```

`?scope=rules` (the default) replaces the rules, refs, vars and schedule; `?scope=all` also the settings, the audit log and the daily rollup. Without `confirm` the answer is `428`; with a `sha256` that is not this archive's, or for an archive this server has not previewed in the last 30 minutes, `412` (a restart forgets previews, and a restore uses its preview up: preview again); in a `scope` the archive was not previewed in, `409` (`previewed_scope` lists the ones it was), so a preview of the rules alone can't be confirmed as `all`, which would also replace the audit log. A refused archive is `422`, with the reason, and changes nothing. Everyone stays signed in: the session signing key is outside the state database. A session needs its `X-CSRF-Token`, as for any write.

```bash
curl -fsS -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/gzip" --data-binary @qbt-rules-backup.tar.gz "http://localhost:5000/api/backup/restore?preview=1"
curl -fsS -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/gzip" --data-binary @qbt-rules-backup.tar.gz "http://localhost:5000/api/backup/restore?confirm=<sha256>&scope=rules"
```

### GET /api/me

Who is asking, for a page that shows the user and hides what the role can't do. Any role.

```json
{"csrf": "<the session's X-CSRF-Token>", "name": "Ann Example", "role": "editor", "sub": "<the provider's subject>", "via": "oidc"}
```

`via` is `oidc` (an OIDC sign-in), `key` (a key-form sign-in) or `api-key` (the key on this request, whose `sub` is `api-key` and `csrf` null). Sent with `Cache-Control: no-store`.

### GET /api/audit

The audit log, newest first: every sign-in, failed sign-in, sign-in refused for having no role, sign-out, request refused for its role, and write, plus the CLI's restores. Admin only. `?limit=` (default 50, at most 200) and `?offset=`.

```json
{"entries": [{"action": "http.write", "actor": "<sub>", "created_at": "2026-12-24T10:00:00+00:00", "detail": {"role": "operator", "status": 202}, "id": 7, "target": "POST /api/execute"}], "limit": 50, "offset": 0, "total": 7}
```

`actor` is the OIDC `sub`, `api-key:api-key` (the key on the request), `api-key:key` (a key-form sign-in) or `anonymous`. `action` is `auth.login`, `auth.login_failed`, `auth.login_denied`, `auth.logout`, `auth.denied` (`detail.needs` the role it needed), `http.write` (`detail.status` the answer), `settings.set` and `settings.reset` (`target` the key; `detail.old`, `detail.new`, `detail.old_source`), `backup.download`, `backup.restore`, or `audit.prune` (`detail.removed`: entries older than `audit.cleanup_after`, 365 days by default, were deleted). `target` is the method and route. No entry holds a key, token, code or secret. `503` on a server without a state database.

### Settings

Admin only (design records 0009 and 0011). Where each setting's value comes from, and saving one in the state database; [In-Depth Configuration](In-Depth-Configuration#stored-settings) lists what may be stored and what applies at once.

**`GET /api/settings`** gives every setting but the schedule, and `warnings`: stored rows that are not used (a value that fails its check, a key that is never stored), each naming its key, which `DELETE` removes:

```json
{"settings": [{"check": {"choices": ["DEBUG", "INFO", "WARNING", "ERROR"], "name": "one_of"}, "default": "INFO", "description": "Log level: ...", "key": "logging.level", "locked": false, "locked_by": null, "restart": false, "secret": false, "set": true, "source": "stored", "storable": true, "type": "str", "value": "DEBUG"}], "warnings": []}
```

- `source` is `_FILE`, `env`, `stored`, `file` or `default`, in that order of precedence.
- `locked` is true when a variable sets it (`locked_by` names the variable) or it is never stored (`storable` false: bootstrap and sign-in settings and every secret).
- `restart` is true when the server reads it at start only; `value` is what the next start uses.
- A secret's `value` and `default` are always null: `set` says whether it has one.
- `check` is what the value must be: `name` (`port`, `positive`, `non_negative`, `one_of`, `cron`, `duration`, `decimal`, `one_process`) with `min`, `max` or `choices`.

**`PUT /api/settings/{key}`** with `{"value": <bool, int or text>}` (a number for `integrations.trackie.timeout`, stored as its text) stores it, and **`DELETE /api/settings/{key}`** removes the stored value (the setting falls back to `config.yaml` or its default; with none stored, nothing is written). Both answer `{"setting": {...as above}, "applied": "now"}`, or `"applied": "restart"` for a setting used from the next start. A one-of value is stored in its declared spelling (`debug` as `DEBUG`).

- `404`: no such setting.
- `409`: a `PUT` of a setting a variable sets (the message names the variable to unset), or of one that is never stored. A `DELETE` while a variable sets it is allowed: it only removes a stale stored row.
- `422`: the value fails the setting's check or its type, or the configuration with it would not load; nothing is written.

Each change is one `settings.set` or `settings.reset` audit entry, written with it in one transaction. Only the saved setting is applied: a live setting changed in `config.yaml` since the start still waits for the next one. A `POST /api/backup/restore` with `scope=all` replaces the stored settings and applies the live ones at once. A session needs `X-CSRF-Token`.

## Authentication

The API key is a service identity, for the CLI, scripts and webhooks: send it as a header (preferred) or a query parameter.

```bash
# Header (keeps the key out of logs and URLs)
curl -X POST -H "X-API-Key: YOUR_KEY" "http://localhost:5000/api/execute?context=nightly"

# Query parameter
curl -X POST "http://localhost:5000/api/execute?context=nightly&key=YOUR_KEY"
```

Its role is `auth.api_key_role` (`admin` by default, which is what the key could always do). A missing or wrong key is `401 Unauthorized`; a key whose role is too low for the route is `403`; a server with no key configured answers `503` to a key (and to everything, while OIDC sign-in is off too). The key is compared in constant time, and the access log replaces any `key=` in a URL with `[REDACTED]`. A wrong key is a `401` even with a session.

A browser signs in on the dashboard (`/login`), with OIDC or the key form, and gets the session cookie `qbt_rules_session`, which carries its `sub`, `name` and `role` ([Security](Security#sign-in-and-roles)). Every route above accepts that session, except `/metrics`. A state-changing request (`POST`, `PUT`, `DELETE`) riding on a session must also send the page's `X-CSRF-Token` header (`GET /api/me` gives it), or it gets `403`. *(Changed with sign-in roles, record 0010: roles, and the session's own signing key, so every earlier sign-in ends once on upgrade. A session may now cancel a job and start one.)*

## Errors

Every non-2xx response follows the same shape:

```json
{ "error": "Unauthorized", "message": "Invalid or missing API key" }
```

| Status | Meaning |
|--------|---------|
| `400` | Invalid request parameters: a bad `status` or `dry_run`, a `limit`/`offset` that isn't a whole number of 0 or more, or a body without its `content` string |
| `401` | Missing or incorrect API key |
| `403` | A session request without its CSRF token, or saving `rules.yml` when it can't be saved |
| `404` | Job ID, saved version (or endpoint) not found |
| `405` | The path exists but not with that method (the `Allow` header lists the ones it takes) |
| `413` | Request body over 2 MB (a backup archive: over `backup.max_upload_mb`) |
| `500` | Unhandled server-side error. The body never carries the exception's text: check `docker logs` |
| `503` | `/api/health` reporting the server itself is unhealthy, `/readyz` not ready, or, on any authenticated endpoint, no API key configured on the server (`"message": "No API key is configured on the server: ..."`) |

The rules editor's endpoints add `412` (stale ETag), `422` (invalid rules), `428` (no ETag) and `503` (no config): see [above](#rules-editor-endpoints). The restore route adds `409` (a scope not previewed), `412` (not an archive previewed lately), `422` (a refused archive) and `428` (no `confirm`). The `error` names are fixed, whatever Python version runs the server: `413` is `Payload Too Large` and `422` is `Unprocessable Entity`, as in 0.10.x (Python 3.13 renamed them `Content Too Large` and `Unprocessable Content`), and `414` and `416`, if they ever reach the API, are `URI Too Long` and `Requested Range Not Satisfiable`. *(Changed in 0.11: `405` used to be an HTML page, and some `500`s carried the exception's text.)*
