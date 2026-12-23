# 0001 Command Deck

Mockup: [0001-command-deck.html](0001-command-deck.html) (open in a browser; self-contained, no network).

## Concept

A dark, dense, neon-accented operations console. A slim icon rail on the left switches
between Overview, Jobs and Rules; a status bar shows qBittorrent connection, worker state and
a primary "Start job" button. The Overview is a wall of live graphics: KPI tiles with glowing
sparklines, a 24h throughput area chart, an animated queue pipeline, a status donut, a live
activity feed and top rules. It feels like mission control for the queue.

## What it prioritises

- Glanceable health: is the queue moving, is anything failing, is qBittorrent reachable.
- Information density for a power user on a desktop or wide monitor.
- Graphics over prose: every number has a shape next to it.

## Pages covered

- Overview: KPI tiles, throughput area chart with hover tooltip, queue pipeline, status
  donut, live feed, top rules.
- Jobs: status filter chips, table with progress bars, click a row for a slide-in drawer
  (timeline, matched rules, context).
- Rules: each rule as a readable sentence of chips (IF ALL conditions, then actions), with an
  enable toggle and an Enabled/Disabled filter.
- Phone width: the rail becomes a bottom tab bar, tables scroll sideways, drawer goes full width.

## Interaction ideas

- Drawer instead of page navigation for job detail; Esc or the scrim closes it.
- Hover crosshair on charts; live feed updates without reload.
- Rules shown as sentences, so reading a rule needs no YAML knowledge.
- Possible next steps: keyboard shortcuts (g j, g r), command palette, click a donut slice
  to filter Jobs.

## Graphics approach and implementation

- Mockup draws hand-built inline SVG. Real app: keep that. Sparklines, donut and the area
  chart are small enough to generate server-side as SVG in Jinja macros, or client-side with
  ~100 lines of vanilla JS, so no chart library is needed.
- Server-rendered Jinja pages as today; JS only for the live parts (polling or SSE for the
  feed, KPIs and chart data from the JSON API, the drawer, toggles). Note `GET /api/jobs` and `GET /api/stats` accept the API key only today, not the browser session, so polling needs new session-readable routes or an auth change (public interface).
- No build step: one CSS file with custom properties, a few ES modules served as static files.
- Dependencies: none new. Icons are inline SVG. Fonts fall back to system/mono stacks.
  If hover-rich charts later become a requirement, uPlot (about 45 KB, MIT) is the one
  addition worth a design record; it would be justified then, not now.
- Needs a small JSON endpoint for throughput buckets (jobs per hour, by outcome) and an
  activity stream. Both are public-interface changes, so a design record first.

## Pros

- Strongest "wow" and clearest at-a-glance status of the three styles.
- Cheap to run: no framework, no build, no new dependency.
- Dark theme suits a tool people leave open on a second monitor.

## Cons and risks

- Dense and busy; weaker for occasional or non-technical users.
- Dark-only as drawn; a light theme doubles the colour work and glow effects do not translate.
- Neon glow and animation need `prefers-reduced-motion` handling (the mockup has it) and
  care for contrast; small grey labels are near the accessibility limit.
- Not provided by the backend today: time-bucketed throughput, an activity/event stream, the qBittorrent connection indicator, the progress bars on job rows, per-rule "top rules" counts over a period (only per-job `by_rule`). The mockup numbers are fake.
- Hover-only chart detail is poor on touch.

## Open questions

- Is a live feed wanted, and is polling every few seconds acceptable versus SSE?
- Dark only, or also a light theme?
- How much history does the job store keep? That caps the throughput chart range.
- Should rules stay read-only here with "Edit YAML", or become form-editable?
