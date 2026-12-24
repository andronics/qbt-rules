# 0009: Rules, settings and history in a database; backup and restore

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: move away from YAML, fully to a database; add backup/restore)

## Context

`rules.yml` is the source of truth: re-read on mtime change (`config_loader.Config`), written by
`config_store.EditableFile` (ETag, atomic write, 20 backups, fcntl lock). Structured UI edits (record 0008)
and per-user audit need transactions, revisions and queries, which a file gives poorly (comments are lost by
any parser round trip). The queue already uses SQLite. Settings come from interpose (records 0001, 0005):
`QBT_RULES_<KEY>_FILE` > `QBT_RULES_<KEY>` > file > default.

## Decision

1. **Store:** SQLite, a state database (`/var/lib/qbt-rules/state.db`, setting `state.path`), separate from
   the queue file; independent of the queue backend (Redis stays valid). Versioned migrations at start.
2. **Tables:** `rules` (id, position, enabled, body JSON, notes), `refs` (kind, name, body JSON, meta),
   `vars`, `schedule`, `ruleset_revisions` (full snapshot, actor, time: the history, replacing `.history/`),
   `settings` (key, value), `audit_log`, `daily_rollup` (jobs, failures, run seconds, actions by context;
   matches by rule and context; kept past `cleanup_after`).
3. **Load path:** rows assemble into the same dict `rules.yml` gives, then `check_rules_structure` and
   `RuleResolver` as now; engine, worker and scheduler are unchanged. Hot reload is a revision-number check
   per job. The ETag is the revision.
4. **YAML is import/export only:** `qbt-rules rules export|import`, UI download and paste-import,
   `POST /api/rules/validate` keeps text. **On the first start with an empty database and a rules.yml present,
   it is imported once**, logged, the file untouched and never read again. `PUT /api/rules/source` becomes
   replace-all from text (kept, one revision), deprecated in the wiki.
5. **Settings layer:** `_FILE` > env > **database** > `config.yaml` > default. Settings needed before the
   database opens (`state.path`, server bind, anything for login) stay env/file only and show read-only in the
   UI; so do `oidc.*`, `auth.*` and `auth.session_secret` (record 0010). Secrets (`secret=True`) are never stored: env or `_FILE` only; the UI shows set/not set. Changes are
   admin-only and audited (key, old, new, actor; never a secret). A setting read once at start is marked
   "restart required"; the UI never restarts the server.
6. **Backup:** `qbt-rules backup create <file>` / `backup restore <file>`, and admin UI actions. An archive
   holds a consistent snapshot (SQLite online backup API, not a file copy) and a manifest (version, schema
   version, created). The queue and secrets are excluded. Optional scheduled backups: `backup.enabled`,
   `backup.path`, `backup.keep`, `backup.schedule` (cron, as the scheduler's).
7. **Restore safety:** refuse a newer schema or a corrupt archive; validate the restored ruleset and show a
   preview (counts, diff); take an automatic pre-restore backup; one transaction; audit entry; scope choice
   (rules and refs only, or everything); never automatic. Per-ruleset revision restore (editor) is separate.

8. **Import and start failures:** an import that fails validation, or a state database with a newer schema than
   the image, stops the start with one line and exit 2, changing nothing. A start with an empty database and a
   present `rules.yml` (a container recreated without the state volume) imports again but logs a warning, since
   Studio edits are not in the file; databases are never merged.

## Alternatives considered

- **YAML stays truth plus a side database** (the earlier plan): needs ruamel.yaml for structured edits and
  keeps two sources. Lost to the user's decision to leave YAML.
- **Postgres:** a service to run for a single-node tool. Deferred.
- **Relational rule tables:** conditions nest to any depth; JSON bodies keep the validator and resolver as is.
- **Secrets in the database:** needs an encryption key held outside it. Deferred.

## Consequences

Easier: transactional reorder, rename and refactor; revisions; audit; backup of everything in one file.
Harder: no hand-editing or git of `rules.yml`, no comments (a `notes` field replaces them; the first revision
keeps the original text); a file bind mount no longer carries the rules. Migration is automatic and
one-way per install, rollback by export before upgrading and the previous image. The settings precedence
change touches interpose usage (records 0001, 0005). Wiki: In-Depth-Configuration, Deployment, Upgrading,
Security, Architecture-Internals, CLI-Reference, HTTP-API-Reference, Troubleshooting.

## Open questions

- Add the database layer inside interpose, or as a wrapper after it? Recommend a wrapper in `config.py`
  with the same precedence tests; check interpose's extension points first.
- Do `vars` and `schedule` move with the rules? Recommend yes: all of what `rules.yml` holds.
- Optional export-on-save mirror file for git users? Recommend later, not now.
- Encrypt backup archives? Recommend a passphrase option later; document that archives hold rule contents.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-23 | Approved by the user. The backup archive format and commands are detailed in record 0012. The HTTP routes are specified in record 0011. |
| 2026-12-24 | Open question settled by the user: the database settings layer is a wrapper in `config.py` after interpose, with the same precedence tests. |
| 2026-12-24 | Phase 6 builds `daily_rollup` as two tables: `daily_rollup` (day, context: jobs, failures, run seconds, torrents, actions) and `daily_rule_rollup` (day, rule, context: matches, actions, errors); schema version 2. Written by the worker when a job completes or fails. |
| 2026-12-24 | Open question settled by the user: `vars` and `schedule` move into the database with the rules. Built as schema version 4: `vars` (name, body JSON; moved out of `refs`, where kind `vars` held them) and `schedule` (position, cron, context), assembled back as `refs.vars` and a top-level `schedule:` list in the ruleset, so export and import carry them. config.yaml's `schedule:` is imported once per database on the start path of point 4 (into the existing ruleset on an upgrade), marked by an `import.schedule` audit entry, the file untouched; the scheduler reads the schedule again each tick (the revision check), so an edit needs no restart. The `QBT_RULES_SCHEDULE_*` variables still replace the schedule for the run and are never imported. A `--scope rules` restore of an archive from before schema 4 keeps the current schedule. |
| 2026-12-24 | Settled by the user: `vars` and `schedule` move into the database with the rules; the database settings layer is a `settings.Layer` (record 0015, which replaces the wrapper wording). No release until the approved records are implemented. |
| 2026-12-24 | Phase 4 builds point 5, no decision changed: the `settings` table (key, JSON value) is schema version 5; storable keys are an allow-list (`config.STORABLE`), split into live (applied on save: rules-related, the scheduled backup, the log level) and restart-required; everything else, every secret included, is env/file only. A stored row that fails its check, or names a key that may not be stored, is ignored at start with a warning, so a bad row never stops the server. Audit actions `settings.set` and `settings.reset`. |
