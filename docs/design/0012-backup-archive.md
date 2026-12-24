# 0012: The backup archive and its commands

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: design records the implementation of 0008-0010 needs)

## Context

Record 0009 approved backup and restore; the file format, CLI and settings are public interfaces users will
store and script, so they are fixed here. The state database holds rules, refs, revisions, settings, audit
and the rollup. The queue and every secret are outside it.

## Decision

1. **Archive:** a `.tar.gz` named `qbt-rules-backup-<UTC yyyymmddThhmmssZ>.tar.gz` with `manifest.json`
   (`format: 1`, `app_version`, `schema_version`, `created`, `contents`: counts of rules, refs, revisions,
   settings, audit rows, a `sha256` of the database file) and `state.db` (an SQLite online-backup copy, taken
   in one read transaction, never a raw file copy). Nothing else; no secrets, no queue.
2. **CLI:** `qbt-rules backup create [FILE]` (default the backup directory), `backup list`,
   `backup verify FILE`, `backup restore FILE [--scope rules|all] [--yes]`. Exit 2 and one line on a bad
   archive.
3. **Settings:** `backup.enabled` (bool, false), `backup.path` (dir, `/var/lib/qbt-rules/backups`),
   `backup.keep` (int, 7), `backup.schedule` (cron, `0 3 * * *`), run by the scheduler thread; the newest
   `keep` kept, the rest deleted only inside `backup.path` and only files that match the name pattern.
4. **Restore:** bound first: the upload is capped (64 MB, `backup.max_upload_mb`), each member is read with a
   decompressed-size cap (512 MB), and `state.db` is opened only as a scratch copy where `PRAGMA integrity_check`
   and a schema check run. The `sha256` detects corruption, **not tampering** (it travels in the archive).
   Then verify format, `schema_version` (newer than ours refused; older migrated), checksum; run
   `check_rules_structure` over the restored ruleset; show a preview (counts, diff vs current); write an
   automatic `qbt-rules-pre-restore-<time>.tar.gz`, which pruning never deletes; apply by `ATTACH`-ing the migrated scratch copy and copying rows inside one transaction on the live
   database (the file is never swapped); `--scope rules` replaces rules, refs, vars,
   schedule and adds a revision, `all` also settings, audit and rollup; audit the action. Never on start.
   A restore keeps the server's own `auth.session_secret` and the current user's session.
5. **Handling:** archives hold rule contents and audit data: created mode 0600, documented as sensitive.
   Extraction reads only the two known members (no path from the archive is used) so a hostile archive
   cannot write elsewhere.

## Alternatives considered

- **Copy the SQLite file:** can be inconsistent under writes. Lost.
- **Export as YAML as the backup:** loses revisions, settings and audit. Kept as a separate export.
- **Encrypted archives:** deferred (record 0009's open question).

## Consequences

One file restores a whole instance. A restore is the only way to roll back past the revision history.
Wiki: Deployment (backup directory and volume), CLI-Reference (regenerate), In-Depth-Configuration
(regenerate), Security (archives are sensitive), Troubleshooting.

## Open questions

- Retention by age as well as count: recommend count only for now.
- Upload size limit for restore in the UI: recommend 64 MB, a setting if needed.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-24 | Approved by the user. |
| 2026-12-24 | Implemented details, no decision changed (the backup phase PR): `backup.path` defaults to `backups` in `state_dir`, which is `/var/lib/qbt-rules/backups` in the image, like every other path setting; a pre-restore archive made in the same second as another gets `-2`, `-3`; `--scope all` keeps the revision history and adds a revision, as `rules` does, so the revision number (the ETag) only grows; `all` copies the daily rollup tables, and the settings table once it exists; `backup create` into `backup.path` prunes as the scheduled run does; the audit log is the `audit_log` table (schema version 3, after the daily rollup's 2: time, actor, action, target, detail JSON). The two HTTP routes of record 0011 are admin-only and wait for the roles of record 0010. |
| 2026-12-24 | Settled by the user: retention by count only; the 64 MB upload cap stays. |
