# 0015: Replace interpose with the settings and secret libraries

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Approved
Date: 2026-12-24
Authors: the builder (brief: remove all interpose dependencies and use andronics/settings)

## Context

`config.py` runs on interpose (records 0001, 0005): `interpose.settings` for the settings, `interpose.secret`
for `Secret`/`MASK`, `interpose.metrics` for the Prometheus registry (record 0004). interpose is pinned by git
tag (`pyproject.toml`, template-python decision 0003). Its settings and secrets have moved to their own
repositories, [andronics/settings](https://github.com/andronics/settings) (v1.0.0) and
[andronics/secret](https://github.com/andronics/secret) (1.0.0), and interpose is to freeze them
(metalayerlab/interpose#70). `settings` has no metrics and, as read from its API reference, **resolves a
`Layer` passed as `layers=`**, which is the hook record 0009 needs for the database settings layer.

## Decision

1. **Dependencies:** remove `interpose`; add `settings` and `secret`, each pinned by git tag
   (`settings @ git+https://github.com/andronics/settings@v1.0.0`, `secret` likewise at its release tag), as
   interpose is today. Both are the maintainer's own, public, Unlicense. `Dockerfile` already installs git for
   this; `dependabot.yml`'s git-pin ignore entry covers the new names (template-owned: a template issue if it
   needs changing).
2. **`config.py`:** the `SETTINGS` declarations become `settings.Setting`, bound by `settings.Settings`
   (prefix `QBT_RULES_`, default path, `extra_env` for the variables the app reads itself). `Secret` and
   `MASK` come from `secret`. Lookup order, `_FILE`, aliases (the deprecated `server.*` spellings), warnings and
   `ConfigError` messages keep their text where the library allows; any difference is listed in the PR and in
   Upgrading. Settings stay declared once; `gen-wiki.py` reads the new declarations.
3. **The database layer (record 0009)** is a `settings.Layer` built from the `settings` table and passed with
   the file via `layers=`, so the precedence stays `_FILE` > env > database > `config.yaml` > default and the
   "wrapper after interpose" decision becomes "a Layer". No fork, no wrapper around resolution.
4. **Metrics (record 0004):** `settings` has no metrics, so `interpose.metrics` is replaced by a small
   in-repo implementation in `metrics.py`: counters, gauges, histograms with fixed label sets, one lock, the
   Prometheus text exposition format, the same metric names and labels as 0.10.x and 0.11. No
   `prometheus_client` (the reasons in 0004 stand: no multiprocess mode, no new dependency).
5. **Schedule:** record 0009 moves `schedule` into the database. The interpose list section with indexed
   variables (`QBT_RULES_SCHEDULE_<n>_CRON`, record 0005) has no equivalent needed after that: they are
   imported once with the rest of the file on first start and then ignored with a warning naming the
   database. This amends 0005 and changes how a container sets its schedule: stated in Upgrading.
6. **Order of work:** (a) metrics replacement and the settings and secret swap in one PR with no behaviour
   change (golden tests, `tests/unit/test_config.py`, `test_metrics.py` pass unchanged where the text allows);
   (b) the database settings layer and `vars`/`schedule` tables (phase 4); phase 5 (OIDC) adds `oidc.*` and
   `auth.*` on whichever library is current when it merges and is rebased over (a).

## Alternatives considered

- **Keep interpose, add settings beside it:** two engines, rejected.
- **`prometheus_client`:** a dependency 0004 already refused. Lost again.
- **Wrap interpose's metrics only (keep interpose for metrics):** the user asked to remove all interpose.
- **Wait for interpose to freeze first:** the split is the reason to move; waiting only adds drift.

## Consequences

Easier: one maintained settings engine with a documented `Layer` hook, no interpose pin. Harder: a one-time
migration of `config.py` (about 780 lines) and `metrics.py` (about 250), a hand-written metrics module to keep
correct and tested, and a possible text difference in config errors and warnings. Rollback: revert the PR; no
data changes. The schedule-from-env change (item 5) breaks only users who set `QBT_RULES_SCHEDULE_*` after the
state database exists, with a warning. Supersedes in part 0001, 0004, 0005 (their wording about interpose);
`Status` of those records is unchanged. Wiki: In-Depth-Configuration, Architecture-Internals, Metrics,
Upgrading, Release-Process, Contributing.

## Open questions

- Does `settings` v1.0.0 read an indexed list section (`..._0_CRON`)? If it does, keep 0005's env form for
  a deprecation period instead of ignoring it. Recommend: confirm in the PR, keep it if free.
- `settings` has no float settings, as interpose had none; the existing text-written floats stay as they are.
- The `secret` release tag to pin: read from its releases in the PR.
- Template: does template-python still assume interpose (decision 0003, `dependabot.yml`, the Dockerfile
  comment)? File an issue if so; do not edit template-owned files.

## Change log

| Date | Change |
|---|---|
| 2026-12-24 | Proposed |
| 2026-12-24 | Approved by the user. |
| 2026-12-24 | Correction (PR 120): the existing `dependabot.yml` ignore entry names `interpose` only, so it does not cover `settings` or `secret` (PyPI has an unrelated package named `secret`). Template issue andronics/template-python#105; until it is fixed, Dependabot PRs for those two names are closed. |
