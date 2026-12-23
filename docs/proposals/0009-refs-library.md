# 0009 Refs Library

Mockup: [0009-refs-library.html](0009-refs-library.html) (one file, no network, fixed-seed fake data, 8 rules over 7 refs). Hash routes: `#/`, `#/refs`, `#/rule/<id>?v=s|f|y`, `#/ref/<conditions|actions>/<name>`, any of them with `?m=&from=&to=&c=<context>&day=<date>`.

## Concept

Rules are compositions of reusable parts, so the references (`refs.conditions.*`, `refs.actions.*`) become the second organising idea beside the rules. Two scopes (Rules, Refs) on a slim rail and in Ctrl-K, one year heatmap above both. The studio's job is to make `$ref` pleasant: see where a ref is used, extract one, adopt one, rename or retire one safely.

## Taken from 0005 and 0006, and what is new

- 0005: the rules editor and its tag sentence (now with nested all/any/none gates), the year heatmap with all four measures, range select, drill to day, keyboard navigation. 0006: the flow view, read-only and per rule or ref, and rail reordering. Palette: vellum and graphite, ink-blue accent, from 0006's CSS unchanged.
- New: the Refs scope (health findings, rules-by-refs composition matrix, ref cards), the ref page, the `$ref` chip, extract, inline, rename, delete-blocked, near-duplicate detection, order check, review-and-diff before saving.

## IA and screens

- Shell: minimal top bar (brand, jump bar that shows where you are, unsaved pill, help, theme), rail with Rules and Refs tabs, one main area. No Overview, Jobs or Rules pages; no job list. The heatmap is the hero and scope control; on a rule or ref page it shrinks to a strip.
- Rules scope: four facts (matches, share through refs, refs in use, to tidy), then rules in file order with context, one-line sentence, ref chips, matches and sparkline. Context filter chips.
- Refs scope: Library health findings, composition matrix (rows rules, columns refs, filled dot direct, ring via another ref), matches per ref, cards (sentence, where used, volume, Open, Rename, Delete).
- Ref page: sentence builder, "editing this affects N rules" bar with jump links, where-used graph (rules, refs using it, this ref, refs it uses), volume, checks. Rule page: facts, sentence, flow, YAML, checks, refs reached.
- Day sheet (`?day=`): rule and ref matches that day, plus a debug disclosure of at most five failed jobs. Bottom sheet at 390 px.

## Interactions

- `$ref` chip: tagged REF, expands in place read-only (nested refs too), opens the ref, menu: inline here, replace, add a condition beside (wraps both in `all`), remove.
- Extract: Select to extract, tick siblings of one gate, name prompt with live checks, preview of the new block, this rule before and after, and every other rule holding an identical block (checked by default, canonical form, order-insensitive for conditions). Multiple items from an `any` gate become an `any` block, from a `none` gate an `any` block (same meaning), actions need a contiguous run. Similar blocks are listed, not touched.
- Inline: one chip, or Inline everywhere (rules and refs, optional delete). Rename: new name, list of every `$ref` that changes, refs.meta and comment move. Delete: blocked while used, with the users and the validator consequence, or "inline everywhere, then delete"; unused deletes directly.
- Findings: unused (shallow, as `unused_refs` counts), inline copy of a ref (adopt), same block in 2+ rules (extract), similar groups (half or more leaves shared).
- Validation inline in the builder, wording from `rules_validation.py` and `errors.py`: keys beside a `$ref` (0006 record: error), Unknown reference, type mismatch (actions ref in conditions), cycle (ref picker refuses to insert one), empty groups. The ref picker shows these as you type. Mock approximations of the linter: operator and field-type checks.
- Reorder in the rail: Up and Down on the grip, or drag. Rules order is run order (physical, no `priority:`); refs order is cosmetic. Order check: a deleting rule moved above a `stop_on_match` guard (overlapping contexts), a ref defined after its user. Every edit is undoable (Ctrl Z); Review shows validation, order check and a line diff, Save is blocked by errors.
- Ctrl-K or `/`: rules, refs, dates ("12 mar", ISO), contexts (filter), commands. Heatmap: arrows, Shift extends, Enter opens the day, 1-4 measure, Esc clears.

## Graphics

Hand-built inline SVG and CSS: heatmap, sparklines, composition matrix, where-used graph, horizontal bars; flow as nested HTML boxes (REF boxes inside gates).

## In the real app

- Jinja `studio.html` shell (auth, CSRF, version, URLs) plus vanilla ES modules in `static/studio/` (model, yaml, builder, refactor, views); hash routes; no build step. No library. The mock is about 1,500 lines of JS.
- Dependency: ruamel.yaml, to patch one rule or one `refs` entry without losing comments (the mock keeps comments as notes, which proves nothing). PyYAML stays the judge of meaning (TODO.md). Needs a design record and a check that YAML 1.2 reading matches.
- A refactor touches several rules at once, so saving needs one `PUT /api/rules/source` of the whole patched text with `If-Match`; the validator, diff, history and 412 dialog already exist.

## Pros

- Makes the shared blocks visible and safe to change: blast radius before an edit, no dangling refs.
- Finds repeated logic and drift (a guard copied three times) without a new engine feature.
- Reuses the validator's own messages, so the UI cannot promise more than `validate` says.

## Cons and risks

- More surface than 0005 or 0006 alone; extract, rename and inline are structural edits with no server support yet.
- Identity is textual: a block equal after canonicalisation, not equal in meaning. Moving a ref's definition order changes nothing at runtime but shows in the diff.
- Mock order check is a heuristic, not an analyser.

## Open questions

- Add ruamel.yaml, or splice line spans and refuse structured edits to commented rules?
- Should ref usage be measured in the engine (a per-ref pass counter), or stay derived from rule matches?
- Extract from inside a ref (nested block), and adopting inside other refs: not built.
- Should `refs.meta` descriptions and tags be required for refs shared by three or more rules?

## Backend gaps

1. Browser sessions cannot call `/api/jobs` or `/api/stats` (`KeyOnly`): live stats need an auth change and a design record.
2. No per-day history: the heatmap needs a rollup (jobs, failures, run time, actions, per-rule matches) that outlives `cleanup_after` (7 days). Per-ref volume does not exist at all; the mock sums the matches of the rules that reach a ref.
3. No server-side analysis: findings, near-duplicate detection and the order check run in the browser; a real one would sit next to `rules_validation.py`.
4. No structured write path (ruamel.yaml, above) and no `POST /api/rules/validate` for an unsaved model beyond today's text endpoint.

## Mock-only

All numbers and history, the incident week and the down day; the whole model, parser-free YAML generation (YAML tab is read-only), comments as notes, Save (no request), the linter's field and operator checks, order check, findings, the debug failed-job list, ruleset and ref names.
