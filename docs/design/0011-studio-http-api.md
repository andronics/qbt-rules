# 0011: The HTTP routes of the Studio

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: design records the implementation of 0008-0010 needs)

## Context

Records 0008-0010 add editing, settings, backup, stats and sign-in. Each new route is a public interface, so
the list is fixed here before code. Today: `GET /api/rules`, `/api/rules/catalog`, `/api/rules/history`,
`POST /api/rules/validate`, `PUT /api/rules/source`, `GET /api/config/source`, the jobs and stats routes.
Roles are those of record 0010; `V`iewer, `O`perator, `E`ditor, `A`dmin.

## Decision

All under `/api`, JSON, errors `{error, message}`, relative-URL clients, a session needs `X-CSRF-Token` on
writes. Every write is audited. Rule and ref writes take `If-Match: "<revision>"` (412 with the current
revision on a mismatch), validate before commit (422 with the validator's issues), create one revision.

| Route | Role | Purpose |
|---|---|---|
| `GET /api/rules`, `/api/rules/{id}`, `/api/refs`, `/api/refs/{kind}/{name}` | V | The ruleset as JSON with `revision`; resolved and raw forms |
| `POST /api/rules`, `PUT/DELETE /api/rules/{id}`, same for refs | E | Create, replace, delete |
| `POST /api/rules/reorder` | E | `{order: [ids]}` in one transaction |
| `POST /api/refs/{kind}/{name}/rename` | E | Rewrites every `$ref`; returns the changed rules |
| `POST /api/refactor/extract`, `/inline` | E | Extract a block into a ref, or inline one; each with a `dry_run` preview |
| `GET /api/analysis/refs` | V | Where used, unused, inline copies, repeated blocks, order check |
| `POST /api/rules/validate` | V | Text, as today; plus `{rules, refs}` model form |
| `GET /api/rules/revisions`, `/{rev}`; `POST /api/rules/revisions/{rev}/restore` | V; E | History, diff, restore |
| `GET /api/rules/export`, `POST /api/rules/import` | V; E | YAML text out; YAML in (a revision); `PUT /api/rules/source` kept as replace-all, deprecated |
| `GET /api/stats/daily?from=&to=&by=`, `GET /api/contexts` | V | The rollup; contexts with source (rule, schedule) |
| `GET /api/settings`, `PUT /api/settings/{key}`, `DELETE /api/settings/{key}` | A | Each setting: key, type, default, value, source, locked, restart, description, check; reset by delete; secrets show set or not set only |
| `POST /api/backup`, `POST /api/backup/restore?preview=1` | A | Download an archive; restore with preview, then confirm |
| `GET /api/audit` | A | Paged audit log |
| `GET /api/me` | any | `{sub, name, role, csrf}` for the shell |
| `GET /login/oidc`, `GET /auth/callback`, `POST /logout` | none | Record 0010 (not in the OpenAPI schema) |

**Routing:** a rule id is a slug (verify the validator's id rule in the PR); fixed-path routes (`export`,
`import`, `revisions`, `reorder`, `catalog`, `history`, `validate`, `source`) are registered before `{id}`
routes, with a test that no fixed path is captured. A ref name follows the same rule.

`/api/jobs`, `/api/stats` accept a session (V; cancel O). `/metrics` stays key only. `/api/execute` is O.

## Alternatives considered

- **One generic `PATCH /api/ruleset`:** fewer routes, but extract, rename and reorder need distinct
  validation and previews. Lost.
- **GraphQL:** a new stack for one client. Lost.

## Consequences

A larger documented API, all through `docs/openapi.json` (regenerate) and HTTP-API-Reference; the old
editor's routes keep working until it is retired. Each implementing PR may refine a body shape and amends
this record's change log. Wiki: HTTP-API-Reference, Security, Dashboard.

## Open questions

- Pagination defaults for audit and revisions: recommend limit 50, max 200, as jobs.
- Is `PUT /api/rules/source` removed at 0.13? Recommend deprecate at the release that ships it, remove a
  minor later.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-24 | Approved by the user. |
| 2026-12-24 | Phase 6 read routes built. `GET /api/contexts` gives `source` as a list (`rule`, `schedule`, or both). `GET /api/stats/daily` takes `from`, `to`, `by` (day, context, rule) and `context`. Rules and refs return `{revision, rules/rule/refs/ref}` with `raw`, `resolved` and `resolve_error`. `/api/jobs` and `/api/stats` accept a session. No role checks yet: `require_role` replaces `KeyOrSession` on the studio router when roles exist. |
| 2026-12-24 | Settled by the user: pagination limit 50, max 200. `PUT /api/rules/source` is **removed** (not deprecated); the old editor moves to the import route first, in the same change. `rules import` of a file without a `schedule` key leaves the schedule alone; only an explicit empty one clears it. |
| 2026-12-24 | Roles applied (the OIDC and roles phase): `require_role` on every route that exists, as the table says; `POST /api/rules/validate` is V; `GET /api/config/source` (the redacted config view) is A; `PUT /api/rules/source` is E; cancel and execute are O and accept a session with `X-CSRF-Token`. `GET /api/me` also gives `via` (`oidc`, `key` or `api-key`), and `csrf` is null for the API key. `GET /api/audit` is `{total, limit, offset, entries}`, each entry `{id, created_at, actor, action, target, detail}` (the `audit_log` row), limit 50, max 200. |
| 2026-12-24 | Backup routes built (the backup routes PR), bodies refined, no decision changed: `POST /api/backup` answers the archive as a download (`application/gzip`, attachment), made in a scratch directory, not `backup.path`, audited `backup.download`. `POST /api/backup/restore` takes the archive as the raw body (up to `backup.max_upload_mb`); `?preview=1` answers `{sha256, scope, archive, current, diff, warnings}` and changes nothing; the confirming call sends the same archive with `?confirm=<sha256>` (428 without it, 412 for another archive) and answers `{restored, scope, sha256, revision, pre_restore, tables}`; `?scope=rules|all` (default rules); a refused archive is 422. |
| 2026-12-24 | Restore confirm refined (the restore scope follow-up), no decision changed: the server remembers each preview by sha256 and scope; a confirm in a scope not previewed is `409` with `previewed_scope` (a list); a restore uses its preview up, so a repeated confirm is `412`. |
| 2026-12-24 | Settings routes built (phase 4), shapes refined: `GET /api/settings` is `{settings: [...]}`, each `{key, type, secret, default, value, set, source, locked, locked_by, storable, restart, description, check}`, `source` one of `_FILE`, `env`, `stored`, `file`, `default`; a secret's `value` and `default` are null. `PUT /api/settings/{key}` takes `{value}`; `PUT` and `DELETE` answer `{setting, applied}` (`now` or `restart`). `GET` also gives `warnings` (stored rows not used). 404 unknown key; 409 a `PUT` of a setting a variable sets (named) or of one never storable (a `DELETE` under a variable is allowed, to remove a stale row); 422 a failed check. A save applies only its own key; a scope `all` restore applies the restored live settings. The schedule is not listed (its own routes). |
