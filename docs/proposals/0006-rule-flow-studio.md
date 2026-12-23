# 0006 Rule Flow Studio

Mockup: [0006-rule-flow-studio.html](0006-rule-flow-studio.html) (single file, no network, sample data; deep links `#/r/<rule-id>/<sentence|diagram|yaml>?t=<torrent>&c=<context>` and `#/stats?m=failures`).

## Concept

A studio for one rule at a time. A slim rail and Ctrl-K pick the rule; the rule is one model shown as a tag sentence, a left-to-right flow or YAML, all editable and always in sync. Around it: a per-rule stats strip and a dry run that paints the result onto the rule. A second workspace, Stats, shows the whole instance.

## What changed from 0003 and why

- Information architecture dropped (critique: "all three stuck to the same page structure"). No Overview, Jobs or Rules pages: one shell, two workspaces (Rule, Stats), panels and dialogs, hash routes.
- No job tables, Gantt or Sankey (critique: lists of jobs are pointless, want stats). Jobs appear only as counts; a heatmap day or `Ctrl K debug` opens a small inspector for at most five failed jobs.
- Palette replaced (critique: aurora, purple, glass). Flat paper surfaces, 1px rules, 3px corners, no gradients or blur. Light: vellum `#eceee8`, paper `#fbfbf7`, ink `#1b2320`. Dark: graphite `#131615`, `#1a1e1d`, `#e8ebe6`. One ink-blue accent (`#1f4e8c`, dark `#8ab1ee`) only for selection, focus and the data ramp; green and vermilion only mean pass and fail and always carry a glyph. Primary buttons are ink, not colour. Text contrast is 5.1:1 or better in both themes, borders 3:1. Chosen because it stays quiet next to dense graphs and reads like a ledger, not a dashboard.
- Diagram kept and developed (critique: likes it, one rule at a time). Layout is derived, never stored: conditions run left to right as gates, then fall into a vertical action list. Nothing positional is saved, so 0003's layout-persistence question goes away.
- From 0002: the palette (primary way to switch rule) and the year heatmap. From 0001: "WHEN ... IF ... THEN" sentences (also a one-line summary on every view) and graphs for stats.

## IA and screens

- Shell: top bar (brand, jump button, Rule and Stats tabs, theme), rail of rule ids in execution order (matches the engine; Alt+Up/Down reorders), main area. Login stays a server page.
- Rule workspace: header (id, description, enabled, stop on match), stats strip (matches 30 d with spark and trend, last run, failures, 26-week heatmap), toolbar (Sentence 1, Diagram 2, YAML 3, undo, validity badge, Dry run, Changes, Revert, Save), the view, and a side panel with Inspect and Dry run tabs.
- Diagram: trigger, then `all`, `any`, `none` gates side by side (siblings are ANDed, engine order fixed), nested groups inside a gate, a MATCH node, numbered actions, an end node (stop on match). `any` is a dashed rail, `none` dotted. It zooms to fit and goes vertical on phones.
- Stats workspace: four tiles, 365-day heatmap (Jobs or Failures, click or Enter opens a day), jobs per day, matches by rule (click opens the rule), actions by type, job time, plus a data table.
- Argument for the SPA: a rule is a document with selection, undo, drafts and an overlay; paging between server pages would drop them. Against: JS required, session and CSRF on every call, harder a11y, no server-rendered fallback, `tests/unit/test_web.py` covers pages today. Recommendation: SPA for the studio only, keep `/login` and the Ace editor as "Edit whole file".

## Interactions

- Pointer: click selects; grips drag a condition within or between gates (a gate change changes the logic) and reorder actions; `+` slots add; menus filter as you type.
- Keyboard: arrows walk nodes, Enter edits, A adds after, Alt+arrows reorder, Delete removes, Ctrl+D duplicates, Ctrl+Z/Shift+Z, Ctrl+S, D dry run, 1-3 views, Esc clears; a "Gate" select moves a condition between gates without dragging. Every graphic has a text view.
- Validation: field and operator mismatch ("info.category is text; > does not apply", Fix button), bad value kinds, empty `any`, delete_torrent defaults, unknown action. Errors block Save.
- Dry run: pick a sample torrent and context; passed, failed and not-evaluated (short-circuited) marks appear on sentence, diagram and YAML gutter, with actual values, which actions would run and which are already applied. In a `none` gate a check passes when it does not match.

## How it is built in the real app

- A Jinja `studio.html` shell plus vanilla ES modules in `static/studio/` (model, yaml, views, side panel, stats). No build step, as today; the mock is about 1,300 lines of JS (a quarter is sample data) and 380 of CSS. Hand-rolled SVG and HTML, no library: the graphs are tens of nodes. Dependency impact: none. A design record is still needed (AGENTS.md rule 2: new public interface and UI structure).
- Routes are hash-only and URLs come from server-rendered `window.QBT.urls`, so a reverse-proxy sub-path works. Untrusted text goes through `textContent`.
- The YAML view is the vendored Ace. Saving splices the edited rule's span (line range from the validator's locator) into the file text and uses the existing `PUT /api/rules/source` with `If-Match`; other rules' comments survive. PyYAML has no round trip, so comments inside the edited rule are lost when saved from the graph (warn, or save only from YAML). No ruamel dependency is proposed.

## Pros

- Matches the user's mental model: one rule, readable three ways, tested before saving.
- Stats answer "is it working" without a job list; the palette makes 50 rules as easy as 5.
- No dependency or build step; the tree model keeps all/any/none siblings exact.

## Cons and risks

- Must not regress the editor: server validation (debounced `POST /api/rules/validate`, issue paths mapped to nodes), ETag save and the 412 conflict dialog (editing rule A conflicts with a save of rule B, since the ETag is per file), diff, history, drafts, read-only mode, config.yaml tab. The mock simulates only validation, diff, drafts and save.
- Not modelled: `$ref` and `${vars}` rules (would be one read-only node showing the resolved tree), `refs:` editing, comments, multi-document edits. Rail reordering is not persisted.
- More JS than server pages; a rule with three wide gates needs zoom (floor 64%) or scroll.

## Not provided by the backend today

1. Auth: `GET /api/jobs`, `GET /api/stats` and `DELETE /api/jobs/{id}` are API-key only (`KeyOnly` in `api.py`), so a browser session gets 401. Live stats need those reads opened to a session: a public-interface decision, so a design record. Delete stays key-only.
2. Per-rule stats: each job result has `by_rule` (matched, actions_executed, actions_skipped, errors) but nothing aggregates per period. Needed: daily buckets by context and rule (`GET /api/stats/history`), computed on read (100 jobs per page, thousands a year) or a rollup written at job completion. `queue.cleanup_after` deletes old jobs, so a year heatmap needs a rollup that outlives it.
3. Also invented in the mock: jobs, failures and time per day, actions by type (the engine counts per rule, not per type), last run per rule, per-rule failures (a job error is not a rule error), the torrent picker and field values (no torrent list API; a new endpoint with privacy cost), contexts with their source, and the field-type table behind the operator check (the catalogue has value kinds, not field types; the server validator checks values only).
4. Dry-run detail: `ConditionEvaluator.evaluate(trace=...)` already records `{field, operator, value, actual, passed}` per evaluated leaf, but no caller uses it, records have no path to map onto nodes, gate and context results are absent, and skipped-as-idempotent is only a debug log (`_should_skip_idempotent` is reusable). `POST /api/execute?dry_run=true` runs every rule over every torrent and returns counts. Needed: `POST /api/rules/preview {rule, hash, context}` running one unsaved rule on one torrent without side effects, trace plus action verdicts (new public interface).
5. Mock-only: all data and history, client-side validation and evaluation, the parser, Save and conflicts, new rule, rail order, last-run times.

## Open questions

- Is a rollup table (and its retention) acceptable, or is job retention raised?
- May the browser session read jobs and stats, and is a torrent list for dry run acceptable?
- Is graph save allowed to drop comments inside the edited rule, or must graph edits go through a comment-preserving patch?
- SPA for the studio, or keep server pages and add the studio as one more page?
