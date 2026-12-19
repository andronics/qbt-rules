# 0007: Start a job from the dashboard

<!-- Add a line for this record to the index in docs/design/README.md (CI checks). -->

Status: Proposed
Date: 2026-12-19
Authors: the builder (brief: "Start a job from the qbt-rules web UI")

## Context

A job is started today from the CLI (`qbt-rules execute`), the JSON API (`POST /api/execute`) or the
scheduler. The dashboard only watches: its Dashboard wiki page lists "No job control" under "What It
Doesn't Do". Stephen wants to start a job from the web UI by choosing one of the contexts that are
currently configured.

Contexts are free-form strings (Contexts wiki page): there is no list of names built into the engine. A
context is "configured" where something refers to it: a rule's `context:` (a string or a list) in
`rules.yml`, or an entry of the `schedule`.

`POST /api/execute` already accepts a session plus an `X-CSRF-Token` header, but it takes any string (or
none) as the context, and the dashboard pages are server-rendered with no script on the jobs page.

## Decision

1. **A form on the Jobs page**: a dropdown of the configured contexts and a Start button, posting to a new
   route `POST /jobs` (not in the OpenAPI schema, like the other dashboard routes).
2. **The configured contexts**, read on each request from the running rules config
   (`Services.rules`): the sorted, de-duplicated union of every rule's `context` (string or list items)
   and every schedule entry's `context`. Nothing is hard-coded or cached. A job with no context is not
   offered: it is `qbt-rules execute` without `--context`.
3. **The same code path as the API and the scheduler**: `queue.enqueue(context=...)`. No second way to
   create a job.
4. **Auth**: the dashboard's `require_login` (session, or API key), as every page has. The form carries
   the session's CSRF token as a hidden `csrf_token` field, checked with `sessions.csrf_ok`, as the login
   form does; a wrong or missing token is a 403 and nothing is queued. (There is no cancel action in the
   dashboard to copy: cancel is `DELETE /api/jobs/{id}`, API key only.)
5. **Validation on the server**: a context not in the current list is a 400 and nothing is queued, so a
   crafted POST cannot start a job for a name no rule or schedule uses.
6. **After a start**: a 303 redirect to the new job's detail page.
7. **No contexts configured** (no rules with a context and no schedule, or the app built without a rules
   config): the form is replaced by a note saying so, and a POST is a 400.
8. No new setting, CLI command, JSON endpoint or file format. The dry-run option stays API and CLI only.

## Alternatives considered

- **Script on the page calling `POST /api/execute`.** Would add client script to a server-rendered page
  and cannot validate the context server-side without changing the public API. Lost.
- **Validate inside `POST /api/execute`.** Changes a public API that scripts rely on (free-form contexts
  are documented). Lost.
- **A free-text context field.** Allows typos that start a job no rule matches. Lost: the brief asks for
  a dropdown of configured contexts.
- **Offer every context ever seen in jobs.** Reads job history, which can hold contexts no longer
  configured. Lost.

## Consequences

Easier: a one-click manual run of a known context. Harder: the dashboard is no longer read-only, so its
"No job control" line goes, and anyone with the API key (the only credential) can queue jobs from the
browser, which they could already do through the API. Rollback: revert the change; no data or setting
changes. Wiki pages: Dashboard, Security (one line), HTTP-API-Reference unchanged (not an API route).

## Open questions

- A dry-run checkbox? Recommendation: not now; it is easy to add later and keeps this change small.

## Change log

| Date | Change |
|---|---|
| 2026-12-19 | Proposed |
