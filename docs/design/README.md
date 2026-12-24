# Design records

Why the code is the way it is. Copy [0000-template.md](0000-template.md) to `NNNN-short-title.md` before a
new feature, a new dependency, or a public-interface change, and add a line below. Status moves Proposed →
Approved (by a human) → Implemented; supersede an implemented record with a new one, never rewrite it.

**Index:** read this first, then open only the records relevant to your task. CI checks that every record is listed.

| # | Title | Status | Decision in one line |
|---|---|---|---|
| [0001](0001-config-on-interpose.md) | Configuration on interpose, config in /etc/qbt-rules, state in /var/lib/qbt-rules | Approved | interpose settings keeping every variable name; new paths only; starts with no configuration |
| [0002](0002-fastapi.md) | The JSON API on FastAPI and uvicorn | Proposed | Byte-compatible JSON, ISO timestamps, `{error, message}` errors, Starlette sessions, one uvicorn process; the dashboard on FastAPI with relative URLs (4d) |
| [0003](0003-typer-cli.md) | The Typer CLI | Proposed | Commands first (`serve`, `execute`, `jobs`, `stats`, `validate`, `rules list`, `config`); no flags-only form, no alias, a hint naming the new command; exit codes 0/1/2 |
| [0004](0004-metrics-on-interpose.md) | Metrics on interpose's Registry | Proposed | The template's registry and build info; 0.10.x names and labels kept; one lock for the threads; the API key kept on `/metrics`; the multiprocess settings refused |
| [0005](0005-schedule-on-interpose.md) | The schedule on interpose 0.4.1 (amends 0001) | Approved | `schedule` an interpose list section (indexed variables from 0, replacing the file's list; new `QBT_RULES_SCHEDULE_FILE`); a lone `_N_CONTEXT` an error; interpose's unknown-key warnings logged; `${VAR}` expansion stays qbt-rules' own until the next major |
| [0006](0006-ref-sibling-keys.md) | A `$ref` with keys beside it is refused | Approved | A condition or action `$ref` stands alone: keys beside it (dropped silently today) an error in the validator and a load warning in 0.11.x, a load error at 0.12; production files checked first; no implicit merge |
| [0007](0007-web-start-job.md) | Start a job from the dashboard | Proposed | A form on the Jobs page: a dropdown of the contexts in rules and schedule, `POST /jobs` with the CSRF token, validated server-side, through `queue.enqueue` like the API and scheduler |
| [0008](0008-web-ui-studio.md) | The web UI rewrite (the Studio), from proposal 0009 | Approved | Jinja shell plus vanilla ES modules, no build step or library; Rules and Refs scopes, structured edits as transactional API calls with `If-Match`, server-side ref analysis, Settings and Backup screens, role-aware controls |
| [0009](0009-state-in-database.md) | Rules, settings and history in a database; backup and restore | Approved | SQLite state database replaces `rules.yml` (import/export only, one-time import); revisions, audit, daily rollup; settings layer under env and over `config.yaml`; secrets never stored; consistent backup archive with safe restore |
| [0010](0010-oidc-and-roles.md) | Sign-in with OIDC (authentik) and roles | Approved | Code flow with PKCE; groups claim to viewer/operator/editor/admin; API key stays as a service identity; `require_role` on the server; own session secret, security headers, audit |
| [0011](0011-studio-http-api.md) | The HTTP routes of the Studio | Approved | Rules and refs CRUD, reorder, rename, extract/inline with preview, analysis, revisions, import/export, daily stats, settings, backup, audit and `/api/me`, each with a minimum role and `If-Match` on writes |
| [0012](0012-backup-archive.md) | The backup archive and its commands | Approved | `.tar.gz` of `manifest.json` and an online-backup `state.db`; `backup create/list/verify/restore`; scheduled backups with `backup.*` settings; restore verifies, previews, takes a pre-restore archive, one transaction |
| [0013](0013-oidc-dependency.md) | Dependencies for OIDC: PyJWT and cryptography | Approved | `PyJWT[crypto]` with the existing `requests`; own PKCE flow; algorithm allow-list; no Authlib |
| [0014](0014-browser-tests.md) | A browser test suite for the Studio | Approved | Playwright (Python) and `pytest-playwright` as dev dependencies, opt-in `browser` marker, Chromium only; CI job requested from the template |
| [0015](0015-settings-and-secret-libraries.md) | Replace interpose with the settings and secret libraries | Proposed | `settings` and `secret` pinned by git tag replace interpose; the database layer is a `settings.Layer`; metrics become an in-repo Prometheus text implementation; the schedule moves to the database |
