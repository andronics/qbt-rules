# 0003 Flow Canvas

Mockup: [0003-flow-canvas.html](0003-flow-canvas.html) (single file, no network; open it in a browser; `#ov`, `#jobs`, `#rules` deep-link the views; theme toggle top right).

## Concept

Show qbt-rules as what it is: a flow. Torrents enter through contexts, pass rules, and end in actions. The UI draws that flow instead of listing it. An aurora gradient and glass surfaces (dark and light themes) frame three graphic centrepieces: a Sankey on Overview, a swimlane timeline on Jobs, and a pannable node canvas on Rules.

## Prioritises

- Seeing structure and volume at a glance (what matches, where it goes, when jobs ran).
- Graphics as the primary interface, with tables and YAML as secondary views of the same data.
- Cross-linking: Sankey rule node opens that rule on the canvas; list rows and timeline bars highlight each other.

## Pages

- **Overview:** four status rings (pending, processing, completed, failed), a Sankey torrents > contexts > rules > actions (1h/24h/7d), recent jobs, rules summary with 24h matches.
- **Jobs:** swimlane Gantt by context, bars coloured by status, filter chips, zoom slider and buttons, scrub strip (draggable window over the full 24h), click-a-bar popover, compact list, Start job dialog (context cards, dry run).
- **Rules:** canvas with one framed graph per rule: trigger > tests > all/any/none gates > actions, bezier edges with animated flow, enable switch per rule, inspector panel, live YAML peek, minimap, zoom/fit. Login is unchanged here (plain glass card; not mocked).

## Interactions

- Hover or focus a Sankey node or link: its whole upstream and downstream path stays lit, the rest dims.
- Timeline: drag to pan, ctrl+wheel or slider to zoom, drag the strip window; arrow keys pan, +/- zoom; Enter opens a bar; Esc closes.
- Canvas: drag background to pan, wheel to zoom, drag nodes (arrow keys nudge a focused node), click a node to inspect and edit field/operator/value, gate type, action type and params, trigger context.
- YAML peek follows edits, highlights the lines of the selected node, and hovering a line highlights its node. Raw mode shows the whole file in a textarea.
- Disabling a rule on the canvas changes the Overview Sankey. Starting a job adds a bar that goes pending > processing > completed.

## Graphics approach

Mockup: vanilla JS, inline SVG, CSS variables for both themes, no libraries. Sankey and Gantt are SVG built from data; canvas nodes are absolutely positioned HTML (crisp text, focusable) over one SVG layer for edges.

Real app: keep Jinja server-rendered pages. Each graphic gets a JSON blob (job list, rule tree, flow counts) from new read-only routes or embedded `<script type="application/json">`, and one small ES module per page under `static/`, served as-is. No build step. Hand-rolled SVG (about 600 lines of JS here) rather than d3-sankey, Cytoscape or React Flow: our graphs are small (tens of nodes), a library would be a new dependency plus a bundler or a vendored file, and the layout here is simple. Dependency impact: none. If canvas editing grows (add/remove/connect nodes), revisit with a design record.

## Pros

- Matches the product's mental model; rule logic (nesting, ALL+NONE siblings) is easier to read as a graph than as indented cards.
- Strong first impression; Sankey answers "what is my setup doing" faster than counters.
- No new dependency, no build step; progressive: tables and YAML remain.

## Cons and risks

- Most JS of the three options; the canvas is the riskiest part to maintain and test.
- Canvas editing competes with the existing YAML editor. The mockup edits are cosmetic; real edits need validation, comment-preserving YAML round trips and a save path. Safer first step: canvas is read-only plus YAML editor, with inspector edits later.
- Accessibility: nodes are focusable with keyboard nudge, but a graph is hard for screen readers; a "list view" of the same rule tree must stay available (today's Rules list can be that fallback). Sankey needs a data table alternative.
- Colour carries meaning (status, context); the palette needs a contrast audit in both themes.
- Gantt of second-long jobs is unreadable at 24h zoom; real data needs minimum bar widths and clustering for busy contexts (`on_added` can fire hundreds of times a day).
- Glass blur costs GPU on weak devices; needs a reduced-effects fallback. Mobile gets pan/scroll, not a good editing surface.

## Open questions

- Is the Sankey fed by new job statistics? Each job stores per-rule `by_rule` counts (matched, executed, skipped, errors) in its result, but no per-period aggregate or torrent-to-context flow volume exists; the mockup flows, the 24h/7d ranges and the timeline job durations are fake or would need a new endpoint (a design record). `GET /api/jobs` is API-key-only, so a page cannot fetch the list with its session today.
- Layout persistence: are dragged node positions saved (new file format, needs a record) or recomputed each load (decided for now in the mockup: not saved)?
- Gates sit after their tests (signal flows into them) rather than nested around them; tests fan out from the trigger. Acceptable, or prefer tree order?
- Does the web UI stay behind the existing session login unchanged, with no multi-user roles?
- Decided here: contexts shown as lanes include `manual`; "Start job" is a dialog, not a page. Say if you want either changed.
