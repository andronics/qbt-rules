# CLI Reference

There's one command, `qbt-rules`, and it takes a command first:

- **`qbt-rules serve`** runs the server: the HTTP API, the dashboard, the background worker and the scheduler. This is what the container runs (the image's `CMD`).
- **`qbt-rules execute`**, **`jobs`** and **`stats`** talk to a running server over HTTP: queue a job, or ask about jobs.
- **`qbt-rules validate`**, **`rules list`** and **`config`** work on the local configuration, with no server needed.

`qbt-rules --help` lists the commands, and `qbt-rules <command> --help` shows a command's options. In the container, run commands through `docker exec`: it goes through the same entrypoint as the server, so it runs as the same user and reads the same configuration.

```sh
docker exec qbt-rules qbt-rules execute --context manual --wait
```

## The qBittorrent hook

qBittorrent's "Run external program" (Tools → Options → Downloads) can queue a job for the torrent that was just added or finished. `%I` is the torrent's info hash:

```sh
qbt-rules execute --context torrent-imported --hash "%I"
```

With qBittorrent and qbt-rules in separate containers, run it in the qbt-rules container (`docker exec qbt-rules qbt-rules execute --context torrent-imported --hash "%I"`), or call the HTTP API with `curl` instead (see [Contexts](Contexts#wiring-up-qbittorrent-webhooks)). Use `--context download-finished` on the "torrent finished" hook. The client reads `client.server_url` and `client.api_key` (`QBT_RULES_CLIENT_SERVER_URL`, `QBT_RULES_CLIENT_API_KEY_FILE`); the key falls back to `server.api_key`, so inside the server's container nothing needs setting.

## Commands

Generated from the code: don't edit, run `uv run scripts/gen-wiki.py`.

<!-- generated:start cli -->
### `qbt-rules backup create`

Write a backup archive of the state database (state.path), mode 0600.

A .tar.gz of manifest.json and an SQLite online-backup copy of the database, taken
consistently while the server runs. Rules, refs, revisions and the audit log are in it; the
job queue and secrets are not. Into backup.path (the default), older scheduled-style
archives past backup.keep are then deleted. An existing file is never overwritten.

| Argument | Description |
|---|---|
| `[FILE]` | Where to write it: a new file, or a directory (default: backup.path). |

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules backup list`

List the archives in backup.path, oldest first: scheduled-style and pre-restore ones.

| Option | Environment variable | Description |
|---|---|---|
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules backup restore`

Restore an archive into the state database, after checking it and showing a preview.

Checked as `backup verify` checks it; a refused archive changes nothing and exits 2.
Before anything changes, the current state is written to backup.path as
qbt-rules-pre-restore-<time>.tar.gz, which pruning never deletes. The rows are then copied
in one transaction, as a new revision, with an audit entry; a running server picks the
rules up on its next job. Revisions are kept: the restore adds one.

| Argument | Description |
|---|---|
| `FILE` | The backup archive. |

| Option | Environment variable | Description |
|---|---|---|
| `--scope` |  | rules: the rules, refs and the rest of the ruleset. all: also settings and the audit log. |
| `--yes`, `-y` |  | Restore without asking, after the preview. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules backup verify`

Check an archive as a restore would, changing nothing. Exits 2 if it is refused.

The size caps, the two known members, the manifest and its sha256 (corruption, not
tampering), PRAGMA integrity_check and the schema on a scratch copy, a schema no newer than
this version's (an older one is migrated, on the copy), and the rules' structure.

| Argument | Description |
|---|---|
| `FILE` | The backup archive. |

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules config`

Print the effective configuration and where each value came from. Secrets: set or unset.

A source is a variable, `file`, `stored` (the state database, saved from the Settings
screen or `PUT /api/settings/{key}`) or `default`.

The schedule is the one the server runs: the state database's once it holds the rules,
unless the QBT_RULES_SCHEDULE_* variables replace it.

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules execute`

Queue a job on the running server, for a context and one torrent or all of them.

The server is `client.server_url`, and the key `client.api_key` (else `server.api_key`).
qBittorrent's "Run external program" calls this with the torrent's hash:
`qbt-rules execute --context torrent-imported --hash "%I"`

| Option | Environment variable | Description |
|---|---|---|
| `--context` |  | Run the rules for this context (any name your rules use). Without it, only rules with no context run. |
| `--hash` |  | Only this torrent (its 40-character info hash, qBittorrent's %I). Without it, every torrent. |
| `--wait` |  | Wait for the job to finish (up to 5 minutes); exit 1 if it fails. |
| `--dry-run` |  | Log what the rules would do and change nothing. |
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules health`

Exit 0 if the running server answers its health endpoint with 2xx, 1 if not.

The image's HEALTHCHECK runs it (template-python decision 0010). It reads the config as
serve does and asks http://<listen.host>:<listen.port>, or 127.0.0.1 when listen.host is
0.0.0.0 or ::. One line on stderr says why it failed; nothing is printed on success.

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |
| `--ready` |  | Ask /readyz (readiness) instead of /healthz (liveness). |
| `--timeout` |  | Seconds to wait for the answer. |

### `qbt-rules jobs cancel`

Cancel a job that hasn't started (pending). Exits 1 once it has.

| Argument | Description |
|---|---|
| `JOB_ID` | The job's ID. |

| Option | Environment variable | Description |
|---|---|---|
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules jobs list`

List recent jobs, newest first.

| Option | Environment variable | Description |
|---|---|---|
| `--status` |  | Only jobs in this state: pending, processing, completed, failed or cancelled. |
| `--context` |  | Only jobs with this context. |
| `--limit` |  | At most this many (the server caps it at 100). |
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules jobs status`

One job's state, timing and result.

| Argument | Description |
|---|---|
| `JOB_ID` | The job's ID. |

| Option | Environment variable | Description |
|---|---|---|
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules rules export`

Export the rules, vars and schedule in the state database (state.path) as rules.yml YAML.

Comments are not kept; the revision imported from a file keeps that file's text. Exits 1
when the database holds no rules, 2 when its schema is newer than this version knows.

| Argument | Description |
|---|---|
| `OUTPUT` | Write the YAML here (default: print it). |

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules rules import`

Replace every rule, ref, var and schedule entry in the state database with a rules.yml.

One new revision, which keeps the file's text; the running server picks it up on its next
job, and the scheduler on its next tick. A file without `schedule:` leaves no schedule.
A file that fails validation (as `qbt-rules validate` checks it) changes nothing and exits
2, as does a database with a newer schema than this version knows.

| Argument | Description |
|---|---|
| `SOURCE` | The rules.yml to import. |

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules rules list`

List the rules in the order they run, with their $refs resolved.

From the state database (state.path); before the first start has imported rules.yml, from
rules.yml.

| Option | Environment variable | Description |
|---|---|---|
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules serve`

Run the server until SIGTERM: the HTTP API and dashboard, the worker and the scheduler.

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules stats`

The server's job counts, average run time, queue and worker.

| Option | Environment variable | Description |
|---|---|---|
| `--json` |  | Print JSON instead of a table, for scripts. |
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules validate`

Check the settings and the rules without running anything. Exits 1 on any error.

Without FILE, the rules checked are the state database's (state.path), those the server
runs; before the first start has imported rules.yml, rules.file.

Each problem is printed as `FILE:LINE:COLUMN: SEVERITY: MESSAGE (PATH)`. The checks are
the dashboard's rules editor's: YAML syntax, structure, `$ref` resolution, then operators,
actions and their parameters. Warnings alone pass.

| Argument | Description |
|---|---|
| `RULES_FILE` | A rules file to check (default: the rules in the state database, or before the first start has imported it, rules.file). |

| Option | Environment variable | Description |
|---|---|---|
| `--config`, `-c` | `QBT_RULES_CONFIG` | Config file (default /etc/qbt-rules/config.yaml; missing is fine). |

### `qbt-rules version`

Print the version.
<!-- generated:end cli -->

Every command takes `--config`/`-c` (or `QBT_RULES_CONFIG`). Every other setting comes from its environment variable or `config.yaml`: there are no per-setting flags. For example, `QBT_RULES_LISTEN_PORT=8080 qbt-rules serve`, or `QBT_RULES_CLIENT_SERVER_URL=http://nas:5000 qbt-rules stats`. See [In-Depth Configuration](In-Depth-Configuration#settings).

### Examples

```sh
# Run the weekly-cleanup rules now
qbt-rules execute --context weekly-cleanup

# One torrent, after it finished downloading, and wait for the result
qbt-rules execute --context download-finished --hash 8c9a6e4f3b2d1a0e9f8c7b6a5d4e3f2a1b0c9d8e --wait

# Preview: log what the rules would do, change nothing
qbt-rules execute --context manual --dry-run --wait

# Submit to another server
QBT_RULES_CLIENT_SERVER_URL=http://remote-server:5000 qbt-rules execute --context import-complete

# Pending jobs only, as JSON for scripting
qbt-rules jobs list --status pending --json

# A job's status, cancel one, server statistics
qbt-rules jobs status <job-id>
qbt-rules jobs cancel <job-id>
qbt-rules stats

# Check the settings and rules before restarting; check a candidate rules file
qbt-rules validate
qbt-rules validate ./rules.new.yml
qbt-rules rules list

# The effective configuration, and where each value came from
qbt-rules config
```

`config` never prints a secret's value: `******** (set)` means you set it (in the file, the variable or its `_FILE`), and `(unset)` means you didn't, even when a default applies (`queue.redis_url = (unset)  (default)` uses `redis://localhost:6379/0`).

`validate` prints each problem as `FILE:LINE:COLUMN: SEVERITY: MESSAGE (PATH)`, the same checks the dashboard's rules editor runs:

```text
Settings: /etc/qbt-rules/config.yaml
/var/lib/qbt-rules/rules.yml:14:15: error: Unknown action type 'explode' (rules[1].actions[0].type)
Rules: /var/lib/qbt-rules/rules.yml: 2 rule(s), 1 error(s), 0 warning(s), 0 note(s)
error: validation failed: 1 error(s)
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success: the command ran, the job was queued (or, with `--wait`, completed), or `validate` found no errors (warnings are fine) |
| 1 | Failure: `validate` found an error; with `--wait`, the job failed, was cancelled or didn't finish within 5 minutes; the server couldn't be reached, refused the API key, or refused the request (`jobs status` or `jobs cancel` of an unknown job, `jobs cancel` of a job that has started); no API key to send; `rules list` with a broken `rules.yml` |
| 2 | Bad usage or configuration: an unknown command or option, an invalid value (such as a `--hash` that isn't 40 hex characters), the 0.10.x flags-only form, or a configuration that can't be loaded (an invalid setting, a removed variable) |

## Migrating from 0.10.x

0.11 is a clean break: the flags-only form (`qbt-rules --context …`) is gone, with no alias. Run the old form and the error names the new command. **Update qBittorrent's "Run external program" line, and any cron job or script that calls `qbt-rules`.**

| 0.10.x | 0.11 |
|---|---|
| `qbt-rules --context torrent-imported --hash %I` (the qBittorrent hook) | `qbt-rules execute --context torrent-imported --hash "%I"` |
| `qbt-rules --context X [--hash H] [--wait] [--dry-run]` | `qbt-rules execute --context X [--hash H] [--wait] [--dry-run]` |
| `qbt-rules --serve`, `qbt-rules serve` | `qbt-rules serve` |
| `qbt-rules --list-jobs [--status-filter S] [--limit N]` | `qbt-rules jobs list [--status S] [--limit N]` (and `--context C`) |
| `qbt-rules --job-status ID` | `qbt-rules jobs status ID` |
| `qbt-rules --cancel-job ID` | `qbt-rules jobs cancel ID` |
| `qbt-rules --stats` | `qbt-rules stats` |
| `--output json` | `--json` |
| `qbt-rules --validate` | `qbt-rules validate [RULES_FILE]` |
| `qbt-rules --list-rules` | `qbt-rules rules list` |
| `qbt-rules --version` | `qbt-rules version` |
| (none) | `qbt-rules config` |
| `--server-host`, `--server-port` | `QBT_RULES_LISTEN_HOST`, `QBT_RULES_LISTEN_PORT` |
| `--server-api-key`, `--client-api-key` | `QBT_RULES_SERVER_API_KEY_FILE`, `QBT_RULES_CLIENT_API_KEY_FILE` (or without `_FILE`) |
| `--client-server-url` | `QBT_RULES_CLIENT_SERVER_URL` |
| `--queue-backend`, `--queue-sqlite-path`, `--queue-redis-url` | `QBT_RULES_QUEUE_BACKEND`, `QBT_RULES_QUEUE_SQLITE_PATH`, `QBT_RULES_QUEUE_REDIS_URL` |
| `--log-level`, `--trace` | `QBT_RULES_LOGGING_LEVEL`, `QBT_RULES_LOGGING_TRACE_MODE=true`, on the **server**: the rules run in its worker, so a client's logging never showed them |
| `--server-workers` | removed: the server is one process |

Other changes: the client sends the API key in the `X-API-Key` header (it was `?key=`); `jobs status`, `jobs cancel`, `jobs list` and `stats` exit 1 when the server refuses the request (they exited 0); an invalid `--hash` exits 2 (it was 1); `validate` treats an unset `qbittorrent.password` as a warning (qBittorrent can let a host in without logging in), and a missing `rules.yml` as a warning; `validate` and `config` exit 2 on a configuration that can't be loaded.
