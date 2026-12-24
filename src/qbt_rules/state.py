"""
The state database (record 0009): the ruleset in SQLite, with its revisions

One file (setting ``state.path``, by default ``state.db`` in the state directory), separate from
the job queue's. Its schema is versioned (SQLite's ``user_version``) and migrated forward when
it is opened; a database with a newer schema than this code knows is refused and left as it is,
so an older image never writes to a newer install.

The ruleset is stored as rows (``rules``, ``refs``, ``vars``, ``schedule``, ``ruleset_extra``)
and assembled back into the same dict rules.yml gives (``refs.vars``, and the top-level
``schedule`` that config.yaml held before), so ``rules_validation.check_rules_structure`` and
``RuleResolver`` work on it unchanged. Every write replaces the whole ruleset in one transaction
and adds a revision (a full snapshot, who, when, from where); the revision number is the ETag,
and the config loader's hot reload compares it per job.

rules.yml becomes import and export only. ``open_state`` imports it once, on a start with an
empty database and the file present, and never reads it again; the file is left untouched.
config.yaml's ``schedule`` is imported the same way, once per database (an audit entry says it
was), into the ruleset the database holds.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from qbt_rules.rules_validation import check_rules_structure, validate_rules_text

logger = logging.getLogger(__name__)

# The marker left beside rules.yml after an import (never the file itself): a later start
# with an empty database and the file still present knows it imported it before, and warns.
IMPORTED_SUFFIX = ".imported"

# Each entry migrates the schema from its index to index + 1, in one transaction: a tuple of
# statements, run one by one (never split on ";", which a trigger or a string may hold)
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE rules (
            id TEXT PRIMARY KEY,
            position INTEGER NOT NULL UNIQUE,
            enabled INTEGER,
            body TEXT NOT NULL,
            notes TEXT
        )""",
        """CREATE TABLE refs (
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            body TEXT NOT NULL,
            meta TEXT,
            PRIMARY KEY (kind, name)
        )""",
        """CREATE TABLE ruleset_extra (
            key TEXT PRIMARY KEY,
            body TEXT NOT NULL
        )""",
        """CREATE TABLE ruleset_revisions (
            revision INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            source TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            original_text TEXT
        )""",
    ),
    # The daily rollup (record 0009, point 2): kept past the queue's cleanup_after, since the
    # state database is not the queue. context '' is a job with none. Days are UTC dates.
    (
        """CREATE TABLE daily_rollup (
            day TEXT NOT NULL,
            context TEXT NOT NULL,
            jobs INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0,
            run_seconds REAL NOT NULL DEFAULT 0,
            torrents_processed INTEGER NOT NULL DEFAULT 0,
            actions_executed INTEGER NOT NULL DEFAULT 0,
            actions_skipped INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, context)
        )""",
        """CREATE TABLE daily_rule_rollup (
            day TEXT NOT NULL,
            rule TEXT NOT NULL,
            context TEXT NOT NULL,
            matched INTEGER NOT NULL DEFAULT 0,
            actions_executed INTEGER NOT NULL DEFAULT 0,
            actions_skipped INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (day, rule, context)
        )""",
    ),
    # 3: the audit log (records 0009 and 0012): who did what, when; a restore writes one
    (
        """CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT,
            detail TEXT
        )""",
    ),
    # 4: vars and the schedule (record 0009, point 2), each in its own table. The vars move out
    # of refs, where kind 'vars' held them; the schedule comes from config.yaml (open_state)
    (
        """CREATE TABLE vars (
            name TEXT PRIMARY KEY,
            body TEXT NOT NULL
        )""",
        """CREATE TABLE schedule (
            position INTEGER PRIMARY KEY,
            cron TEXT NOT NULL,
            context TEXT NOT NULL
        )""",
        "INSERT INTO vars (name, body) SELECT name, body FROM refs WHERE kind = 'vars' "
        "ORDER BY rowid",
        "DELETE FROM refs WHERE kind = 'vars'",
    ),
    # 5: stored settings (record 0009, point 5): a setting's value as JSON, by its dotted key.
    # Only what config.STORABLE names is written, never a secret; the audit log says who and when
    (
        """CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ),
)
# A backup's schema is checked against these statements, as written, for its version: change
# a past entry and every older archive is refused. Add a new entry instead.
SCHEMA_VERSION = len(MIGRATIONS)
# The schema step that added the vars and schedule tables
VARS_SCHEDULE_VERSION = 4
# The schema step that added the settings table
SETTINGS_VERSION = 5
# The audit action that records config.yaml's schedule was imported, so it is imported once
SCHEDULE_IMPORT_ACTION = "import.schedule"

# The top-level keys rules.yml may hold besides rules and refs, in the order they're exported
_EXTRA_ORDER = ("version", "instances")


class StateError(Exception):
    """The state database can't be used as asked; the message is one line for the user"""


class StateSchemaError(StateError):
    """The database's schema is newer than this version of qbt-rules knows"""


class RulesImportError(StateError):
    """A ruleset that would not load: nothing was written"""


class RevisionConflictError(StateError):
    """The ruleset changed since the revision the caller read"""

    def __init__(self, current: int):
        super().__init__(f"the rules changed since that revision (now revision {current})")
        self.current = current


def _string_keys(value: Any, where: str) -> None:
    """Refuse a mapping key JSON would quietly turn into a string (1, YAML 1.1's on/yes/no)"""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RulesImportError(
                    f"{where} has the key {key!r}, which is not a string: the database would "
                    f"store it as {json.dumps(key)!r}; quote it"
                )
            _string_keys(item, f"{where}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _string_keys(item, f"{where}[{i}]")


def _json(value: Any, where: str) -> str:
    _string_keys(value, where)
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except TypeError as e:
        hint = ""
        if "date" in str(e) or "time" in str(e):
            hint = ": YAML reads an unquoted date or time as one; quote it"
        raise RulesImportError(
            f"{where} holds a value the database can't store ({e}){hint}"
        ) from None
    except ValueError as e:
        raise RulesImportError(f"{where} holds a value the database can't store ({e})") from None


@dataclass(frozen=True)
class _Rows:
    rules: list[tuple[str, int, int | None, str]]
    refs: list[tuple[str, str, str]]
    vars: list[tuple[str, str]]
    schedule: list[tuple[int, str, str]]
    extras: list[tuple[str, str]]
    snapshot: str


def _rows(raw: dict[str, Any]) -> _Rows:
    """The rows a ruleset is stored as; refused (RulesImportError) before anything is written"""
    problems = check_rules_structure(raw)
    if problems:
        raise RulesImportError(problems[0].message)
    snapshot = _json(raw, "the ruleset")
    refs = raw.get("refs") or {}
    ref_rows = []
    var_rows = []
    for kind, group in refs.items():
        if group is None:
            continue  # an empty group: none defined, as the loader reads it
        if not isinstance(group, dict):
            raise RulesImportError(f"'refs.{kind}' must be a mapping to be stored")
        for name, body in group.items():
            stored = _json(body, f"refs.{kind}.{name}")
            if kind == "vars":
                var_rows.append((str(name), stored))
            else:
                ref_rows.append((str(kind), str(name), stored))
    # check_rules_structure has checked each entry: a {cron, context} of non-empty strings
    schedule_rows = [
        (position, entry["cron"], entry["context"])
        for position, entry in enumerate(raw.get("schedule") or [])
    ]
    rule_rows = []
    for position, rule in enumerate(raw.get("rules") or []):
        enabled = rule.get("enabled")
        # Only a real bool goes in the column; anything else (an empty `enabled:`, which the
        # engine reads as off) stays in the body exactly as written
        column = int(enabled) if isinstance(enabled, bool) else None
        skip = ("id", "enabled") if column is not None else ("id",)
        body = {k: v for k, v in rule.items() if k not in skip}
        rule_rows.append((rule["id"], position, column, _json(body, f"rule '{rule['id']}'")))
    extras = [
        (str(key), _json(value, str(key))) for key, value in raw.items() if key not in _OWN_TABLES
    ]
    return _Rows(rule_rows, ref_rows, var_rows, schedule_rows, extras, snapshot)


def _assemble(
    extras: dict[str, str],
    refs_rows: list[tuple[str, str, str]],
    rule_rows: list[tuple[str, int | None, str]],
    var_rows: list[tuple[str, str]] | None = None,
    schedule_rows: list[tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Rows back into the dict rules.yml gives"""
    raw: dict[str, Any] = {}
    for key in (*_EXTRA_ORDER, *sorted(set(extras) - set(_EXTRA_ORDER))):
        # A `schedule` row there is from before schema 4, when the key was unknown and ignored:
        # it stays ignored, the schedule table is the schedule
        if key in extras and key not in _OWN_TABLES:
            raw[key] = json.loads(extras[key])
    refs: dict[str, dict[str, Any]] = {}
    for name, body in var_rows or ():
        refs.setdefault("vars", {})[name] = json.loads(body)
    for kind, name, body in refs_rows:
        refs.setdefault(kind, {})[name] = json.loads(body)
    if refs:
        raw["refs"] = refs
    rules = []
    for rule_id, enabled, body in rule_rows:
        rule: dict[str, Any] = {"id": rule_id}
        if enabled is not None:
            rule["enabled"] = bool(enabled)
        rule.update(json.loads(body))
        rules.append(rule)
    raw["rules"] = rules
    if schedule_rows:
        raw["schedule"] = [{"cron": cron, "context": context} for _, cron, context in schedule_rows]
    return raw


def normalise(raw: dict[str, Any]) -> dict[str, Any]:
    """The ruleset as storing and loading it would give it back (an empty `refs: {}` dropped,
    and so on), to tell a real change from the same rules written differently"""
    rows = _rows(raw)
    return _assemble(
        dict(rows.extras),
        rows.refs,
        [(rule_id, enabled, body) for rule_id, _, enabled, body in rows.rules],
        rows.vars,
        rows.schedule,
    )


def check_storable(raw: dict[str, Any]) -> None:
    """Raise RulesImportError if the ruleset can't be stored; writes nothing"""
    _rows(raw)


class StateDB:
    """The state database at ``path``; each call opens its own short-lived connection, so the
    worker, scheduler and API threads can share one instance"""

    def __init__(self, path: Path):
        self.path = Path(path)

    @contextlib.contextmanager
    def _connect(self, create: bool = False) -> Iterator[sqlite3.Connection]:
        # isolation_level=None: transactions are explicit (BEGIN IMMEDIATE), so a read-check-
        # write is one transaction and no implicit COMMIT lands half-way through a migration.
        # Only migrate() may create the file: a read of a missing database is an error, not a
        # new empty one (which a later start would take for "never imported").
        mode = "rwc" if create else "rw"
        uri = f"{self.path.resolve().as_uri()}?mode={mode}"
        conn = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
        finally:
            conn.close()

    # -- the schema -----------------------------------------------------------------------------

    def schema_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0])

    def check_schema(self) -> int:
        """The schema version, refused if it is newer than this code's; writes nothing"""
        if not self.path.exists():
            return 0
        # Opened read-only, so a refused database is left byte for byte as it was
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=30)
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            raise StateError(f"{self.path} is not a usable state database: {e}") from None
        if version > SCHEMA_VERSION:
            raise StateSchemaError(
                f"{self.path} has schema version {version}, newer than this qbt-rules knows "
                f"({SCHEMA_VERSION}): run the image that wrote it, or restore an export"
            )
        return version

    def migrate(self) -> None:
        """Bring the schema up to SCHEMA_VERSION, each step in its own transaction"""
        version = self.check_schema()
        if version == SCHEMA_VERSION:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect(create=True) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            for target in range(version + 1, SCHEMA_VERSION + 1):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    if current >= target:  # another process migrated meanwhile
                        conn.execute("ROLLBACK")
                        continue
                    for statement in MIGRATIONS[target - 1]:
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {target}")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                logger.info(f"State database {self.path}: migrated to schema version {target}")

    # -- the ruleset ----------------------------------------------------------------------------

    def revision(self) -> int:
        """The current ruleset revision (the ETag); 0 before the first"""
        with self._connect() as conn:
            row = conn.execute("SELECT MAX(revision) FROM ruleset_revisions").fetchone()
        return int(row[0] or 0)

    def is_empty(self) -> bool:
        return self.revision() == 0

    def is_empty_or_unmigrated(self) -> bool:
        """Missing, empty, or with no tables yet (never migrated); writes nothing"""
        return self.check_schema() == 0 or self.is_empty()

    def load(self) -> dict[str, Any]:
        """The ruleset as rules.yml would parse: {} before the first revision"""
        return self.load_with_revision()[1]

    def load_with_revision(self) -> tuple[int, dict[str, Any]]:
        """(revision, ruleset), read in one transaction so the two agree"""
        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                row = conn.execute("SELECT MAX(revision) FROM ruleset_revisions").fetchone()
                revision = int(row[0] or 0)
                raw = read_ruleset(conn)
            finally:
                conn.execute("COMMIT")
        if revision == 0:
            return 0, {}
        return revision, raw

    def load_rows(self) -> dict[str, Any]:
        """The ruleset its rows hold, whatever the revisions say (a backup's copy is checked
        this way: its rows are what a restore copies)"""
        with self._connect() as conn:
            conn.execute("BEGIN")
            try:
                return read_ruleset(conn)
            finally:
                conn.execute("COMMIT")

    def revision_created_at(self, revision: int) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT created_at FROM ruleset_revisions WHERE revision = ?", (revision,)
            ).fetchone()
        return None if row is None else str(row[0])

    def replace(
        self,
        raw: dict[str, Any],
        *,
        actor: str,
        source: str,
        original_text: str | None = None,
        if_revision: int | None = None,
        audit: tuple[str, str | None, dict[str, Any] | None] | None = None,
    ) -> int:
        """
        Replace the whole ruleset with ``raw`` (a parsed rules.yml) as one new revision

        Args:
            raw: The ruleset; refused unless the loader would accept it
            actor: Who made the change (a user, "cli", "import")
            source: How ("import", "cli", ...)
            original_text: The YAML it came from, kept with the revision (comments included)
            if_revision: Refuse unless this is still the current revision
            audit: (action, target, detail) of an audit entry written in the same transaction

        Returns:
            The new revision

        Raises:
            RulesImportError: The loader would refuse it, or a value can't be stored
            RevisionConflictError: if_revision is no longer current
        """
        rows = _rows(raw)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT MAX(revision) FROM ruleset_revisions").fetchone()
                current = int(row[0] or 0)
                if if_revision is not None and if_revision != current:
                    raise RevisionConflictError(current)
                write_rows(conn, rows)
                revision = insert_revision(conn, actor, source, rows.snapshot, original_text)
                if audit is not None:
                    insert_audit(conn, actor, *audit)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        logger.info(
            f"Ruleset revision {revision}: {len(rows.rules)} rule(s), {len(rows.refs)} ref(s), "
            f"{len(rows.vars)} var(s), {len(rows.schedule)} schedule entr(ies), by {actor} "
            f"({source})"
        )
        return revision

    # -- the daily rollup -----------------------------------------------------------------------

    def record_job(
        self,
        *,
        day: str,
        context: str | None,
        failed: bool,
        seconds: float,
        result: dict[str, Any] | None,
    ) -> None:
        """
        Add one finished job to the day's rollup (``day`` is a UTC ``YYYY-MM-DD``)

        Counts the job and its run time, and for a completed one its actions and, from the
        result's ``by_rule``, the matches of each rule. The totals and the rules are written
        in one transaction, so they never disagree.
        """
        key = context or ""
        result = result or {}
        by_rule = result.get("by_rule")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO daily_rollup (day, context, jobs, failures, run_seconds, "
                    "torrents_processed, actions_executed, actions_skipped) "
                    "VALUES (?, ?, 1, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (day, context) DO UPDATE SET "
                    "jobs = jobs + 1, failures = failures + excluded.failures, "
                    "run_seconds = run_seconds + excluded.run_seconds, "
                    "torrents_processed = torrents_processed + excluded.torrents_processed, "
                    "actions_executed = actions_executed + excluded.actions_executed, "
                    "actions_skipped = actions_skipped + excluded.actions_skipped",
                    (
                        day,
                        key,
                        int(failed),
                        max(seconds, 0.0),
                        _int(result.get("torrents_processed")),
                        _int(result.get("actions_executed")),
                        _int(result.get("actions_skipped")),
                    ),
                )
                for rule, counts in by_rule.items() if isinstance(by_rule, dict) else ():
                    if not isinstance(counts, dict):
                        continue
                    values = [_int(counts.get(name)) for name in _RULE_COLUMNS]
                    if not any(values):
                        continue
                    conn.execute(
                        "INSERT INTO daily_rule_rollup (day, rule, context, matched, "
                        "actions_executed, actions_skipped, errors) VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (day, rule, context) DO UPDATE SET "
                        "matched = matched + excluded.matched, "
                        "actions_executed = actions_executed + excluded.actions_executed, "
                        "actions_skipped = actions_skipped + excluded.actions_skipped, "
                        "errors = errors + excluded.errors",
                        (day, str(rule), key, *values),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def daily_stats(
        self, start: str, end: str, by: str = "day", context: str | None = None
    ) -> list[dict[str, Any]]:
        """
        The rollup from ``start`` to ``end`` (UTC dates, both included), grouped ``by``

        ``day`` and ``context`` give the job counters, ``rule`` the matches of each rule;
        ``context`` narrows any of them to that context ("" is the jobs with none).
        """
        if by not in ROLLUP_BY:
            raise ValueError(f"by must be one of {', '.join(ROLLUP_BY)}")
        # context narrows by a bound parameter, so every query is a fixed string
        args = (start, end, context, context)
        with self._connect() as conn:
            if by == "rule":
                rows = conn.execute(
                    "SELECT rule, SUM(matched), SUM(actions_executed), SUM(actions_skipped), "
                    "SUM(errors) FROM daily_rule_rollup WHERE day BETWEEN ? AND ? "
                    "AND (? IS NULL OR context = ?) GROUP BY rule "
                    "ORDER BY rule",
                    args,
                ).fetchall()
                return [
                    {"rule": r[0], **dict(zip(_RULE_COLUMNS, (int(v) for v in r[1:]), strict=True))}
                    for r in rows
                ]
            queries = {
                "day": "SELECT day, SUM(jobs), SUM(failures), SUM(run_seconds), "
                "SUM(torrents_processed), SUM(actions_executed), SUM(actions_skipped) "
                "FROM daily_rollup WHERE day BETWEEN ? AND ? "
                "AND (? IS NULL OR context = ?) GROUP BY day ORDER BY day",
                "context": "SELECT context, SUM(jobs), SUM(failures), SUM(run_seconds), "
                "SUM(torrents_processed), SUM(actions_executed), SUM(actions_skipped) "
                "FROM daily_rollup WHERE day BETWEEN ? AND ? "
                "AND (? IS NULL OR context = ?) GROUP BY context ORDER BY context",
            }
            rows = conn.execute(queries[by], args).fetchall()
        out = []
        for r in rows:
            key: Any = r[0] if by == "day" else (r[0] or None)
            row: dict[str, Any] = {by: key}
            for name, value in zip(_ROLLUP_COLUMNS, r[1:], strict=True):
                row[name] = round(float(value), 3) if name == "run_seconds" else int(value)
            out.append(row)
        return out

    # -- backup and the audit log ---------------------------------------------------------------

    def backup_to(self, target: Path) -> None:
        """
        Copy the database to a new file at ``target`` with SQLite's online backup API

        One step (every page at once), so the copy is one read transaction: consistent while
        the server writes, never a raw file copy (record 0012). The copy is left in rollback
        journal mode, a single self-contained file.
        """
        with self._connect() as source:
            dest = sqlite3.connect(target, isolation_level=None)
            try:
                source.backup(dest)
                dest.execute("PRAGMA journal_mode = DELETE")
            finally:
                dest.close()

    def add_audit(
        self, actor: str, action: str, target: str | None, detail: dict[str, Any] | None = None
    ) -> None:
        """One audit entry, in its own transaction"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                insert_audit(conn, actor, action, target, detail)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # -- stored settings (record 0009, point 5) --------------------------------------------------

    def stored_settings(self) -> dict[str, Any]:
        """The settings table: key -> value; {} before the schema has one"""
        with self._connect() as conn:
            return _stored_rows(conn)

    def write_setting(
        self,
        key: str,
        value: Any,
        *,
        actor: str,
        action: str,
        detail: dict[str, Any],
        remove: bool = False,
    ) -> None:
        """Store ``value`` for ``key`` (or remove its row), with its audit entry, in one
        transaction. The caller has checked the key may be stored: never a secret."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if remove:
                    conn.execute("DELETE FROM settings WHERE key = ?", (key,))
                else:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                        (key, json.dumps(value)),
                    )
                insert_audit(conn, actor, action, key, detail)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def has_audit(self, action: str) -> bool:
        """Whether any audit entry is for ``action``"""
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM audit_log WHERE action = ? LIMIT 1", (action,))
            return row.fetchone() is not None

    def prune_audit(self, older_than: datetime, actor: str = "scheduler") -> int:
        """Delete the audit entries made before ``older_than`` (audit.cleanup_after), and say
        so in one new entry when any went; how many went.

        The entry that marks config.yaml's schedule as imported is kept whatever its age:
        without it the schedule would be imported again.
        """
        cutoff = older_than.astimezone(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "DELETE FROM audit_log WHERE created_at < ? AND action != ?",
                    (cutoff, SCHEDULE_IMPORT_ACTION),
                )
                removed = int(cursor.rowcount)
                if removed:
                    insert_audit(
                        conn, actor, "audit.prune", None, {"removed": removed, "before": cutoff}
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        if removed:
            logger.info(f"Audit log: {removed} entries before {cutoff} deleted")
        return removed

    def audit_count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])

    def audit_entries(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        """The newest audit entries first"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, created_at, actor, action, target, detail FROM audit_log "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [
            {
                "id": r[0],
                "created_at": r[1],
                "actor": r[2],
                "action": r[3],
                "target": r[4],
                "detail": None if r[5] is None else json.loads(r[5]),
            }
            for r in rows
        ]

    # -- revisions ------------------------------------------------------------------------------

    def revisions(self) -> list[dict[str, Any]]:
        """Every revision, newest first, without its snapshot"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT revision, created_at, actor, source FROM ruleset_revisions "
                "ORDER BY revision DESC"
            ).fetchall()
        return [{"revision": r[0], "created_at": r[1], "actor": r[2], "source": r[3]} for r in rows]

    def revision_snapshot(self, revision: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT snapshot FROM ruleset_revisions WHERE revision = ?", (revision,)
            ).fetchone()
        if row is None:
            return None
        snapshot: dict[str, Any] = json.loads(row[0])
        return snapshot

    def revision_text(self, revision: int) -> str | None:
        """The YAML a revision was imported from, comments and all; None if it had none"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT original_text FROM ruleset_revisions WHERE revision = ?", (revision,)
            ).fetchone()
        return None if row is None else row[0]


# -- the daily rollup -----------------------------------------------------------------------------

ROLLUP_BY = ("day", "context", "rule")
_ROLLUP_COLUMNS = (
    "jobs",
    "failures",
    "run_seconds",
    "torrents_processed",
    "actions_executed",
    "actions_skipped",
)
_RULE_COLUMNS = ("matched", "actions_executed", "actions_skipped", "errors")


def _int(value: Any) -> int:
    """A counter from a job result, which an older or foreign result may lack or fill oddly"""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# The keys of the ruleset that have tables of their own; anything else is a ruleset_extra row
_OWN_TABLES = ("rules", "refs", "schedule")


def _stored_rows(conn: sqlite3.Connection) -> dict[str, Any]:
    if not _has_table(conn, "settings"):
        return {}
    found: dict[str, Any] = {}
    for key, value in conn.execute("SELECT key, value FROM settings ORDER BY key"):
        try:
            found[str(key)] = json.loads(value)
        except (TypeError, ValueError):
            # Not JSON (a hand edit): its text, which the setting's check then takes or
            # refuses like any value, so one bad row never stops the settings routes
            found[str(key)] = str(value)
    return found


def read_stored_settings(path: Path) -> dict[str, Any]:
    """The settings a state database holds, read only: {} when it doesn't exist or has no
    settings table yet. Never creates or migrates it (config.load_effective reads it before the
    server opens it)."""
    path = Path(path)
    if not path.exists():
        return {}
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
        try:
            return _stored_rows(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise StateError(f"{path} is not a usable state database: {e}") from None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
    return row.fetchone() is not None


def read_ruleset(conn: sqlite3.Connection) -> dict[str, Any]:
    """The ruleset the rows on ``conn`` hold; the caller holds the transaction

    A database before schema 4 (not migrated yet: a preview reads the live one as it is) has
    its vars in refs and no schedule; it reads the same.
    """
    extras = dict(conn.execute("SELECT key, body FROM ruleset_extra").fetchall())
    refs_rows = conn.execute("SELECT kind, name, body FROM refs ORDER BY rowid").fetchall()
    rule_rows = conn.execute("SELECT id, enabled, body FROM rules ORDER BY position").fetchall()
    var_rows = schedule_rows = None
    if _has_table(conn, "vars"):
        var_rows = conn.execute("SELECT name, body FROM vars ORDER BY rowid").fetchall()
    if _has_table(conn, "schedule"):
        schedule_rows = conn.execute(
            "SELECT position, cron, context FROM schedule ORDER BY position"
        ).fetchall()
    return _assemble(extras, refs_rows, rule_rows, var_rows, schedule_rows)


def write_rows(conn: sqlite3.Connection, rows: _Rows) -> None:
    """Replace the ruleset's rows on ``conn``, inside the caller's transaction

    A database before schema 4 keeps its vars in refs, as that schema did, and has nowhere to
    keep a schedule: one is refused rather than dropped.
    """
    has_vars = _has_table(conn, "vars")
    has_schedule = _has_table(conn, "schedule")
    if rows.schedule and not has_schedule:
        raise StateError("the state database must be migrated before it can hold a schedule")
    refs = rows.refs if has_vars else [*rows.refs, *(("vars", n, b) for n, b in rows.vars)]
    conn.execute("DELETE FROM rules")
    conn.execute("DELETE FROM refs")
    conn.execute("DELETE FROM ruleset_extra")
    conn.executemany(
        "INSERT INTO rules (id, position, enabled, body) VALUES (?, ?, ?, ?)", rows.rules
    )
    conn.executemany("INSERT INTO refs (kind, name, body) VALUES (?, ?, ?)", refs)
    conn.executemany("INSERT INTO ruleset_extra (key, body) VALUES (?, ?)", rows.extras)
    if has_vars:
        conn.execute("DELETE FROM vars")
        conn.executemany("INSERT INTO vars (name, body) VALUES (?, ?)", rows.vars)
    if has_schedule:
        conn.execute("DELETE FROM schedule")
        conn.executemany(
            "INSERT INTO schedule (position, cron, context) VALUES (?, ?, ?)", rows.schedule
        )


def snapshot_json(raw: dict[str, Any]) -> str:
    """A revision's snapshot of ``raw``; refused (RulesImportError) as a write would be"""
    return _rows(raw).snapshot


def insert_revision(
    conn: sqlite3.Connection, actor: str, source: str, snapshot: str, original_text: str | None
) -> int:
    """Add a revision on ``conn``, inside the caller's transaction; returns its number"""
    cursor = conn.execute(
        "INSERT INTO ruleset_revisions "
        "(created_at, actor, source, snapshot, original_text) VALUES (?, ?, ?, ?, ?)",
        (datetime.now(UTC).isoformat(), actor, source, snapshot, original_text),
    )
    return int(cursor.lastrowid or 0)


def insert_audit(
    conn: sqlite3.Connection,
    actor: str,
    action: str,
    target: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Add an audit entry on ``conn``, inside the caller's transaction. Never a secret."""
    conn.execute(
        "INSERT INTO audit_log (created_at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
        (
            datetime.now(UTC).isoformat(),
            actor,
            action,
            target,
            None if detail is None else json.dumps(detail, sort_keys=True),
        ),
    )


# -- YAML in and out ------------------------------------------------------------------------------


def export_yaml(raw: dict[str, Any]) -> str:
    """The ruleset as rules.yml text (comments are not kept: a rule's notes field is)"""
    return yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False)


def parse_rules_text(text: str, where: str) -> dict[str, Any]:
    """
    A rules.yml's text, validated as the rules editor validates a save

    Raises:
        RulesImportError: It doesn't parse, or has an error (warnings pass); the message is
            the first problem, on one line
    """
    if not text.strip():
        return {"rules": []}  # an empty rules.yml is no rules, as the loader reads it
    result = validate_rules_text(text)
    if not result["valid"]:
        first = next(i for i in result["issues"] if i["severity"] == "error")
        line = f":{first['line']}" if first.get("line") else ""
        count = result["counts"]["error"]
        message = " ".join(str(first["message"]).split())
        raise RulesImportError(
            f"{where}{line}: {message} ({count} error(s); `qbt-rules validate` lists them all)"
        )
    data = yaml.safe_load(text)
    return data if isinstance(data, dict) else {"rules": []}


def import_rules_text(db: StateDB, text: str, *, where: str, actor: str, source: str) -> int:
    """Validate rules.yml text and store it as one new revision; nothing is written on error"""
    raw = parse_rules_text(text, where)
    try:
        return db.replace(raw, actor=actor, source=source, original_text=text)
    except RulesImportError as e:
        raise RulesImportError(f"{where}: {e}") from None


def _pending_import(db: StateDB, rules_file: Path) -> tuple[str, dict[str, Any]] | None:
    """rules.yml's text and ruleset when a start would import it, checked; writes nothing"""
    db.check_schema()
    if not (rules_file.is_file() and db.is_empty_or_unmigrated()):
        return None
    try:
        text = rules_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise RulesImportError(f"cannot read {rules_file} to import it: {e}") from None
    raw = parse_rules_text(text, str(rules_file))
    try:
        check_storable(raw)
    except RulesImportError as e:
        raise RulesImportError(f"{rules_file}: {e}") from None
    return text, raw


def preflight_state(path: Path, rules_file: Path) -> None:
    """
    Raise what open_state would (a newer schema, a rules.yml that would not import) without
    creating or writing anything: `qbt-rules serve` checks this before the server starts
    """
    _pending_import(StateDB(path), rules_file)


def open_state(
    path: Path,
    rules_file: Path,
    schedule: Sequence[Mapping[str, str]] = (),
    config_file: Path | None = None,
) -> StateDB:
    """
    Open (and migrate) the state database at start, importing rules.yml and the schedule once

    The file is imported only into an empty database; it is never written and, once the
    database holds a revision, never read again. A file imported before (its marker beside it)
    into what is now an empty database (a container recreated without the state volume) is
    imported again with a warning: edits made since the first import are not in the file.

    ``schedule`` is config.yaml's own list (config_loader.file_schedule: empty when the
    QBT_RULES_SCHEDULE_* variables replace it). It is imported once per database, into
    whatever ruleset the database holds (the one just imported from rules.yml, or an existing
    one on the upgrade that added the schedule table), and only while the database has no
    schedule: an audit entry marks it done, so a schedule cleared since stays cleared. An empty
    database with no rules.yml imports nothing (Config serves config.yaml's schedule until a
    ruleset exists), so a rules.yml added later is still imported, with the schedule merged in.
    config.yaml is never written.

    Raises:
        StateSchemaError: The database is newer than this code; it is left as it is
        RulesImportError: rules.yml would not load; nothing is created or changed
    """
    db = StateDB(path)
    # Validated before the database is even created, so a refused import leaves no trace
    pending = _pending_import(db, rules_file)
    db.migrate()
    was_empty = db.is_empty()
    if pending is not None and was_empty:
        text, raw = pending
        marker = _marker(rules_file)
        own_schedule = "schedule" in raw
        audit = None
        if schedule and own_schedule:
            logger.warning(
                f"{rules_file} has a schedule of its own, which is imported: the schedule in "
                f"{config_file or 'config.yaml'} is not imported and no longer used"
            )
            audit = _schedule_audit(config_file, 0, kept=str(rules_file))
        elif schedule:
            raw = {**raw, "schedule": [dict(entry) for entry in schedule]}
            audit = _schedule_audit(config_file, len(schedule))
        # Merged with config.yaml's schedule, the file's text is no longer what's stored: the
        # revision then keeps none, so the history shows its export, schedule included
        kept_text = None if audit is not None and not own_schedule else text
        revision = db.replace(
            raw, actor="import", source="import", original_text=kept_text, audit=audit
        )
        if marker.exists():
            logger.warning(
                f"Imported {rules_file} again into an empty state database {path} (revision "
                f"{revision}): it was imported before, and rule edits made since then are not in "
                "the file. If the state database was lost, restore it from a backup or an export"
            )
        else:
            logger.info(
                f"Imported {rules_file} into the state database {path} (revision {revision}); "
                "the file is left as it is and not read again: export with `qbt-rules rules "
                "export`"
            )
        _write_marker(marker, path, revision)
        if audit is not None and not own_schedule:
            _schedule_imported(config_file, path, revision, len(schedule), was_empty)
        return db
    if schedule and not db.is_empty():
        # An empty database with no rules.yml imports nothing: the database would stop being
        # empty and a rules.yml mounted later would never be imported. Config serves
        # config.yaml's schedule until the first start that finds a ruleset
        _import_schedule(db, schedule, config_file, was_empty)
    return db


def _marker(source: Path) -> Path:
    return source.with_name(source.name + IMPORTED_SUFFIX)


def _write_marker(marker: Path, path: Path, revision: int) -> None:
    try:
        marker.write_text(
            f"imported into {path} as revision {revision} at {datetime.now(UTC).isoformat()}\n",
            encoding="utf-8",
        )
    except OSError as e:
        # A read-only directory (a bind mount) only loses the re-import warning
        logger.debug(f"Could not write {marker}: {e}")


def _schedule_audit(
    config_file: Path | None, entries: int, kept: str | None = None
) -> tuple[str, str | None, dict[str, Any]]:
    detail: dict[str, Any] = {"entries": entries}
    if kept is not None:
        detail["kept"] = kept
    return SCHEDULE_IMPORT_ACTION, None if config_file is None else str(config_file), detail


def _import_schedule(
    db: StateDB, schedule: Sequence[Mapping[str, str]], config_file: Path | None, was_empty: bool
) -> None:
    """config.yaml's schedule into the database's ruleset, once; see open_state"""
    if db.has_audit(SCHEDULE_IMPORT_ACTION):
        current = db.load().get("schedule") or []
        if current != [dict(entry) for entry in schedule]:
            logger.warning(
                f"The schedule in {config_file or 'config.yaml'} is not used: it was imported "
                f"into the state database {db.path} before, which holds the schedule now. Edit "
                "it in the rules editor or with `qbt-rules rules import`, and remove it from "
                "config.yaml"
            )
        return
    for attempt in range(2):
        revision, raw = db.load_with_revision()
        if raw.get("schedule"):
            # A schedule already there (an import, a restore) is never merged with this one;
            # the audit entry still marks config.yaml's as done, so it never comes back
            db.add_audit("import", *_schedule_audit(config_file, 0, kept=str(db.path)))
            logger.warning(
                f"The schedule in {config_file or 'config.yaml'} is not imported: the state "
                f"database {db.path} has one already, which is used"
            )
            return
        raw = {**raw, "schedule": [dict(entry) for entry in schedule]}
        try:
            revision = db.replace(
                raw,
                actor="import",
                source="import",
                audit=_schedule_audit(config_file, len(schedule)),
                if_revision=revision,
            )
        except RevisionConflictError:
            if attempt:
                raise
            continue  # a CLI write landed meanwhile: read it and try once more
        _schedule_imported(config_file, db.path, revision, len(schedule), was_empty)
        return


def _schedule_imported(
    config_file: Path | None, path: Path, revision: int, entries: int, was_empty: bool
) -> None:
    where = config_file or Path("config.yaml")
    marker = _marker(where)
    if was_empty and marker.exists():
        logger.warning(
            f"Imported the schedule ({entries} entr(ies)) from {where} again into an empty "
            f"state database {path} (revision {revision}): it was imported before, and edits "
            "made since then are not in the file"
        )
    else:
        logger.info(
            f"Imported the schedule ({entries} entr(ies)) from {where} into the state database "
            f"{path} (revision {revision}); config.yaml's schedule is not read again"
        )
    if config_file is not None:
        _write_marker(marker, path, revision)
