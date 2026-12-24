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
    """The body of POST /api/rules/validate and PUT /api/rules/source."""

    content: str = Field(description="The whole rules.yml")
    etag: str | None = Field(None, description="PUT only: the ETag, if not sent as If-Match")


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
        "auth.denied, http.write, or a command's (backup.restore, ...)",
    )
    target: str | None = Field(examples=["POST /api/execute"])
    detail: dict[str, Any] | None = Field(description="The role, the status, the reason")


class AuditList(BaseModel):
    total: int
    limit: int
    offset: int
    entries: list[AuditEntry]


class BackupArchiveSummary(BaseModel):
    created: str = Field(description="When the archive was made (ISO 8601)")
    app_version: str | None
    schema_version: int
    counts: dict[str, int] = Field(description="rules, refs, revisions, settings, audit")


class BackupCounts(BaseModel):
    counts: dict[str, int]


class BackupPreview(BaseModel):
    """What a restore of the uploaded archive would change (record 0012); nothing changed."""

    sha256: str = Field(description="The archive's sha256: send it as `confirm` to restore it")
    scope: Literal["rules", "all"]
    archive: BackupArchiveSummary
    current: BackupCounts
    diff: dict[str, Any] = Field(
        description="`rules`, `refs`, `other`: each `added`, `removed`, `changed` (ids or "
        "`kind.name`); `rules.reordered`"
    )
    warnings: list[str]


class BackupRestored(BaseModel):
    restored: Literal[True]
    scope: Literal["rules", "all"]
    sha256: str
    revision: int = Field(description="The revision the restore added")
    pre_restore: str = Field(description="The pre-restore archive's name, in backup.path")
    tables: list[str] = Field(description="The tables replaced")


SettingSource = Literal["default", "stored", "file", "env", "_FILE"]


class SettingView(BaseModel):
    """One setting (record 0011). A secret's `value` and `default` are always null: `set` says
    whether it has one."""

    key: str = Field(examples=["logging.level"])
    type: Literal["str", "int", "bool", "list"]
    secret: bool
    default: Any | None
    value: Any | None = Field(
        description="What the next start uses; a live setting (`restart` false) runs with it now"
    )
    set: bool = Field(description="Given anywhere but its default")
    source: SettingSource
    locked: bool = Field(
        description="Not writable here: set by a variable (`locked_by`), or never storable"
    )
    locked_by: str | None = Field(
        examples=["QBT_RULES_LOGGING_LEVEL"], description="The variable that sets it, if one does"
    )
    storable: bool = Field(
        description="May be stored in the state database; false: the environment and the "
        "config file only (bootstrap and sign-in settings, every secret)"
    )
    restart: bool = Field(description="Read at start only: a change applies at the next start")
    description: str
    check: dict[str, Any] | None = Field(
        examples=[{"name": "one_of", "choices": ["DEBUG", "INFO", "WARNING", "ERROR"]}],
        description="What the value must be: `name` (port, positive, non_negative, one_of, "
        "cron, duration, decimal, one_process) with `min`, `max` or `choices`",
    )


class SettingList(BaseModel):
    settings: list[SettingView]
    warnings: list[str] = Field(
        description="Stored rows not used (a value that fails its check, a key that is never "
        "stored), each naming its key: DELETE removes one"
    )


class SettingChange(BaseModel):
    setting: SettingView
    applied: Literal["now", "restart"] = Field(
        description="`now`: the running server uses it; `restart`: from the next start"
    )
