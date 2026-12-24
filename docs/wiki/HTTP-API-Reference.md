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
| `GET` | `/api/config/source` | config.yaml as text, read-only, with credentials masked |
| `GET` | `/api/contexts` | The contexts rules and the schedule refer to |
| `POST` | `/api/execute` | Queue a job |
| `GET` | `/api/health` | Queue and worker health |
| `GET` | `/api/jobs` | List jobs, newest first |
| `DELETE` | `/api/jobs/{job_id}` | Cancel a pending job |
| `GET` | `/api/jobs/{job_id}` | One job |
| `GET` | `/api/me` | Who is asking: sub, name, role and the session's CSRF token |
| `POST` | `/api/refactor/extract` | Extract a block of a rule into a new ref |
| `POST` | `/api/refactor/inline` | Inline a ref into everything that uses it |
| `GET` | `/api/refs` | Every reusable ref, raw and resolved |
| `POST` | `/api/refs` | Add a ref |
| `DELETE` | `/api/refs/{kind}/{name}` | Delete a ref |
| `GET` | `/api/refs/{kind}/{name}` | One reusable ref, raw and resolved |
| `PUT` | `/api/refs/{kind}/{name}` | Replace a ref's body |
| `POST` | `/api/refs/{kind}/{name}/rename` | Rename a ref and rewrite everything that uses it |
| `GET` | `/api/rules` | The ruleset as JSON, raw and resolved |
| `POST` | `/api/rules` | Add a rule |
| `GET` | `/api/rules/catalog` | The fields, operators and actions rules can use |
| `GET` | `/api/rules/export` | The ruleset as rules.yml YAML |
| `GET` | `/api/rules/history` | Previous versions of rules.yml, newest first |
| `GET` | `/api/rules/history/{version_id}` | One previous version's content |
| `POST` | `/api/rules/import` | Replace the whole ruleset with YAML text, as one revision |
| `POST` | `/api/rules/reorder` | Put every rule in a new order |
| `GET` | `/api/rules/revisions` | The ruleset's revisions, newest first |
| `GET` | `/api/rules/revisions/{revision}` | One revision: its ruleset, its text and its diff from the one before |
| `POST` | `/api/rules/revisions/{revision}/restore` | Make an earlier revision's ruleset the current one |
| `GET` | `/api/rules/source` | rules.yml as text, with its ETag |
| `POST` | `/api/rules/validate` | Validate a candidate rules.yml without saving it |
| `DELETE` | `/api/rules/{rule_id}` | Delete a rule |
| `GET` | `/api/rules/{rule_id}` | One rule, raw and resolved |
| `PUT` | `/api/rules/{rule_id}` | Replace a rule |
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
| editor | every write to the ruleset: `POST /api/rules/import`, `POST /api/rules`, `PUT`/`DELETE /api/rules/{rule_id}`, `POST /api/rules/reorder`, `POST /api/refs`, `PUT`/`DELETE /api/refs/{kind}/{name}`, `POST /api/refs/{kind}/{name}/rename`, `POST /api/refactor/extract` and `/inline` (previews too), `POST /api/rules/revisions/{revision}/restore` |
| admin | `GET /api/config/source` (the redacted `config.yaml`), `GET /api/audit` |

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

The ruleset from the state database, in execution order, with its `revision` (also the `ETag` header, the value a write will send as `If-Match`). Each rule has `id`, `position`, `enabled`, `raw` (as stored, `$ref`s and `${vars}` unexpanded) and `resolved` (expanded; `null` with `resolve_error` when it does not resolve). `GET /api/rules/{rule_id}` returns `{revision, rule}` or 404. The fixed paths under `/api/rules/` (`source`, `catalog`, `history`, `validate`, `export`, `import`, `revisions`, `reorder`) are served first, so a rule with one of those ids cannot be fetched by id; an id holding `/` cannot either. `POST /api/rules` refuses both.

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
| `POST /api/rules/import` | Replace every rule, ref and var with the YAML text, as one new revision (the editor's save). Body `{"content": "<yaml>"}` plus an `If-Match` header (or `"etag"` in the body) holding the ETag the edit started from. A text **without a `schedule` key leaves the schedule as it is**; `schedule: []` clears it. `200` saved or unchanged, with `{saved, revision, etag, modified_at, size, validation}`; `400` no content; `403` saving is turned off (`server.editor_enabled: false`) or the state database isn't writable; `412` the rules changed since that ETag (the response carries the current version as `current` and its `revision`); `422` validation found errors, or a value the database can't hold; `428` no ETag sent; `503` the state database is busy (another write holds it): try again. The reply's ETag is the revision this save made, even if another save lands right after. Unchanged means the text parses to the rules already stored: no revision is added. Comments are kept only in the revision's own text, not in the next export. Audited as `rules.import`. It replaced `PUT /api/rules/source`, which is **removed** (`405`) |
| `GET /api/rules/export` | The ruleset as `rules.yml` YAML (`application/yaml`, the `ETag` its revision): what `qbt-rules rules export` writes, schedule included, and what the import takes back |
| `GET /api/rules/history` | The earlier revisions, newest first: `{versions: [{id, saved_at, size}]}`, `id` the revision number |
| `GET /api/rules/history/<id>` | One revision's text: what it was saved or imported from, else its export (restore it with `POST /api/rules/revisions/{revision}/restore`); `404` if there's no such revision (any id that isn't a revision number, however long) |
| `GET /api/rules/catalog` | The fields, operators and action types the engine supports (the editor's autocomplete), plus the contexts `config.yaml`'s schedule fires |
| `GET /api/config/source` | `config.yaml` as text, read-only, with credentials masked |

They answer `503` when the server was started without a config to edit.

### Studio write endpoints

Structured edits of the ruleset in the state database (record 0011), for the Studio and scripts. Every one:

- needs the **editor** role, and refuses (`403`) while `server.editor_enabled` is `false`;
- takes `If-Match: "<revision>"`, the revision you read (`GET /api/rules` and the others give it, and the `ETag` header): `428` without one; `412` when the ruleset has moved on since, with the current `revision` in the body (`{"error", "message", "revision"}`): read again and retry;
- builds the whole new ruleset, validates it as a save is validated, and refuses (`422`, with `validation`, the validator's issues) anything that would not load or would misfire: a `$ref` left dangling, an unknown action, a reorder that misses a rule;
- stores it as **one revision** in one transaction with its audit entry (`rules.*` or `refs.*`, with the new `revision`), and answers `{revision, changed, ...}` with the `ETag` header. A write that changes nothing (`changed: false`) adds neither;
- applies to the next job and the scheduler's next tick, with no restart.

A body that is not the documented JSON is `400`; `409` is an id or name already taken; `404` a rule, ref or revision that does not exist.

| Method and path | Body | What it does |
|-----------------|------|--------------|
| `POST /api/rules` | `{rule, position?}` | Add a rule (its `id` and other keys as stored) at `position`, default the end. `201` with `{revision, changed, rule}`. Audited `rules.create` |
| `PUT /api/rules/{rule_id}` | `{rule}` | Replace a rule in its place; a body `id` must be the path's. `{revision, changed, rule}`. `rules.replace` |
| `DELETE /api/rules/{rule_id}` | | `{revision, changed, deleted}`. `rules.delete` |
| `POST /api/rules/reorder` | `{order: [ids]}` | Every rule id once, in the new order. `rules.reorder` |
| `POST /api/refs` | `{kind, name, body}` | Add a ref: `kind` is `conditions`, `actions`, `vars` or `meta`. `201` with `{revision, changed, ref}`. `refs.create` |
| `PUT /api/refs/{kind}/{name}` | `{body}` | Replace its body. `refs.replace` |
| `DELETE /api/refs/{kind}/{name}` | | Refused (`422`) while anything uses it. `refs.delete` |
| `POST /api/refs/{kind}/{name}/rename` | `{name}` | A condition or action block: every `$ref` to it rewritten; a var: every `${vars.name}`, whole or inside a string, and the instances' overrides; its `meta` follows. `{revision, changed, ref, changed_rules, changed_refs}`. `refs.rename` |
| `POST /api/refactor/extract` | `{rule, path, name, replace_copies?, dry_run?}` | The block at `path` in the rule (as `GET /api/analysis/refs` writes it: `conditions.all[0]`, `actions`, `actions[1:3]` for a run of actions) becomes the ref `<kind>.<name>` and a `$ref` to it; `replace_copies` replaces every identical block in a rule too. `refs.extract` |
| `POST /api/refactor/inline` | `{kind, name, keep?, dry_run?}` | Every `$ref` to the block becomes a copy of it (an action list spliced in); the ref goes unless `keep`. `refs.inline` |
| `POST /api/rules/revisions/{revision}/restore` | | That revision's ruleset, schedule included, as a new revision. `rules.restore` |

Extract and inline answer `{revision, changed, dry_run, ref: {kind, name, body}, changes: [{rule, before, after}], changed_refs}`. With `"dry_run": true` they are a **preview**: validated the same way (`422` if the result would be refused), nothing written or audited, and no `If-Match` needed (one sent is still checked).

The revisions are read with:

- `GET /api/rules/revisions`: `{total, limit, offset, revisions: [{revision, created_at, actor, source}]}`, newest first; `?limit=` (default 50, at most 200) and `?offset=`. `source` is `import`, `api`, `restore`, `cli` or `test`.
- `GET /api/rules/revisions/{revision}`: the entry plus `previous` (the revision before it, `0` for none), `ruleset` (its snapshot), `content` (the text it was imported from, else its export) and `diff` (a unified diff of the exports, from `previous` to it); `404` for no such revision.

There are no backup routes yet: record 0011's `POST /api/backup` and `POST /api/backup/restore` will be admin-only. Until then, back up and restore with the CLI's [`qbt-rules backup`](CLI-Reference) commands.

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

`actor` is the OIDC `sub`, `api-key:api-key` (the key on the request), `api-key:key` (a key-form sign-in) or `anonymous`. `action` is `auth.login`, `auth.login_failed`, `auth.login_denied`, `auth.logout`, `auth.denied` (`detail.needs` the role it needed), `http.write` (`detail.status` the answer), a ruleset write's (`rules.import`, `rules.create`, `rules.replace`, `rules.delete`, `rules.reorder`, `rules.restore`, `refs.create`, `refs.replace`, `refs.delete`, `refs.rename`, `refs.extract`, `refs.inline`: `detail.revision` the revision it made, written in the same transaction; a refused one leaves none), or a command's (`backup.restore`). `target` is the method and route. No entry holds a key, token, code or secret. `503` on a server without a state database.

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
| `413` | Request body over 2 MB |
| `500` | Unhandled server-side error. The body never carries the exception's text: check `docker logs` |
| `503` | `/api/health` reporting the server itself is unhealthy, `/readyz` not ready, or, on any authenticated endpoint, no API key configured on the server (`"message": "No API key is configured on the server: ..."`) |

The rules editor's endpoints add `412` (stale ETag), `422` (invalid rules), `428` (no ETag) and `503` (no config): see [above](#rules-editor-endpoints). The `error` names are fixed, whatever Python version runs the server: `413` is `Payload Too Large` and `422` is `Unprocessable Entity`, as in 0.10.x (Python 3.13 renamed them `Content Too Large` and `Unprocessable Content`), and `414` and `416`, if they ever reach the API, are `URI Too Long` and `Requested Range Not Satisfiable`. *(Changed in 0.11: `405` used to be an HTML page, and some `500`s carried the exception's text.)*
