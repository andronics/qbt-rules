# 0005 Atlas Year View

Mockup: [0005-atlas-year-view.html](0005-atlas-year-view.html) (one self-contained file, no network, fixed-seed fake data; hash routes such as `#/?m=failures&from=2026-03-09&to=2026-03-15`, `#/day/2026-03-11`, `#/job/2026-03-11/<id8>`, `#/rule/<id>?v=f`, `#/yaml`).

## Concept

0002's light, airy editorial voice, rebuilt around one surface: a year heatmap that is the navigation. Pick a day, a week, a month or any dragged range and every figure and chart below answers that range. There is no Overview, Jobs or Rules page.

## What changed from 0002 and why

- Information architecture dropped (critique: "all three stuck to the same page structure"). One scrolling story plus sheets: the year, figures, days, rhythm, pace, work, rules. Sheets hold day, job inspector, one rule, rules.yml.
- Stats first, no job list (critique: "tables of jobs are pointless"). A job is reachable only by heatmap cell, then day sheet dot, then inspector, or two palette commands ("Latest failed job", "Slowest cron scan"). The cards-by-day view is gone.
- Heatmap is the hero (critique: "you can see the entire year and where the hotspots lie"). Fill follows a switchable measure (jobs, failures, run time, actions applied); a corner mark shows failed share on every other measure; hatching is no data. Added: weekday-by-hour matrix, streaks, anomaly callouts, range selection.
- Rules are editable tag sentences, borrowed from 0001's `IF .. then ..` in 0002's serif voice. YAML is the power view (sheet, or one rule's tab). One rule's flow diagram (the 0003 idea, one rule only). No 0003 colours; buttons are ink outlines.
- Palette (Ctrl-K, `/`) is the main navigation: dates ("12 mar"), ranges, measures, rules, start or dry-run a job, inspect, theme.

## Screens and interactions

- Surface: lede sentence and anomaly callouts; heatmap with measure and range presets; four figures with deltas and sparklines; Days (stacked bars plus failure share line); Rhythm; Pace (median and p95 band for cron scans); Work (action bars, context ring); Rules (sentence, sparkline, matches per row).
- Heatmap: click selects, second click opens the day, drag or Shift-click extends, month label selects the month. Keys: arrows (week/day), Shift extends, Enter opens, Space selects, 1-4 measure, Esc clears; live region reads the day.
- Day sheet: dot per job (time across, log duration up), failure groups, per-hour bars. Dots step with arrows, `F` jumps to failures, Enter opens the inspector.
- Rule sheet: Sentence (field, operator, value, action are inline selects and inputs with live checks, add, remove, reorder; `$ref` shown as locked chips), Flow, YAML. Save and Revert.
- State lives in the hash: reload and back work, and sub-path serving is safe (no History API paths). Dark toggle, `prefers-reduced-motion`, 390 px (charts scroll sideways, sheets become bottom sheets).

## Graphics

Hand-built inline SVG and CSS variables, no library: year heatmap, weekday-hour matrix, stacked bars with a rate line, percentile band line, sparklines, ring, horizontal bars, dot plot, rule flow.

## In the real app

- Jinja shell (auth, CSRF, version, URLs) plus vanilla ES modules from `/static`, hash router, no build step, hand-rolled SVG. Nothing new to install. An SPA is right here (one surface, sheets, state in the URL), but it makes every view depend on JSON routes, so the work is the API.
- Against an SPA: the current server-rendered pages degrade without JavaScript; this one would not. Keeping Jinja for login only is a decision for the record.
- Dependencies: none. Ace stays for the YAML sheet (already vendored; the mock uses a textarea).
- New write path: structured rule edits must not drop comments, anchors or `$ref`. pyyaml re-dumps and loses them. Options: patch the rule's line span in the source text, or add ruamel.yaml (a dependency needing a record).

## What the backend does not provide today

1. Browser sessions cannot call `GET /api/jobs`, `/api/stats` or `DELETE /api/jobs/{id}`: `api.py` uses `KeyOnly`. Live or polled stats need a session-capable auth dependency. That is a public-interface decision and needs a design record.
2. A year of history is not stored. SQLite and Redis keep one row per job (`jobs`: id, context, hash, status, created_at, started_at, completed_at, result JSON, error, dry_run) and `queue.cleanup_after` deletes finished jobs after 7 days by default. `get_stats` returns totals and one average only. `metrics.py` counters are in memory and reset on restart. Needed: a rollup written when a job ends, in both backends (`QueueManager` gains a method): hourly rows by context, status and dry_run with count, run seconds, duration histogram buckets (for p50/p95), torrents, actions executed and skipped, errors; plus per-day, per-rule matched, executed, skipped, errors; plus per-day error-class counts. Estimated 35k jobs a year gives about 40k hourly rows and 4k rule rows, roughly 5 MB, never purged. Alternative: set `cleanup_after` to 365d, roughly 25 MB or more a year (by_rule JSON per job and tracebacks), and a bigger VACUUM. Redis needs counter hashes instead of rows. Backfill is limited to the 7 days still held.
3. Also absent: p50/p95 and run time per day (only an average), hour-of-day counts, per-action-type counts (the result has per-rule counts only), streaks, anomaly detection, failure classes, `GET /api/rules` fields for sentences (needs the catalog), a per-day job list for the day sheet (`GET /api/jobs` is key-only and capped at 100), rule paused state over time.
4. Raw jobs expire, so the inspector works only inside `cleanup_after`. The mock shows it for the whole year; the palette's retention switch shows the honest version (hourly bars only).

## Mock-only

Every number (seeded generator, today fixed at 20 Dec 2026, UTC), the incident week, holiday, outage and slow day; starting a job (adds to today's cell, no request); Save and Revert; rule enable; the YAML parser (handles only the shape the editor writes, no nested groups); tracebacks and hashes; sentence wording per field and action.

## Pros

- Answers "where are the hotspots, and what happened then" in one view; the debug path is two clicks.
- No dependencies, no build; one design language for stats, rules and YAML.
- Sentences make a rule editable by a non-YAML user; YAML stays one click away.

## Cons and risks

- Needs a new rollup table, a migration in both backends and an auth change before any chart is real.
- Day buckets: UTC or server local or viewer local is unresolved; the matrix depends on it.
- Rewriting `rules.yml` from sentences risks losing comments and refs; nested groups have no sentence form yet.
- A year view is empty on day one (7 days of history), so the first release would look sparse.
- Hand-rolled SVG and a palette combobox need tests and an accessibility pass; the heatmap grid is a single focus stop with `aria-activedescendant`.

## Open questions

- Rollup table (about 5 MB a year) or longer `cleanup_after`? Retention for each?
- Session access to the stats routes: extend `KeyOrSession` to read routes only, or a new `/ui/api` prefix?
- Edit rules by line-span patch, ruamel.yaml, or a server `PATCH` route?
- One SPA for all, or keep server pages for login and the editor?
- Which timezone defines a day?
