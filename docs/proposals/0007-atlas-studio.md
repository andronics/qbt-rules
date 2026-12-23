# 0007 Atlas Studio

Mockup: [0007-atlas-studio.html](0007-atlas-studio.html) (one self-contained file, no network, seeded fake data, today fixed at 20 Dec 2026; hash routes such as `#/?r=stop-idle-public&t=dune&c=cron`, `#/?from=2026-03-09&to=2026-03-15&m=failures`, `#/?g=ctx`, `#/?b=c.private-tracker`). Unsaved edits survive a reload through `sessionStorage` (a stand-in for the editor's draft).

## Concept

The closest synthesis of rounds 2: 0005's year heatmap is the hero and the scope control for the whole surface; 0006's colours and read-only flow; 0005's sentence builder. A rule opens in a dock beside the surface. Reorganising rules is a first-class job, not a side effect: an ordered rail previews every move before it is saved.

## Taken from 0004, 0005, 0006, and what is new

- 0005: year heatmap (jobs, failures, run time, actions; failed-share corner mark; range by drag, Shift, month label; click selects a day, which turns the charts into hours; keyboard grid with a live region), sentence builder, bottom-sheet behaviour on phones.
- 0006: vellum and graphite tokens used verbatim (light and dark pair; green and vermilion only for pass or fail, always with a glyph), the flow, the dry-run overlay, Alt+arrow reorder, undo.
- 0004: stats-first single surface and the debug-only job inspector. No Overview, Jobs or Rules pages.
- New: nested all, any, none groups; `$ref` and `${vars.x}` as distinct tokens; extract, inline and rename of shared blocks; whole-file reorder with impact preview, shadowing check, diff and undo; one trace torrent that overlays the rail, the sentence and the flow.

## IA and screens

- Top bar: brand and a jump field (Ctrl K, also `/`) plus a theme toggle. The palette navigates: rules, shared blocks, dates ("12 mar", "last 30 days"), measures, commands including "Move X above Y".
- One scrolling surface: lede with call-outs (worst day, no-data day, unreachable rule), heatmap, four figures with deltas, jobs over time, jobs by context, the rail, shared blocks and values.
- Dock (right at 1440, full-screen sheet below 1024): Sentence or YAML beside the Flow at 720 px, tabs below that. A change bar appears when the file differs from the saved one.
- Sentence: id, enabled, stop on match, contexts, plain-language line, the tree, live checks. Rows are inline selects and inputs; a `$ref` is a boxed link token that expands in place (read-only, with Open block and Inline here) and cannot take sibling keys, per design record 0006. `vars` are dashed tokens with the resolved value.

## Interactions

- Reorder: grips drag (pointer), or Space picks up, arrows move, Space drops, Escape cancels; Alt+Up and Alt+Down step. File order and By context share one order: By context lists each context's rules in run order (a rule without `context` appears in every group, italic), and a step passes the next rule in that group.
- Live preview (fixed-height panel, so rows never shift under the pointer): "moves above X"; which crossed rules share a context (none shared: "no effect on any run"); relations gained or lost: an earlier `stop_on_match` rule that makes this one unreachable or narrower, an earlier deleting rule, a rule that reads tags or category before another sets them; and the change to the trace of the chosen torrent.
- Review: bar then dialog with Order (old to new position, new warnings only) and File diff (LCS over generated text; comments move with their rule). Save, Revert all, Undo and Redo (Ctrl Z, Ctrl Shift Z) cover rule, ref and order edits in one history. Disabled when errors exist.
- Builder keys: arrows walk rows, Enter edits, A adds, G groups, X extracts, M menu, Delete removes, Alt+arrows reorder, Ctrl D duplicates, Escape returns to the row.

## Graphics

Hand-written inline SVG and CSS variables, no library: heatmap, sparklines, stacked bars (with a hidden data table), horizontal bars, derived flow (nothing positional stored; solid, dashed and dotted rails for all, any, none).

## In the real app

- Jinja shell (login, CSRF, version, URLs) plus vanilla ES modules in `static/`, hash router, no build step. Sub-path safe: no absolute URLs. Untrusted text goes through `textContent`; the mock uses an escaping helper.
- Dependencies: none in the browser. Server: `ruamel.yaml` for structured saves, justified by TODO.md ("Rules editor: what's next"): PyYAML drops comments, anchors and order of keys, and a reorder or an extract must keep every comment (the mock moves a rule's comment with it). PyYAML stays the parser that decides meaning. Needs a design record and a check that the name and licence are right.
- Ace stays for "Edit whole file"; the YAML tab here is read-only.

## Pros

- One surface answers "is it working" and "what runs in which order" with the same scope and trace.
- Order mistakes are caught before saving, including the rule that can never run.
- Shared blocks become visible and safe to edit, rename, extract and inline.

## Cons and risks

- The shadowing and dependency checks are heuristics (see below); a wrong "unreachable" could be trusted too much. The engine only decides at run time.
- Dense: a rail, a tree and a flow at once; 720 px of dock leaves 720 px for the surface at 1440.
- Needs auth, history, patching and preview work before any number is real.

## Open questions

- ruamel.yaml, a line-span patch, or a server PATCH route for structured saves?
- Rollup table or a longer `cleanup_after` for the year? Which timezone defines a day?
- Session access to stats: widen `KeyOnly` for reads, or a `/ui/api` prefix?
- Is the file-level trace (one torrent through every rule) worth a new preview endpoint?

## What the backend does not provide today

1. A browser session gets 401 on `GET /api/jobs` and `/api/stats` (`KeyOnly`): needs a design record.
2. No per-day history: needs a rollup written at job end in both backends (jobs, failures, seconds, actions, hours, per-rule matches); raw jobs expire after `queue.cleanup_after`.
3. No structured rule edit: needs ruamel.yaml-style text patching, addressable rules and blocks, and the existing `PUT /api/rules/source` ETag flow.
4. No preview: a dry run runs the saved file over all torrents. Needs `POST /api/rules/preview` (one unsaved rule or whole order, one torrent, trace per leaf, action verdicts) and a torrent picker source.
5. No catalog of field types (operator checks), no per-action counts, no p95.
6. Context-to-source labels (hook, timer) are not in config; the engine's own facts used here are verified in `engine.py`: strict file order, `stop_on_match` hides a torrent from later rules, deleted torrents are skipped, the torrent is re-read after each applied action.

## Mock-only

All numbers, the incident week and the outage day; the failed-job rows; Save (no request, no ETag or 412); the validator and the evaluator; the YAML emitter (never parsed back); torrents, contexts and their source labels; shadowing, reads-before-set and delete relations (no `$ref`-aware subsumption beyond equal atoms); new rule and rule rename side effects on stats.
