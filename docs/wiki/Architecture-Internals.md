# Architecture Internals

How qbt-rules works inside: for contributors, reviewers and AI assistants. User-facing behaviour belongs on the other pages.

This page maps the codebase itself — which module does what, and how a job crosses process boundaries from HTTP request to qBittorrent API call. If you're looking for the *user-facing* condition/action evaluation model instead, see [Rules Architecture](Rules-Architecture).

## Overview

qbt-rules is one Python package and one binary, `qbt-rules`. Server mode runs one uvicorn process serving the FastAPI app, with a worker thread and a scheduler thread beside it; the worker pulls jobs from a SQLite or Redis queue, evaluates `rules.yml` against qBittorrent's torrents, and calls back into qBittorrent's Web API to act. Everything else (the CLI client, webhooks, cron, the dashboard) only submits jobs or reads results over HTTP.

```mermaid
flowchart LR
    client["CLI client / webhook / curl / dashboard"] -->|HTTP| web["api.py (FastAPI, uvicorn)"]
    sched["scheduler.py"] -->|enqueue| queue
    web -->|enqueue / read| queue[("queue_backends: SQLite or Redis")]
    worker["worker.py"] -->|dequeue / update| queue
    worker --> engine["engine.py + resolver.py"]
    engine -->|fields / actions| qbt["qbittorrent.py → qBittorrent Web API"]
    engine -.->|tracker.*| trackie["trackie.py → trackie"]
```

### Process boundaries

There's one binary (`qbt-rules`, `cli.py`'s Typer app) with two roles, chosen by its command:

- **Server mode** (`qbt-rules serve`): `server.py` runs `api.py`'s FastAPI app under uvicorn, one process. The app's lifespan starts `worker.py` and `scheduler.py` as background threads and, on SIGTERM or SIGINT, stops and joins them before the process exits. This is what runs continuously inside the Docker container.
- **Client mode** (`qbt-rules execute`, `jobs`, `stats`): submits a job to a running server over HTTP (`client.server_url`, `client.api_key`) and, with `--wait`, waits for and prints the result. This is what runs when you `docker exec qbt-rules qbt-rules execute --context X --wait`, or when a script hits the HTTP API with `curl` directly instead. `validate`, `rules list` and `config` read the local configuration and need no server.

Nothing in client mode touches qBittorrent directly — it only talks to the server's HTTP API. All qBittorrent access happens inside the server process, via the worker.

Because the server is one process, the scheduler fires once per cron tick and every metric is counted in one place. `server.workers` must be `1`; a higher value is refused at startup.

## Components

| Module | Responsibility |
|--------|-----------------|
| `cli.py` | The `qbt-rules` command (Typer): `serve`, `execute`, `jobs list/status/cancel`, `stats`, `validate`, `rules list`, `config`, `version`; the hint for the 0.10.x flags-only form. The [CLI Reference](CLI-Reference) is generated from it |
| `api_client.py` | The client commands' calls to a running server's JSON API, and their error messages |
| `cli_ui.py` | Table/JSON rendering for the data-display commands; the only place that prints |
| `api.py`, `api_rules.py`, `api_models.py` | The FastAPI app: the JSON API (jobs, health, stats, version, the rules editor's `/api/rules/*` and `/api/config/source`), `/healthz` and `/readyz`, `/api/me` and `/api/audit`, the security headers (a per-response CSP nonce), the `{"error", "message"}` error bodies, and the lifespan that runs the worker and scheduler threads. `api_models.py` describes the responses for the OpenAPI schema |
| `auth.py` | Roles and sign-in checks (design record 0010): `require_role(minimum)`, the one dependency every authenticated route and page takes (the API key as a service identity with `auth.api_key_role`, or a session; 401, 403, CSRF on a session's write), the key-form session, and the audit of sign-in, refusals and every write (`AuditWrites`, after the answer) |
| `oidc.py` | The OIDC sign-in (design record 0013), our own flow on `requests` and PyJWT: discovery and JWKS cached and fetched on first use, the code flow with PKCE, `state` and `nonce`, ID-token checks with an RS256/ES256 allow-list, groups to roles |
| `server.py` | Runs the app under uvicorn; the access-log filter (`logging.http_access`: drops every request when off, redacts `key=` when on) |
| `sessions.py` | The sign-in session shared by the JSON API and the dashboard (Starlette's `SessionMiddleware`, cookie `qbt_rules_session`): `sub`, `name`, `role` and its end; its signing key (`auth.session_secret` or `session.key`); its CSRF token |
| `web.py` | The [Dashboard](Dashboard) pages (`/`, `/jobs`, `/rules`, `/rules/edit`), the sign-in routes (`/login`, `/login/oidc`, `/auth/callback`, `/logout`), `/static` and, when enabled, `/metrics` (see [Metrics](Metrics)): FastAPI routes on the API's app, rendered with Jinja2, sharing its login session (`sessions.py`) |
| `templates/`, `static/` | Jinja2 templates for the dashboard — server-rendered HTML, no frontend build step — and the rules editor's script |
| `state.py` | The state database (design record 0009): SQLite at `state.path`, versioned migrations (a newer schema is refused, read-only), the `audit_log` table, the ruleset as `rules`, `refs`, `vars`, `schedule` and `ruleset_extra` rows assembled back into the dict `rules.yml` gives (`refs.vars` and a top-level `schedule:` list), every write one transaction and one revision (the ETag), the `settings` table (schema version 5: stored settings, key and JSON value, read read-only at start by `config.load_effective`), the one-time import at start of `rules.yml` and of `config.yaml`'s schedule (once per database, marked by an `import.schedule` audit entry), and YAML export; the daily rollup (`daily_rollup`, `daily_rule_rollup`), added by the worker as each job finishes and kept past `queue.cleanup_after` |
| `backup.py` | Backup archives (design record 0012): a `.tar.gz` of `manifest.json` and an SQLite online-backup copy of the state database; listing and pruning by name in `backup.path`; restore's checks on a scratch copy (caps, the two members, sha256, `integrity_check`, the schema against what the migrations create), the preview, and the restore itself (a pre-restore archive, then the rows copied from the `ATTACH`ed copy in one transaction, a revision and an audit entry). The scheduler runs the scheduled backup as a task in its own thread |
| `api_settings.py` | The settings routes (design records 0009 and 0011, admin only): `GET /api/settings` (each setting's value, source, lock, restart flag and check), `PUT` and `DELETE /api/settings/{key}`, each change checked as a start would load it and written with its audit entry in one transaction, and `apply_live`, which gives the running API config, rules config, worker, scheduler (the backup task) and log level the live settings |
| `analysis.py` | The server-side ref analysis behind `GET /api/analysis/refs`: where used, unused, inline copies, repeated blocks, the order check; pure functions over the ruleset dict |
| `api_studio.py` | The Studio's read routes: rules, refs, analysis, the daily rollup and the contexts (registered after `api_rules.py` so its fixed paths win over `/api/rules/{rule_id}`) |
| `config_store.py` | Reads and writes `rules.yml` for the editor when the rules are not on the state database (a `Config` built without one): ETags, conflict detection, the `.history/` of previous versions, a file lock so concurrent saves can't interleave |
| `rules_validation.py` | `rules.yml` validation for the editor and `qbt-rules validate`: YAML syntax, structure, then the engine's vocabulary |
| `schema.py` | Catalogue of every field namespace, operator and action type the engine implements, shared by the validator and the editor's autocomplete |
| `metrics.py` | Prometheus metrics (see [Metrics](Metrics)) on the app's registry (`app.state.metrics`, the module's own Prometheus text writer, record 0015): the state gauges set on each scrape, and the counters and histograms the worker, the scheduler and the HTTP middleware record, behind one lock since three threads change them |
| `worker.py` | Background thread that dequeues jobs and executes them via the engine; graceful shutdown handling |
| `scheduler.py` | Background thread that enqueues a job when a configured cron entry fires — see [Scheduling](Scheduling). Given a source (the rules config's `schedule`, from the state database) it reads the entries again each poll tick, so a schedule edit applies without a restart; an unchanged entry keeps its next fire time. It runs with no entries yet when it has a source |
| `queue_manager.py` | Abstract job-queue interface (`JobStatus` constants, enqueue/dequeue/status contract) |
| `queue_backends/` | Concrete implementations of that interface — SQLite (default) and Redis |
| `engine.py` | `RulesEngine` (orchestrator), `ConditionEvaluator`, and `ActionExecutor` — the actual rule evaluation and action dispatch logic |
| `resolver.py` | `RuleResolver` — expands `$ref:` and substitutes `${vars.x}` before a rule reaches the engine |
| `config.py` | The settings, on the [settings](https://github.com/andronics/settings) library (secrets as [secret](https://github.com/andronics/secret)'s `Secret`, record 0015): every key, its variable, default and check, the schedule (a list section, with its indexed variables) and the library's warnings; plus `${VAR}` expansion, the `server.*` aliases, and refusing what 0.11 removed; the database settings layer (record 0015): `STORABLE` and `LIVE_FIELDS`, the stored rows as a `settings.Layer` between the environment and the file, and `load_effective`, which loads twice (once to find the state database, then with its rows) and leaves out a stored value that fails its check |
| `config_loader.py` | The running configuration: the settings plus the rules, from the state database (hot-reloaded when its revision changes) or, for a `Config` built without one, from `rules.yml` (hot-reloaded when the file changes); either way checked by `check_rules_structure` and resolved by `RuleResolver` on the same plain dicts. Its `schedule` (plain `{cron, context}` dicts) is the state database's, checked against the revision on each read, unless the `QBT_RULES_SCHEDULE_*` variables replace it for the run; before `config.yaml`'s schedule has been imported, `config.yaml`'s |
| `qbittorrent.py` | Thin wrapper around the `qbittorrent-api` package — multi-version qBittorrent support |
| `trackie.py` | Client for [trackie](https://github.com/andronics/trackie)'s snapshot, behind the `tracker.*` fields |
| `errors.py` | User-facing exception types with actionable messages (no raw stack traces surfaced to users) |
| `log_setup.py` | Shared logging setup used by every other module |
| `utils.py` | Small stateless helpers: `parse_tags`, `is_older_than`/`is_newer_than`, `is_larger_than`/`is_smaller_than` |
| `__init__.py` | Package version, read from the installed metadata — see [Release Process](Release-Process) |

The template's skeleton modules `cli.py` (Typer) and `api.py` (FastAPI) are in the package too, but nothing runs them yet: later migration steps move the CLI and the HTTP API onto them, and this table changes with each.

### Queue backend abstraction

`queue_manager.py` defines the contract; `queue_backends/` provides SQLite and Redis implementations behind it. `worker.py` and `web.py` only ever talk to the abstract interface, so switching `queue.backend` between `sqlite` and `redis` in `config.yaml` doesn't touch either of them — only which backend module gets instantiated at startup changes. Adding a third backend (e.g. Postgres) means implementing the same interface in a new module under `queue_backends/` and wiring it into that instantiation point; no changes to `worker.py`/`web.py` should be needed.

## Data flow

1. A job arrives at `api.py` (`POST /api/execute`) or via the CLI client, which is really just an HTTP request under the hood — or `scheduler.py` enqueues one directly on a cron tick, bypassing the HTTP layer entirely (no API key check needed, since it's not going over the network). The API key is checked for every other submission path before anything else happens.
2. Either way, the job (context, optional hash) reaches `queue_manager.py`, which persists it through whichever backend is configured (`queue_backends/sqlite_queue.py` or `redis_queue.py`) with status `pending`.
3. `worker.py`'s background thread dequeues the job, marks it `processing`, and gets the rules through `config_loader.py` (reloading them from the state database if its revision moved) — which also initializes `resolver.py`'s `RuleResolver` if a `refs:` block is present.
4. For each rule, the resolver expands any `$ref:`/`${vars.x}` before the rule reaches `engine.py`. The engine's `ConditionEvaluator` checks `enabled`, then context, then evaluates `conditions:` per torrent (fetched via `qbittorrent.py`); matches are handed to `ActionExecutor`, which calls back into `qbittorrent.py` to actually act on qBittorrent.
5. The worker updates the job's status (`completed`/`failed`) and result summary back through `queue_manager.py`, which is what `qbt-rules jobs status`/`jobs list` or `GET /api/jobs` read back.

**Where state lives:** jobs and their results in the queue (`qbt-rules.db` in the state directory, or Redis); `config.yaml` in `/etc/qbt-rules` (read-only is fine), the rules, vars, schedule and their revisions in `state.db` in the state directory, the log on the console (see [In-Depth Configuration](In-Depth-Configuration#where-configuration-comes-from)). Nothing else is persisted: torrent fields are fetched fresh from qBittorrent for every job, and trackie's snapshot once per job that uses `tracker.*`.

## Design decisions

Why things are the way they are is recorded in [docs/design/](https://github.com/andronics/qbt-rules/tree/main/docs/design). Rejected ideas and the reasons are in [TODO.md](https://github.com/andronics/qbt-rules/blob/main/TODO.md) under "Decided against".

The decisions that shape the code most, from before design records were kept:

- **Client-server, with a persistent queue.** Every trigger (webhook, cron, manual, dashboard) becomes a queued job, so triggers are cheap and fire-and-forget, a burst of webhooks can't run rules concurrently against the same torrents, and jobs survive restarts.
- **File order is execution order.** No priority field: what you read top to bottom is what runs ([Rules Architecture](Rules-Architecture)).
- **Free-form contexts.** No fixed list of triggers: a context is any string the submitter and the rule agree on ([Contexts](Contexts)).
- **Resolve references before the engine.** `$ref`/`${vars.x}` are expanded by `resolver.py`, so the engine only ever sees plain rules ([Reusable References](Reusable-References)).
- **Idempotent actions.** Actions skip work that's already done, so re-running a context is always safe ([Actions](Actions)).
- **Fail safe on missing data.** A `tracker.*` field with missing or stale trackie data skips the rule for that torrent rather than matching on a guess ([Available Fields](Available-Fields)).
