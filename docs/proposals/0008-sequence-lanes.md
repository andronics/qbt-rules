# 0008 Sequence Lanes

Mockup: [0008-sequence-lanes.html](0008-sequence-lanes.html) (single file, no network, seeded fake data; hash routes `#/rule/<id>?v=s|f|y`, `#/ref/conditions/<name>`, `#/day/<date>`, `#/changes`, and `?view=file&lane=<ctx>&dry=<torrent>&step=<n>&from=&to=&m=`).

## Concept

The organising idea of the rules side is the execution sequence. The engine runs rules in strict file order, for the job's context only, so the rules that run for one context are a subsequence of one list. Lanes draw exactly that: one lane per context (webhooks, schedules, manual, and "no context"), each a numbered timeline of compact tag sentences in the order the engine runs them, with a match bar from the selected heatmap range.

## Taken from 0005 and 0006, and what is new

- From 0005: the rules editor and sentence builder, and the year heatmap (four measures, range select, drag, Shift, month labels, day drill, arrow keys, single focus stop). From 0006: the vellum and graphite tokens, copied unchanged; the flow view, read-only and one rule at a time; reorganisation; `$ref` integration.
- New: lanes as the rules view; a `File order` view that shows the one list as a matrix (rule rows, one circle per lane holding its step); shadowing flags; a "what moved" review before saving; undo and redo; a dry-run scrubber; nested gates and `$ref` chips in the builder (`Inline a copy` replaces a ref by its block; a ref chip has no sibling fields, so a ref cannot be written with keys beside it, see design record 0006).

## Screens

One surface, no page trio. Top bar: brand, jump field (Ctrl-K, `/`), a "n moved, m edited" pill, theme. Lede sentence (range totals, and unreachable rules found by static analysis), heatmap hero with facts, then the lanes. Sheets (right, bottom on phones): rule (Sentence, Flow, YAML), ref, day (matches per lane, and at most five failed jobs as a debug aid), job (minimal inspector), changes. The palette jumps to rules, lanes, `$` refs, dates ("12 mar"), and commands. At 390 px one lane shows at a time, picked by chips.

## Reorganisation: one list, many lanes

- rules.yml is one list; a lane is a filtered view. A rule with no `context` runs in every lane (and in "no context"); a rule with several contexts appears in each, linked: hover or focus lights its twins, every card shows its file position (`#11`) beside its lane step, and "also in hourly 4/7" links jump to the twin.
- Order is therefore global, never per lane (no `priority:`, decided against). A move in lane L says "place X right before or after anchor A in the file", at the slot nearest X's old place. That is the least displacement, and any other slot only adds order changes.
- A single-context rule only changes order within its lane. A multi-context or context-less rule can change order in other lanes, when the file slots it jumps over hold rules that run there but not in L. The mock detects this and asks first: it lists each affected lane as before and after, says if a stopping or deleting rule is involved, and counts rules that become unreachable or reachable again. Choices: move in file order, split by context (explicit lists only: copy `x-L` for lane L, original keeps the rest; new id, new history), or cancel. A context-less rule cannot be split (it would miss contexts added later).
- Drag (grip), Alt+Up and Alt+Down, Alt+Home and Alt+End, and arrow buttons; dropping in another lane is refused with an explanation (membership is edited in the sentence's "when"). The File order view moves rows globally and reports the lanes it changed.
- Shadowing: `stop_on_match` and `delete_torrent` hide later rules for that torrent (the `stop` action only pauses). A rule whose conditions include everything an earlier stopper requires is shown hatched as unreachable (a syntactic test, never over-claimed); others show "after n stops".
- Changes sheet: moved rules found with a longest increasing subsequence (others merely shifted), before and after per lane, edited sentences. Ctrl-Z, Ctrl-Shift-Z, Ctrl-S.
- Dry run: pick a fake torrent (and edit ratio or category), step through a lane with a slider, Prev, Next, Play. Each rule shows matched, no match (the failing leaf with its actual value), skipped by an earlier stop or delete, or paused; actions show applied or already done, and later rules see earlier changes.

## Graphics

Inline SVG heatmap and CSS lanes, bars, flow and matrix; no library. Bars are logarithmic (stated on screen). Pass and fail always carry a glyph.

## In the real app

- Jinja shell (auth, CSRF, urls, version) plus vanilla ES modules from `/static`, hash router, no build step; Ace stays for whole-file YAML and refs.
- Dependencies: none for lanes, heatmap, flow or dry-run. ruamel.yaml only for in-rule edits that must keep comments (TODO.md); a record is needed. Reordering needs no ruamel: splice whole rule blocks with their leading comments by line span (ruamel attaches leading comments to the previous item, so a moved item would lose or swap them; to verify), then `PUT /api/rules/source` with `If-Match`.

## Pros

- Shows what the engine does: order, reach and shadowing; the one-list problem is stated, not hidden.
- No new dependency for reorder; edits are reviewable and undoable before any write.

## Cons and risks

- Wide: six or seven lanes need horizontal scroll on desktop. Twin rules repeat. Shadow analysis is syntactic (misses `any` or `none` overlaps).
- A moved rule keeps its history, a split rule starts a new one (id is identity). Counts are historic, not for the new order.
- Needs a browser test suite; drag and keyboard reorder need an accessibility pass.

## Open questions

- Is a split by context acceptable, or should a move across lanes simply always be global?
- Show pinned or locked guard rules (a marker in `meta`)?
- Session read access for stats (`KeyOrSession` for reads, or a `/ui/api`)? Rollup table or longer `cleanup_after`?
- ruamel.yaml for in-rule edits, or comment loss inside the edited rule?

## Backend gaps

1. Browser sessions cannot call `/api/jobs` or `/api/stats` (API key only): a public-interface decision.
2. No per-day history: a rollup (jobs, failures, run seconds, actions by context; matches by rule and context, kept past 7 days) in both queue backends.
3. No endpoint for the context list with source (webhook, cron, manual), nor schedule via the API; `GET /api/rules` and the catalog for sentences.
4. Dry run on a torrent needs `POST /api/rules/preview` (one lane or rule, one torrent, no side effects; `ConditionEvaluator.evaluate(trace=...)` exists) and a torrent list (privacy cost). Block-level reorder needs a save route, or the whole-file PUT.

## Mock-only

All numbers (seeded, today 20 Dec 2026), the incident week and outage, the guard rule volume, the tag-hd-movies cutoff; the evaluator (approximate, no short-circuit marks), fake torrents; validation; Save, undo history and split; failed jobs and the inspector; the YAML emitter; the shadow test.
