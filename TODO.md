# TODO

Short-lived working list. Bugs and features with discussion belong in GitHub issues; this file is for what
the team (and its AI assistants) should know at a glance. The postmortems that were in `BUGS.md` and the
v0.4.0 architecture notes that were in `PLAN.md` are in the git history.

## Open

- [ ] Redis queue depth counts only the pending list, so a status change that bypasses dequeue or
  cancel makes the depth disagree with the status counts (#28 item 7; #28 is closed, so this wants
  its own issue).
- [ ] Annotate the legacy tests for strict mypy and empty the override in pyproject.toml (#35)

- **Idea (not a decision): qbt-rules as a live log and archive of qBittorrent, rules being one component.**
  Raised by the user 2026-12-20, outside the UI proposals. Record each torrent qBittorrent sees (events, state
  changes, rule matches and actions) as a live log, and catalogue what is needed to regenerate a torrent
  (info-hash, name, trackers, size, file list, tags and category, source), like a wayback machine, so good
  torrents can be found and replayed or re-added later. Modelling more than one qBittorrent instance was
  also mentioned (the instance-scoped overrides item under "Decided against" is related: read it first).
  Open: what exactly is kept (metadata only vs the .torrent file), storage and retention, privacy of
  private-tracker passkeys in announce URLs, legal exposure, how it relates to the job queue. Needs a design
  record before any code; the year heatmap and stats in the UI proposals would read from the same history.

- **Kubernetes-style `kind:`/`metadata:`/`spec:` envelope for rules.yml
  resources** — deferred, not decided against. Rationale for waiting: k8s's
  `kind` earns its keep by routing polymorphic resources through one
  API/validation pipeline, and its `spec`/`status` split exists to protect
  user-declared state from system-written state. Neither applies yet --
  `rules.yml` has one resource shape (`rules:`) and no `status` subresource
  (job results live in the separate `jobs` table's `by_rule`, not written
  back onto the rule). Revisit when the CRUD API (record 0011) is built: rules and refs are
  rows in the state database now (record 0009), so the question is the JSON shape the API routes on; at that
  point `refs.conditions.<name>`/`refs.actions.<name>` (dict-keyed reusable
  blocks) and `rules:` (list of rule objects) are two structurally
  different resource shapes that a real API needs to route/validate
  differently anyway -- that's when `kind: Rule`/`kind: ConditionBlock`/
  `kind: ActionBlock` stops being cosmetic. Doing it now, with only one
  kind in existence, would just add an indentation level with no new
  capability. Also worth revisiting then: further collapsing config.yml/
  rules.yml toward reusable, addressable elements generally (not just this
  one schema shape) once there's a concrete CRUD surface driving the
  requirements, rather than guessing at the shape in advance.

- **Rules editor: superseded.** Structured editing, the database (no ruamel.yaml, no comment round-trip) and
  the new UI are design records 0008, 0009, 0011 (Approved); the `rules.yml` editor and `PUT /api/rules/source`
  go once the Studio replaces them (0011). Items from the old list that still stand, each needing its own
  record when picked up:
  - config.yaml editing: replaced by the Settings screen (0009, 0015); secrets stay env or `_FILE` only.
  - Dry-run an unsaved buffer or a model: needs a job that carries its own rules (proposal 0008's preview).
  - Schema autocomplete beyond keys, fields, operators and actions (ace-linters and a JSON Schema).

- **`start`/`stop` idempotency check on qBittorrent 5.** `engine.py`'s
  `_should_skip_idempotent()` tests for `'paused'` in the torrent's state,
  but qBittorrent 5 reports `stoppedUP`/`stoppedDL`: `start` is always
  skipped as "already running" and `stop` never is.

## Decided against (don't re-propose without reading this first)

- **`priority:` field on rules** — documented in the wiki's Advanced Rules Example,
  never implemented (`engine.py` never reads it; rules run in strict file
  order). Decided not to build it: any `rules.yml` without explicit
  priorities needs a deterministic tie-break, and a subtle bug there
  could silently reorder the security-critical rules to run after
  everything else. Not worth the risk at the current rule count, where
  file order is already sufficient. Revisit only if the ruleset grows
  large enough that physical reordering becomes the actual pain point.
- **Instance-scoped variable overrides** — `resolver.py` fully implements
  per-instance variable overrides, but `config_loader.py` hardcodes
  `instance_id=None`, so it's unreachable. Would matter for running one
  shared ruleset across multiple qBittorrent instances. Decided not to
  wire it up: the rest of the app (single `QBittorrentAPI` client, job
  queue schema, webhook routes, every `AutoRun` hook URL) is built around
  exactly one instance per server process — real support means threading
  an `&instance=` dimension through jobs/webhooks/CLI, with no way to test
  it without an actual second qBittorrent instance. Pure speculative
  infrastructure until a second instance actually exists.
- **Keys beside a `$ref`: a warning only, an implicit merge, or only
  documenting it** — rejected by design record 0006 (keys beside a `$ref`
  are an error). A warning alone leaves the rule running with the wider
  match, which is what was missed when a deletion rule removed every new
  public torrent. Merging the keys with the referenced block as an implicit
  `all` silently changes what existing rules match and adds a meaning
  invisible in the file (and not shared by action refs or vars); the
  explicit form, separate items of an `all:` list, already works.
  Documenting it alone doesn't stop a file that loads cleanly from
  deleting the wrong torrents.
