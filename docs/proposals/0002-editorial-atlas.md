# 0002 Editorial Atlas

Mockup: [0002-editorial-atlas.html](0002-editorial-atlas.html) (open in a browser; self-contained, no network; fake data).

## Concept

A light, airy, magazine-like dashboard. Big serif numerals say what happened ("131 jobs
completed in the last 24 hours"), a warm off-white page carries soft pastel gradients, and
everything sits in rounded bento cards under a plain top navigation. Rules are read as
sentences, not tables. One Cmd/Ctrl-K palette is the fast path for everything. A dark theme
is one click away (also follows the system setting).

## What it prioritises

- Readability and calm over density: one clear headline per page, few controls visible.
- Plain language: a rule reads "When a torrent is added, if it comes from X, tag it private."
- Keyboard speed: the palette jumps to pages, starts jobs (or dry runs) and finds rules and jobs.
- Graphics that answer a question, not decoration.

## Pages covered

- **Overview:** hero count with a 24 h scrub chart; Health rings; four status tiles with
  sparklines; stacked bars for 14 days; top rules; six-month heatmap; latest jobs.
- **Jobs:** status chips with counts, id/context filter, cards grouped by day, slide-over detail
  (timeline, result, error with expandable trace, run again, copy id), start-a-job dialog.
- **Rules:** sentence cards with enable switches, expandable condition tree (ALL/ANY/NONE gates,
  field/op/value leaves), actions, filters, and a YAML editor tab with live validation.
- Login is not mocked (one centred card on the same background).

## Interaction ideas

- Palette (Cmd/Ctrl-K or `/`): "dry run on_added" starts a dry run; "tag" opens that rule.
- Heatmap: arrow keys move day by day, Enter opens that day in Jobs; toggle Jobs / Failures.
- Hover a condition in the tree and its words light up in the sentence.
- Bars and tiles are links into a filtered Jobs view; legend items toggle series.
- A started job animates pending, processing, completed and updates the counts and rings.
- Esc closes any overlay; focus rings, labelled controls and a skip link throughout.

## Graphics approach

Hand-built inline SVG with CSS variables for theme colours and a little vanilla JS for hover
and layout maths; no chart library. Sparklines, concentric rings, rounded stacked bars, an
area chart with a scrubber, a calendar heatmap.

**In the real app:** keep Jinja server rendering. Each chart is a Jinja macro that emits the
SVG from data the route computes (per-day counts need one new query on the jobs table). One
static `ui.js` (palette, theme, slide-over, switches) and one CSS file, served by the existing
static route. Live updates by polling a JSON route. No build step.

**Dependencies:** none for the baseline. Optional: htmx (one vendored file) for filters and
slide-over fragments; plain links work too. Any new dependency needs a design record first.

## Pros

- Most approachable for non-technical users and for sharing screenshots.
- No runtime dependencies, no build; small page weight; works without a CDN.
- Sentences make rules reviewable at a glance; the tree stays one click away.
- Dark and light, reduced motion, keyboard and mobile (380 px) handled.

## Cons and risks

- Sentence generation needs one phrase template per field/operator/action; a new field with
  no template must fall back to the raw `field op value` leaf. Wrong wording could mislead.
- Light, airy cards show fewer jobs per screen than a table; heavy users may find it slow.
- Calendar heatmap and day bars need per-day aggregates; large job tables may need an index
  or a small rollup table.
- Rule enable switches and the YAML tab are mock behaviour: today rules are changed only by saving `rules.yml` (editor, `PUT /api/rules/source`); a switch would need a record.
- Hand-written SVG is more code to maintain than a library and needs its own tests.
- Not provided by the backend today: per-day counts and 24 h/14 day/6 month history, sparklines, Health rings, top-rule counts over a period (only per-job `by_rule`), a live status update, and plain-language rule sentences. The mock YAML shape and the job/rule fields are illustrative, not read from the real schema. Palette "find rule/job" and the day grouping would also need `GET /api/jobs`, which accepts the API key only, not the session.

## Open questions

- Is a sentence form wanted for every rule, or only a preview above the YAML editor?
- How much history does the heatmap cover (30 days, 6 months), and where do counts come from?
- Poll, htmx or server-sent events for live status? Is the 24 h chart worth a new query?
- Cards-by-day or a dense table as the default Jobs view (a toggle is cheap to add)?
- Keep "Start a job" as a dialog plus palette, or palette only?
