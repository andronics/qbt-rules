# Web UI rewrite proposals

Explorations for a full rewrite of the web UI. **Nothing here is approved.** A proposal is a visual and
structural pitch (an HTML mockup plus a short write-up) used to choose a direction. It is not a decision.

## Proposals and design records

| | Proposals (`docs/proposals/`) | Design records (`docs/design/`) |
|---|---|---|
| Purpose | Compare directions before choosing one | Record one decision and why |
| Form | HTML mockup + `.md`, may be several rival ones | [0000-template.md](../design/0000-template.md): Context, Decision, Alternatives, Consequences, Open questions |
| Status | None; not indexed by CI | Proposed, Approved, Implemented (see [index](../design/README.md)) |
| Authority | Binds nothing | Approved by a human before code (AGENTS.md rule 2) |

Flow: pick a proposal (or a blend), then write a design record from the template (a new dependency, build
step or public interface needs one), get it approved, then implement. Mockups use sample data only.

## Index

| # | Title | Approach | Files |
|---|---|---|---|
| 0001 | Command Deck | Dark, dense, neon dashboard with an icon rail | [md](0001-command-deck.md), [html](0001-command-deck.html) |
| 0002 | Editorial Atlas | Light, airy editorial bento layout with a command palette | [md](0002-editorial-atlas.md), [html](0002-editorial-atlas.html) |
| 0003 | Flow Canvas | Visual-first: node graph, Sankey and Gantt views on aurora glass | [md](0003-flow-canvas.md), [html](0003-flow-canvas.html) |
| 0004 | Deck, single surface | Round 2 of 0001: dark stats-first SPA, scope bar, one rule in a dock as editable tags | [md](0004-deck-single-surface.md), [html](0004-deck-single-surface.html) |
| 0005 | Atlas, year view | Round 2 of 0002: light, year heatmap as navigation, sheets, palette first | [md](0005-atlas-year-view.md), [html](0005-atlas-year-view.html) |
| 0006 | Rule Flow Studio | Round 2 of 0003: one rule at a time as sentence, diagram or YAML, dry-run overlay, graphite and ink palette | [md](0006-rule-flow-studio.md), [html](0006-rule-flow-studio.html) |
| 0007 | Atlas Studio | Round 3 synthesis: year heatmap hero, 0005 sentence builder, read-only flow, ordered rule rail with live move impact | [md](0007-atlas-studio.md), [html](0007-atlas-studio.html) |
| 0008 | Sequence Lanes | Round 3: one lane per context in engine order, shadowing, dry-run scrubber | [md](0008-sequence-lanes.md), [html](0008-sequence-lanes.html) |
| 0009 | Refs Library | Round 3: `$ref` blocks as first-class parts: where used, extract, inline, rename | [md](0009-refs-library.md), [html](0009-refs-library.html) |

## Inventory of the current UI (what a redesign must cover)

Source: `src/qbt_rules/web.py`, `templates/*.html`, `static/editor.js`, wiki
[Dashboard](../wiki/Dashboard.md) and [HTTP API Reference](../wiki/HTTP-API-Reference.md). Today: server-rendered
Jinja2 pages on the API's FastAPI app, one stylesheet inlined in `base.html`, no build step, no
framework; JavaScript only on the rules editor (and a deep-link snippet on Rules).

### Pages and routes (all need login except `/login` and `/static`)

| Route | Shows | Actions |
|---|---|---|
| `GET /` Overview | Job counts by status (pending, processing, completed, failed, cancelled); 5 most recent jobs (short id, status, dry-run badge, context, created as relative time); rules summary (enabled of total; per rule: description or id, enabled, context) | Links to job, Jobs, `/rules#rule-N` |
| `GET /jobs` | Job table (id, status, dry run, context, created); "Showing N of total"; Previous/Next | Filter by status (`?status=`, auto-submits); `?limit=` (default 50) and `?offset=`; start-a-job form |
| `POST /jobs` | Form post, urlencoded: `csrf_token`, `context` | Queues via `queue.enqueue(context=...)`, 303 to the job. 403 on a bad CSRF token, 400 on a context not configured now; both re-render Jobs with an error and queue nothing |
| `GET /jobs/{id}` | Status, context, dry run, hash (or "all torrents"), created/started/completed, result key/values, error (one-line summary; full text in a "Show full traceback" `<details>` if different). Unknown id: 404 page | None (no cancel) |
| `GET /rules` | Read-only rules in execution order: index, description/id, enabled, context (or "any"), `stop_on_match`; conditions as an `all`/`any`/`none` tree with leaf field/operator/value (a top-level list is an implicit ALL); numbered actions with type and params; per-rule resolved YAML; `#rule-N` deep links open the rule | "Edit rules.yml" (hidden when no config), "Edit this rule" (`/rules/edit#rule=<id>`) |
| `GET /rules/edit` | The editor, below. Without a rules config the page says so | See below |
| `GET/POST /login` | API-key form; errors "Invalid API key.", "The sign-in form expired. Try again."; a notice when the server has no API key set | Post key + `csrf_token` + `next` |
| `GET /static/...` | Editor script and vendored Ace; no login | `?v=<version>` cache-bust, `Cache-Control: no-cache` |
| `GET /metrics` | Prometheus text; API key only (no session); 404 when metrics are off | Not a UI page |

Nav: Overview, Jobs, Rules (the editor counts as Rules). Header shows the brand and `version`. No logout
control, no worker or queue-health display, no auto-refresh, no charts, no job cancel, no config page
outside the editor's tab (per Dashboard wiki "What It Doesn't Do").

### Rules editor (`/rules/edit`, `static/editor.js`, 1064 lines)

- Ace 1.45.0 (vendored, `static/vendor/ace/`: core, yaml mode, language_tools, searchbox, two themes),
  YAML mode, live autocomplete from `GET /api/rules/catalog` (fields, operators, actions, schedule contexts).
- Tabs: `rules.yml` (editable) and `config.yaml` (read-only, credentials masked, `GET /api/config/source`).
- Validate while typing: debounced 450 ms `POST /api/rules/validate` (`{content}` -> `{valid, issues,
  counts, summary}`); issues drawn as gutter marks, squiggles, a Problems panel (error/warning/info counts,
  click to jump) and per-rule counts in the outline. Server is the source of truth.
- Outline sidebar of rules and refs with a filter box; follows the cursor; `#rule=<id>` deep link;
  rule hit counts from the last dry run.
- Save: `PUT /api/rules/source` with `If-Match: "<etag>"`; Ctrl/Cmd+S; refused with 422 when errors exist;
  optional "Always review changes before saving" diff modal (preference in localStorage).
  412 opens a conflict dialog: Cancel, Load their version, Overwrite with mine. Also re-checks the ETag
  when the tab becomes visible.
- Changes (diff against saved), History (`/api/rules/history`, last 20 versions, compare, load into editor,
  save to restore), unsaved-changes `beforeunload` guard, local draft in localStorage
  (`qbt-rules:editor-draft`) offered for restore.
- Dry run: modal with a context select (or custom), `POST /api/execute?dry_run=true[&context=]`, polls the
  job (700 ms for 10 tries, then 2 s, up to 300), shows the result and error; runs the saved file only.
- Read-only mode with a banner (reasons in the wiki's "Saving rules.yml"); still validates.
- Light/dark: Ace theme follows `prefers-color-scheme`; toast, dialogs (`<dialog>`), status bar.

### Auth, sessions, CSRF

- One key (`server.api_key`). Without a session a page redirects to `/login?next=<app path + query, key= removed>`.
  `next` is reduced to a same-origin path (`sanitize_next`). `?key=` on a page logs in then redirects without it;
  `X-API-Key` logs in and serves the page. Login posts the key in the body (never a URL) with the CSRF token,
  and starts a fresh session.
- Cookie `qbt_rules_session` (Starlette, signed with a secret derived from the API key, 31 days, SameSite=lax);
  changing the key logs everyone out. The JSON API accepts the same session; writes (POST/PUT/DELETE) need an
  `X-CSRF-Token` header (page forms use a hidden `csrf_token`). Templates get `csrf_token()`.
- Unconfirmed: a Content-Security-Policy or other security headers (none found in `src/`); the pages use
  inline `<style>`/`<script>`, so a strict CSP would need nonces or files.

### Data the UI can reach

- Server-rendered today: queue stats (counts by status), `list_jobs`/`count_jobs`, `get_job`, rules list,
  configured contexts (rules and schedule, read per request, hot-reloaded).
- Job fields: `job_id`, `status`, `context`, `dry_run`, `hash`, `created_at`, `started_at`, `completed_at`,
  `result`, `error`. Result: `total_torrents`, `torrents_processed`, `rules_matched`, `actions_executed`,
  `actions_skipped`, `errors`, `dry_run`, `by_rule{id: matched, actions_executed, actions_skipped, errors}`
  (absent on jobs from before 0.7; disabled rules absent). Timestamps are ISO 8601 with offset.
- JSON API a page can call with its session (`X-CSRF-Token` on writes): `POST /api/execute` (`context`,
  `hash`, `dry_run`), `GET /api/jobs/{id}`, the rules endpoints above. Key-only today (a browser session gets
  401, so a live page cannot poll them without a change to the auth dependency, a public-interface decision):
  `GET /api/jobs` (`status`, `context`, `limit` max 100, `offset`; `{total, limit, offset, jobs}`),
  `DELETE /api/jobs/{id}` (pending only), `GET /api/stats` (totals, average execution time, queue depth,
  worker status). No auth: `GET /api/health`, `/api/version`. The dashboard has no list of qBittorrent
  torrents; none of the API reads them (a torrent view would be a new API).
- No time series is stored: a trend, Sankey or Gantt needs per-job timing and `by_rule` from `list_jobs`,
  or a new endpoint (a design record).

### Constraints

- Relative URLs only (`relative_url`, `href()`, `static_href()`): every link, form action, redirect and
  script/fetch URL is `./` or `../` relative to the current page, so the app works under a proxy sub-path
  (open `/qbt/` with the trailing slash). Mockups must not use absolute paths; fetch URLs come from
  server-rendered values (as `window.QBT_EDITOR.urls`).
- No telemetry, no import-time network calls (`.agents/stack.md`); so no CDN fonts, scripts or analytics.
  Assets are vendored and served from `/static` (Ace is the precedent).
- Light and dark: today `prefers-color-scheme` only, via CSS variables (no toggle); the editor follows it.
- Untrusted text (rules, errors, config) is rendered with `textContent`, never `innerHTML`.
- Package data: templates and static ship in the wheel/image; check `pyproject.toml`/`Dockerfile` for new paths
  (unconfirmed).
- Tests: `tests/unit/test_web.py` covers the pages; each behaviour change needs a failing-first test, 80% coverage floor.

## Cross-cutting decisions for the rewrite (all open)

1. Build step or none. Today none, and the wiki states it. A bundler adds Node to CI, Docker and
   `scripts/checks.sh` (template-owned); a committed build output needs a generated-path rule.
2. Dependencies: a framework or chart library is a dependency needing justification and a record; hand-rolled
   SVG and vanilla JS need none. Vendored files need a license and version note (Ace has a VERSION file).
3. Charts: library versus hand-rolled SVG; Sankey/Gantt/graph views (0003) lean hardest on this.
4. Rendering model: keep server-rendered pages plus small scripts, or an SPA over the JSON API (needs
   session and CSRF handling on every call, and sub-path-safe routing: no History API paths that break under a prefix).
5. Live data: today none (reload only). Polling or SSE is a new behaviour and a public interface.
6. Accessibility: keyboard use, focus order, contrast in both themes, `prefers-reduced-motion` (neon, glass
   and aurora effects), non-colour status cues, `<dialog>` and ARIA kept from the editor, a palette (0002)
   needing a combobox pattern.
7. Sub-path and offline: relative URLs and vendored assets as above; the palette or canvas must not use
   absolute routes.
8. Scope: keep the editor and Ace, or replace the editor; add cancel, logout, health and stats panels, a
   theme toggle (all absent today).
9. Tracking: choosing a direction is a decision, so write `docs/design/0008-*.md` from the template (status
   Proposed, stop for approval), index it in `docs/design/README.md`, then land the rewrite in reviewable
   steps with wiki updates (Dashboard, Architecture-Internals, Testing-Guide per the docs map). A new public
   route or API field gets its own entry in HTTP-API-Reference (regenerate).
