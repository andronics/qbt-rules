"""The JSON API's response bodies, for the OpenAPI schema (docs/openapi.json).

The routes build their bodies as dicts and send them with CompatJSONResponse, byte for byte
what the Flask API sent; these models describe those bodies. A field that is sometimes
absent (``config_problems``) is optional here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

JobStatusName = Literal["pending", "processing", "completed", "failed", "cancelled"]


class ErrorBody(BaseModel):
    """Every error: a short status name and a sentence saying what went wrong."""

    error: str = Field(examples=["Unauthorized"])
    message: str = Field(examples=["Invalid or missing API key"])


class Job(BaseModel):
    job_id: str
    context: str | None
    hash: str | None
    dry_run: bool
    status: JobStatusName
    created_at: datetime | None = Field(description="ISO 8601, UTC")
    started_at: datetime | None
    completed_at: datetime | None
    result: dict[str, Any] | None = Field(
        description="A completed job's counters: torrents_processed, rules_matched, "
        "actions_executed, ... and by_rule"
    )
    error: str | None = Field(
        description="Why a failed job failed: one line naming the exception (the traceback "
        "is in the server log)"
    )


class JobList(BaseModel):
    total: int = Field(description="Jobs matching the filters, before limit and offset")
    limit: int = Field(description="The limit applied (at most 100)")
    offset: int
    jobs: list[Job]


class CancelledJob(BaseModel):
    job_id: str
    status: Literal["cancelled"]
    message: str


class QueueHealth(BaseModel):
    backend: str
    pending_jobs: int
    processing_jobs: int


class WorkerStatus(BaseModel):
    status: Literal["running", "stopped"]
    last_job_completed: datetime | None


class Health(BaseModel):
    status: Literal["healthy"]
    version: str
    queue: QueueHealth
    worker: WorkerStatus
    timestamp: datetime
    config_problems: list[str] | None = Field(
        None,
        description="Settings the server started without (no API key); absent when none",
    )


class Unhealthy(BaseModel):
    status: Literal["unhealthy"]
    errors: list[str]
    timestamp: datetime


class JobCounts(BaseModel):
    total: int
    pending: int
    processing: int
    completed: int
    failed: int
    cancelled: int


class Performance(BaseModel):
    average_execution_time: str | None = Field(examples=["1.24s"])


class QueueDepth(BaseModel):
    backend: str
    depth: int


class Stats(BaseModel):
    jobs: JobCounts
    performance: Performance
    queue: QueueDepth
    worker: WorkerStatus
    timestamp: datetime


class Version(BaseModel):
    version: str
    api_version: str
    python_version: str


class Probe(BaseModel):
    status: str


class Issue(BaseModel):
    severity: Literal["error", "warning", "info"]
    message: str
    path: str
    line: int | None
    column: int | None
    end_line: int | None
    end_column: int | None


class Validation(BaseModel):
    valid: bool
    issues: list[Issue]
    counts: dict[str, int] = Field(description="Issues per severity")
    summary: dict[str, Any] = Field(description="The rules, refs and contexts found")


class RulesFile(BaseModel):
    content: str
    etag: str
    modified_at: datetime | None = Field(description="None when rules.yml doesn't exist yet")
    size: int


class RulesSource(RulesFile):
    path: str
    editable: bool
    readonly_reason: str | None


class SavedRules(BaseModel):
    saved: bool = Field(description="False when the content was unchanged")
    etag: str
    modified_at: datetime | None
    size: int
    validation: Validation


class Conflict(ErrorBody):
    current: RulesFile


class Invalid(ErrorBody):
    validation: Validation


class HistoryEntry(BaseModel):
    id: str
    saved_at: datetime
    size: int


class History(BaseModel):
    versions: list[HistoryEntry]


class HistoryVersion(BaseModel):
    id: str
    content: str


class Catalog(BaseModel):
    """The rules vocabulary (schema.catalog()), plus the contexts the schedule fires."""

    top_level_keys: dict[str, Any]
    rule_keys: dict[str, Any]
    condition_groups: list[str]
    fields: dict[str, Any]
    operators: dict[str, Any]
    actions: dict[str, Any]
    schedule_contexts: list[str]


class ConfigSource(BaseModel):
    content: str
    redacted: list[str] = Field(description="The dotted keys whose values are masked")
    issues: list[Issue]
    path: str


class RulesContent(BaseModel):
    """The body of POST /api/rules/validate and POST /api/rules/import."""

    content: str = Field(description="The whole rules.yml")
    etag: str | None = Field(None, description="Import only: the ETag, if not sent as If-Match")


class DailyStats(BaseModel):
    from_: str = Field(alias="from", description="First day, a UTC date")
    to: str = Field(description="Last day, a UTC date")
    by: Literal["day", "context", "rule"]
    context: str | None = Field(description="The context the rows are narrowed to, if any")
    rows: list[dict[str, Any]] = Field(
        description="by=day or context: jobs, failures, run_seconds, torrents_processed, "
        "actions_executed, actions_skipped; by=rule: rule, matched, actions_executed, "
        "actions_skipped, errors"
    )


class ContextEntry(BaseModel):
    name: str
    source: list[Literal["rule", "schedule"]] = Field(
        description="What refers to it: a rule's context, a schedule entry's, or both"
    )


class Contexts(BaseModel):
    contexts: list[ContextEntry]


class RuleView(BaseModel):
    id: str
    position: int
    enabled: bool
    raw: dict[str, Any] = Field(description="As stored, $refs and ${vars} unexpanded")
    resolved: dict[str, Any] | None = Field(
        description="With refs and vars expanded; null on error"
    )
    resolve_error: str | None


class RuleList(BaseModel):
    revision: int = Field(description="The ruleset revision (also the ETag header)")
    rules: list[RuleView]


class RuleOne(BaseModel):
    revision: int
    rule: RuleView


class RefView(BaseModel):
    kind: str
    name: str
    raw: Any
    resolved: Any | None = Field(description="Refs and vars expanded; null on error")
    resolve_error: str | None


class RefList(BaseModel):
    revision: int
    refs: list[RefView]


class RefOne(BaseModel):
    revision: int
    ref: RefView


class RefAnalysis(BaseModel):
    revision: int
    where_used: dict[str, dict[str, list[str]]]
    undefined: list[dict[str, Any]]
    unused: list[str]
    inline_copies: list[dict[str, Any]]
    repeated_blocks: list[dict[str, Any]]
    order_check: list[dict[str, Any]]


RoleName = Literal["viewer", "operator", "editor", "admin"]


class Me(BaseModel):
    """Who is asking (record 0011): the shell shows it and hides what the role can't do."""

    sub: str = Field(description="The provider's subject, or `api-key`")
    name: str
    role: RoleName
    via: Literal["oidc", "key", "api-key"] = Field(
        description="An OIDC sign-in, a key-form sign-in, or the API key on the request"
    )
    csrf: str | None = Field(description="The session's token for X-CSRF-Token; null for a key")


class AuditEntry(BaseModel):
    id: int
    created_at: datetime
    actor: str = Field(description="The OIDC `sub`, or `api-key:<via>`, or `anonymous`")
    action: str = Field(
        examples=["auth.login"],
        description="auth.login, auth.login_failed, auth.login_denied, auth.logout, "
        "auth.denied, http.write, a ruleset write's (rules.import, rules.create, "
        "refs.rename, ...), or a command's (backup.restore, ...)",
    )
    target: str | None = Field(examples=["POST /api/execute"])
    detail: dict[str, Any] | None = Field(description="The role, the status, the reason")


class AuditList(BaseModel):
    total: int
    limit: int
    offset: int
    entries: list[AuditEntry]


# -- the Studio's writes (api_edit.py) ------------------------------------------------------------


class RuleCreate(BaseModel):
    rule: dict[str, Any] = Field(description="The rule as stored: `id` and its other keys")
    position: int | None = Field(None, ge=0, description="Where it goes; default the end")


class RuleReplace(BaseModel):
    rule: dict[str, Any] = Field(description="The whole rule; its `id`, if given, the path's")


class Reorder(BaseModel):
    order: list[str] = Field(description="Every rule id, once each, in the new order")


class RefCreate(BaseModel):
    kind: str = Field(description="conditions, actions, vars or meta")
    name: str
    body: Any = Field(description="The block, the var's value, or meta's mapping")


class RefReplace(BaseModel):
    body: Any


class RefRename(BaseModel):
    name: str = Field(description="The new name")


class Extract(BaseModel):
    rule: str = Field(description="The rule the block is in")
    path: str = Field(
        examples=["conditions.all[0]", "actions[1:3]"],
        description="Where, as GET /api/analysis/refs gives it: `conditions` or `actions`, "
        "then `.key` and `[i]` steps; an action run ends `[from:to]`",
    )
    name: str = Field(description="The new ref's name, in the kind the path starts with")
    replace_copies: bool = Field(False, description="Also replace every identical block")
    dry_run: bool = Field(False, description="Preview only: no If-Match needed")


class Inline(BaseModel):
    kind: Literal["conditions", "actions"]
    name: str
    keep: bool = Field(False, description="Keep the ref (default: remove it)")
    dry_run: bool = Field(False, description="Preview only: no If-Match needed")


class Written(BaseModel):
    revision: int = Field(description="The new revision (also the ETag); unchanged if no change")
    changed: bool = Field(description="False when the write changed nothing: no new revision")


class RuleWritten(Written):
    rule: RuleView


class RuleDeleted(Written):
    deleted: str


class Reordered(Written):
    order: list[str]


class RefWritten(Written):
    ref: RefView


class RefDeleted(Written):
    deleted: str = Field(examples=["conditions.seeded"])


class Change(BaseModel):
    rule: str
    before: dict[str, Any]
    after: dict[str, Any]


class Renamed(Written):
    ref: RefView
    changed_rules: list[str]
    changed_refs: list[str] = Field(description="Other refs rewritten, as `kind.name`")


class RefBody(BaseModel):
    kind: str
    name: str
    body: Any


class Refactored(Written):
    dry_run: bool
    ref: RefBody = Field(description="The ref extracted, or inlined")
    changes: list[Change] = Field(description="Each rule the refactor changes")
    changed_refs: list[str]


class Stale(ErrorBody):
    revision: int = Field(description="The current revision: read it again from there")


class RevisionEntry(BaseModel):
    revision: int
    created_at: datetime
    actor: str
    source: str = Field(examples=["import", "api", "restore", "cli"])


class RevisionList(BaseModel):
    total: int
    limit: int = Field(description="The limit applied (at most 200)")
    offset: int
    revisions: list[RevisionEntry]


class RevisionOne(RevisionEntry):
    previous: int = Field(description="The revision before it; 0 for the first")
    ruleset: dict[str, Any] = Field(description="Its snapshot, as GET /api/rules/export parses")
    content: str = Field(description="Its YAML: the text it was imported from, else its export")
    diff: str = Field(description="Unified diff of the exports, from `previous` to this one")


class Imported(SavedRules):
    revision: int | None = Field(description="The revision; null for a rules.yml file")
