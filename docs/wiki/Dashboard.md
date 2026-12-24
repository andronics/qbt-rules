A server-rendered web UI for glancing at what qbt-rules is doing — worker/queue status, job history, and the currently-loaded rules — without needing `qbt-rules jobs list`/`stats` or hitting the JSON API directly, plus an in-browser `rules.yml` editor. It's served on the same port as the API, at the site root.

![qbt-rules dashboard](https://raw.githubusercontent.com/andronics/qbt-rules/main/docs/images/dashboard.png)

### Overview

The dashboard reuses the exact same data the [JSON API](HTTP-API-Reference) already exposes — no separate database, no new query logic. It's server-rendered HTML (FastAPI routes with Jinja2 templates, on the same app as the JSON API), not a JavaScript single-page app: every page is a full HTTP request, there's no client-side framework or build step involved.

| Page | Path | Shows |
|------|------|-------|
| Overview | `/` | Job counts by status, recent activity, rules summary |
| Jobs | `/jobs` | Paginated job list, optionally filtered by `?status=`, with a form to start a job (see [Starting a Job](#starting-a-job)) |
| Job detail | `/jobs/<job_id>` | Full job record — status, timing, result, error |
| Rules | `/rules` | Read-only view of the currently-loaded `rules.yml`, in execution order, with each rule's resolved YAML |
| Rules editor | `/rules/edit` | Edit the rules as YAML in the browser: validates as you type, saves with conflict detection, keeps every earlier revision (see [HTTP API Reference](HTTP-API-Reference#rules-editor-endpoints) and [Saving the rules](#saving-the-rules)) |
| Sign in | `/login` | Sign in with the identity provider (OIDC), or with the API key |

### Authentication

Open any dashboard page without a session and you're redirected to `/login?next=<that page>`. It offers:

- **Sign in with your identity provider**, when OIDC is configured ([Security](Security#sign-in-and-roles), and [Troubleshooting](Troubleshooting#setting-up-sign-in-with-authentik) for authentik): the provider asks who you are, sends you back to `/auth/callback`, and your groups give you a role. A user in no group with a role is told so and not signed in. The session lasts `auth.session_hours` (12).
- **The API key form**, while `auth.key_login` is on (the default): the key once, posted in the request body (never in a URL) with a CSRF token. You get the key's role (`auth.api_key_role`, `admin` by default) for 31 days; changing the API key ends those sessions.

After signing in you land back on the page you asked for: `next` only ever holds a path on this server (a full URL, `//host` or a backslash trick is reduced to a path), so a crafted link can't send you to another site. The header shows who you are and your role, and a **Sign out** button (after an OIDC sign-in it also takes you to the provider's sign-out page). The JSON API accepts the same session, so the dashboard's pages call it directly.

**Roles:** every page needs `viewer`. Starting a job needs `operator` (the form is hidden below it); saving the rules needs `editor`; the editor's `config.yaml` tab needs `admin`. The server refuses what a role can't do whatever the page shows. The roles upgrade changed the session's signing key, so every earlier sign-in ends once.

With no sign-in method left (`auth.key_login: false` and no working OIDC) the page says what to set; with the key form on but no API key configured, it says that instead.

**A one-off link with `?key=`** still works, as a way in (a bookmark, a link from another tool):

```text
http://localhost:5000/jobs?key=YOUR_API_KEY
```

A valid key starts the same session and then redirects to the same URL **without** `key=` (other query parameters are kept), so the key doesn't stay in the address bar, and the page you end up on (and its history entry) doesn't carry it. 0.10.x served the page with the key left in the URL, and its links carried it forward; since 0.11 no dashboard link carries the key. The first request still has the key in its URL, so it can still reach the browser history as a redirected entry, and anything that logs full URLs in front of the server (a reverse proxy) sees it once: prefer the form. The server's own access log replaces every `key=` value with `[REDACTED]`. A wrong key sends you to the login form with an error. A script can send the key as an `X-API-Key` header instead, which signs in and serves the page directly. Both need `auth.key_login` on.

### Behind a Reverse Proxy

Every link, form action, script URL and redirect the dashboard emits is relative to the current page (`../jobs`, `./login?next=...`), never an absolute path. So the dashboard works under a path prefix (for example a proxy or ingress that serves it at `https://example.org/qbt/` and strips `/qbt` before passing requests on) without any setting: the browser resolves each link against wherever it really is. Open the prefix with its trailing slash (`/qbt/`, not `/qbt`). The rules editor's calls to the JSON API are relative too.

Static files (`/static/...`, the editor's script and the vendored Ace editor) need no login. Pages ask for them with `?v=<version>`, so an upgrade never runs a cached old script; they're served with `Cache-Control: no-cache` and an ETag, so a reload revalidates cheaply.

### Starting a Job

The Jobs page has a "Start a job for context" form: pick a context from the list and press Start. The list is read on every page load from the running config: every context named by a rule's `context:` (a string or a list) and by a `schedule` entry, sorted, without duplicates. Nothing is cached, so a rule saved in the editor shows up on the next load. The form queues the job exactly as `POST /api/execute` and the scheduler do, then takes you to the new job's page.

- Starting a job needs the `operator` role; below it the form is replaced by a note, and a crafted post is refused with `403`.
- The form carries your session's CSRF token; a missing or wrong one is refused with `403` and nothing is queued.
- A context that is not in the list right now (a crafted request, or a rule removed while the page was open) is refused with `400`.
- With no context configured, the form is replaced by a note saying so. A job with no context, or a dry run, is still started with the [CLI](CLI-Reference) or the [HTTP API](HTTP-API-Reference).

### Saving the rules

The editor shows the rules as YAML exported from the state database (`/var/lib/qbt-rules/state.db`, see [In-Depth Configuration](In-Depth-Configuration#the-state-database)), and a save replaces them all as one new revision; `rules.yml` on disk is not written or read. Every earlier revision is in the history, the one imported from `rules.yml` with its original text and comments. The engine picks the new rules up on its next job, with no restart. Comments you type are kept in that save's revision, but the editor next shows the export, without them, and a save that changes only comments or formatting stores nothing ("unchanged"): put notes in a rule's `meta.description`.

A save goes to `POST /api/rules/import` (it went to `PUT /api/rules/source`, now removed). The editor shows the schedule in the text, so a save keeps it as written. Deleting the whole `schedule:` block no longer clears it: a text without the key leaves the schedule as it is. Write `schedule: []` to clear it.

The editor opens read-only, with a banner saying why, when:

- `server.editor_enabled` is `false`;
- the state database, or the state directory before it exists, can't be written by the server's user.

It still validates as you type in every case. A save of a file with errors is refused (`422`), so a `rules.yml` that `qbt-rules validate` rejects (such as 0.10.1's ignored `keep_files` on `delete_torrent`) has to be fixed before the first save.

### Rules View Availability

The rules pages need the running rules config, which `qbt-rules serve` always provides, so this only matters if you build the app yourself (`api.create_app` with `Services(rules=None)`). Without it, the rules page and the editor say so rather than erroring.

### What It Doesn't Do

This is intentionally minimal:

- **No job cancelling.** You can start a job from the UI, but not cancel one — use the [HTTP API](HTTP-API-Reference) or CLI client (`qbt-rules jobs cancel`, `qbt-rules execute`) for that. Saving rules from the editor can be turned off with `server.editor_enabled: false`.
- **No auto-refresh.** Reload the page to see new data; there's no polling/websocket layer.
- **No historical charts/graphs.** Job counts are current totals, not a time series.

### See Also

- [HTTP API Reference](HTTP-API-Reference) — the JSON endpoints the dashboard's data comes from
- [Architecture Internals](Architecture-Internals) — how `web.py` fits into the overall process model
- [Security](Security) — sign-in, roles, API key management and network exposure guidance
