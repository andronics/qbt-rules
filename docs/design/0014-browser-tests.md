# 0014: A browser test suite for the Studio

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-23
Authors: the builder (brief: design records the implementation of 0008-0010 needs)

## Context

Record 0008 puts logic in browser modules (builder, drag and keyboard reorder, settings search, roles hiding
controls). Unit tests of the Python side cannot catch a broken interaction, and the stack requires a test
for each behaviour change. `.agents/stack.md`: integration tests are marked and opt-in; CI scripts are
template-owned.

## Decision

1. **Playwright for Python** (`playwright` 1.66.1, Apache-2.0, verified on PyPI) with `pytest-playwright`
   as **dev dependencies** only; browsers (Chromium only) installed by `playwright install chromium`,
   never in the runtime image.
2. **Marker `browser`**, opt-in like `integration`: `RUN_BROWSER=1 uv run pytest -m browser --no-cov`; skipped
   by default so `uv run pytest` and the coverage floor are unaffected.
3. The tests start the real app against a temporary state database and a fake qBittorrent client (no
   network), sign in with the key form and, for roles, with a stub OIDC provider served locally.
4. Scope: reorder by drag and keyboard, the sentence builder, extract/inline/rename flows, settings search
   and locked/modified states, role gating, the unsaved and conflict dialogs, a sub-path run (`/qbt/`).
5. **CI:** a separate job is needed. `.github/workflows/` is template-owned, so it is requested from the
   template by issue (AGENTS.md "Never"), not edited here; until then the suite runs locally and the PR notes it.

## Alternatives considered

- **Selenium:** heavier, slower. **Cypress or Node tools:** put Node in CI and Docker. **No browser tests,
  jsdom only:** cannot test drag, focus or layout. All lost.

## Consequences

A slower, opt-in suite and a Chromium download for those who run it; flaky-test risk managed by role-based
locators and no timing sleeps. Wiki: Testing-Guide, Contributing.

## Open questions

- Does the template accept a browser CI job? Recommend filing the issue in the first UI PR.
- Visual regression screenshots: recommend no.

## Change log

| Date | Change |
|---|---|
| 2026-12-23 | Proposed |
| 2026-12-24 | Approved by the user. |
