# 0004 Single Surface Deck

Mockup: [0004-deck-single-surface.html](0004-deck-single-surface.html) (self-contained, no network, fake data; `#/?range=7d&rule=<id>&tab=f&day=2026-03-12&job=<id>` deep-links any state; dark first, light follows the system or the palette).

## Concept

One page, no pages. A dark, dense, calm stats surface (year heatmap, KPI strip, bars, rule impact, duration, cadence) plus a docked panel that holds exactly one rule at a time. The scope (range, context, day, rule) is the navigation: every panel re-draws for it, and it lives in the URL hash. Ctrl-K runs everything else.

## What changed from 0001 and why

- No overview / jobs / rules pages and no icon rail (critique: "same page structure, reconsider from scratch"). The rail is gone; scope chips and the palette replace it.
- No job table anywhere (critique: "stats, not jobs"). A job is reached only by clicking a dot (duration chart) or the red part of a bar, or by the palette (id prefix, "latest failed job"), and opens a small non-modal inspector.
- Rules stay as tag sentences (liked) and become editable in place: click a tag to edit, `+` to add, Delete to remove, then Save. YAML is a tab (power view) and "Open rules.yml" opens the whole file.
- Buttons: neutral surface, hairline border, no gradient or glow; the accent colour is only for selection and focus (critique: 0001's button colours). Start job is "Run job..." in the same style.
- From 0002: the year heatmap (Jobs / Failures, click a day to scope) and the Ctrl-K palette. Not from 0003: no aurora or glass; only its one-rule diagram idea (Flow tab), never all rules.

## IA and screens

- Header: range (24h 7d 30d 1y), context, scope chips, Run job, Jump. Canvas: KPI strip, year heatmap, jobs per bucket, rules (also the rule index, in execution order), duration, cadence.
- Dock (right, 440px; bottom sheet at 390px): the selected rule, tabs Sentence, Flow, YAML. Selecting a rule scopes the canvas to it, so you edit a rule while seeing what it did.
- Decided: a docked panel over a context-first layout, because editing and its effect should be visible together. Closing the dock clears the rule scope.

## Interactions

- Palette (Ctrl/Cmd-K or `/`): rules, run and dry run per configured context, range, context, a date (2026-03-12), a job id, new rule, theme. "Run job..." opens it in run mode.
- Heatmap and charts: hover or arrow keys give a readout line (works on touch and keyboard, no floating tooltips); Enter drills into a day; F on the bars opens the first failure.
- Esc closes the layers one at a time: popover, palette, inspector, dock. Focus rings, `<dialog>` for palette and source, `prefers-reduced-motion` (no animation used).

## Graphics (hand-built SVG)

KPI sparklines; year heatmap (quartile colour steps, Monday first); stacked bars by outcome; rule bars with sparklines and run/skip/error figures; p50-p95 ribbon with outlier dots (failed marked by shape, not only colour); context-by-hour grid; one-rule flow diagram (edge width follows counts).

## How it is built in the real app

- Jinja shell (base.html, relative URLs, bootstrap JSON with urls, version, CSRF token) plus vanilla ES modules under `static/` (router, data, charts, sentence, palette, inspector, flow). No build step, no framework, no new dependency; Ace stays for the YAML view.
- SPA with hash routing: survives reload and a reverse-proxy sub-path. Server pages are not kept; Login stays a server page. Against: a11y and testing of a client-rendered app are more work than Jinja pages (`tests/unit/test_web.py` covers pages today; this needs browser tests).
- Needs a design record before code (AGENTS.md rule 2): new public interface.

## Not provided by the backend today

1. Auth: a browser session cannot call `GET /api/jobs`, `GET /api/stats` or `DELETE /api/jobs/{id}` (API key only in `api.py`). Any stats, polling or the inspector needs session-readable routes: a public-interface decision.
2. History buckets and the year heatmap: counts per day, status, context and rule. Needs an aggregate endpoint or rollup table; `cleanup_old_jobs` retention must be at least one year, and Redis and SQLite both need it.
3. Per-rule counts over a period: only per-job `by_rule` exists (absent before 0.7, disabled rules absent); needs summing. Assumes `errors` is separate from `actions_executed`, and dry-run actions are excluded from sums (unconfirmed).
4. Duration percentiles, outliers, wait time, cadence: derivable from `created_at`, `started_at`, `completed_at`, `context`, but aggregates do not exist.
5. "Failed" versus "completed with action errors" (heatmap Failures): from `result.errors`; needs the aggregate too.
6. qBittorrent connectivity and worker state (header pill): not shown today. Mock only.
7. Per-condition pass counts: not recorded, so the flow shows rule totals only. "Torrents evaluated" is the sum of `total_torrents` over jobs that ran the rule.
8. Job progress, event feed: dropped from 0001 (no backend).
9. Editing: PyYAML does not keep comments, so saving tag edits needs a patch strategy (or comment loss); `PUT /api/rules/source` takes the whole file with `If-Match`.

## Mock only

Rule edits, enable switch, stop_on_match, new rule, Save (nothing is written), Run job and dry run (the job is added in memory and moves pending, running, completed), the YAML tab and the rules.yml overlay (a textarea; no parsing), the qBittorrent pill, and all data (a seeded year of jobs, UTC). Drafts are lost on reload (the real editor has a local-draft restore).

## Pros

- Stats first, one place, little chrome; rule editing needs no YAML knowledge; scope is shareable as a URL.
- No dependency or build step; sub-path safe; keyboard and 390px work.

## Cons and risks

- Biggest rewrite of the three; the aggregate endpoint and the auth change come first.
- Tag editing and YAML round trip are the hard part; wrong sentence wording could mislead (unknown fields fall back to raw `field operator value`).
- A year of jobs makes the ribbon heavy: the mock caps outlier dots at 700 and uses p99 above 2000 jobs.
- Heatmap on a phone scrolls sideways. Charts have no table alternative yet.

## Open questions

- Retention: keep a year of jobs, or a daily rollup table?
- Save by whole-file `PUT` with comment loss, or a server-side patch?
- Keep a separate Jobs list for debugging (CLI or API only), or is the inspector enough?
- Does Esc closing the dock (and so the rule scope) surprise anyone?
