# 0008: The web UI rewrite (the Studio), from proposal 0009

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: discuss proposal 0009 and plan its implementation)

## Context

The dashboard is read-mostly: server-rendered Jinja pages and one Ace-based YAML editor. Proposal
[0009 Refs Library](../proposals/0009-refs-library.md) (a mockup, nothing approved) was chosen as the
direction: Rules and Refs scopes, a year heatmap, a tag-sentence rule builder, `$ref` chips, and extract,
inline, rename and delete of refs. Rules move to a database (0009 record) and sign-in to OIDC with roles
(0010 record), so editing becomes structured, not text. Lanes, shadowing and dry-run preview (proposal 0008)
and movable stat widgets are out of scope. Constraints: relative URLs only (sub-path proxy), vendored
assets, no telemetry, untrusted text through `textContent`, light and dark.

## Decision

1. **Shell:** one Jinja `studio.html` (auth, CSRF, version, URLs) plus vanilla ES modules in
   `static/studio/` (model, builder, refactor, views); hash routes; no build step, no framework, no chart
   library (inline SVG and CSS). Ace stays only as a YAML view for export and paste-import.
2. **Screens:** Rules and Refs scopes under one year heatmap; rule page; ref page (where used, "editing
   affects N rules"); day sheet; Ctrl-K palette; Jobs (kept, with the 0007 start form); **Settings**
   (VS Code style, record 0009) and **Backup** (admin). A role hides what it cannot do; the server enforces.
3. **Edits are structured API calls** (not YAML text): create, update, delete, reorder, rename, extract,
   inline for rules and refs, each one transaction with `If-Match: <revision>`, validated by
   `rules_validation.py` before commit. No ruamel.yaml.
4. **Server-side analysis** beside `rules_validation.py`: ref usage, unused refs, inline copies, repeated
   blocks, order check (0009's mock did these in the browser). The browser keeps only live builder checks.
5. **Stats:** read through session-readable endpoints (daily rollup, contexts with source) from record 0009;
   per-ref volume derived from rule matches (a per-ref engine counter is not built).
6. **Tests:** unit tests per route; a browser suite (Playwright, dev dependency only) for drag and keyboard
   reorder, the builder and the settings search.
7. New HTTP routes get HTTP-API-Reference entries (regenerate); the exact list is in each implementing PR.

## Alternatives considered

- **Keep Jinja pages with sprinkles.** Rejected: the builder, heatmap and refactor flows are interactive.
- **SPA framework plus bundler.** Rejected for now: adds Node to CI, Docker and the template-owned checks.
- **Patch YAML text in the browser (0009 as drawn).** Lost to the database move.

## Consequences

Easier: the blast radius of a ref is visible; edits are reviewable and undoable. Harder: a large front end to
test and keep accessible (drag, combobox, dialogs). The 1064-line `editor.js` is retired in the last phase.
Rollback: the old pages stay until the Studio covers them. Wiki: Dashboard, Architecture-Internals,
Testing-Guide, HTTP-API-Reference, Security.

## Open questions

- Playwright as a dev dependency and a CI job (template-owned `scripts/`): recommend yes, in its own PR.
- Per-ref engine counter instead of derived volume: recommend no until a user needs exact numbers.
- Require `refs.meta` description for refs used by 3+ rules: recommend a warning, not an error.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-23 | Approved by the user. Playwright (open question) is now record 0014. The HTTP routes are specified in record 0011. |
| 2026-12-24 | Open questions settled by the user: no per-ref usage counter (volume stays derived); no required `refs.meta` for refs shared by three or more rules. |
