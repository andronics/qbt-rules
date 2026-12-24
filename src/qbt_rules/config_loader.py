"""
The running configuration: the settings (config.py, on the settings library) plus rules.yml

config.py resolves every setting once, at startup. rules.yml is different: it is
re-read whenever it changes on disk (hot reload), and the dashboard's editor
writes it, so it lives here, with the RuleResolver that expands its refs.

A missing rules.yml is not an error: there are simply no rules until one is
written (the editor creates it on its first save). An empty one is the same.

Given the state database (record 0009, state.StateDB), the rules come from it instead and
rules.yml is never read: the rows assemble into the same dict, checked and resolved the same
way, and hot reload compares the ruleset revision instead of the file's identity.

The schedule comes from the state database too (its ``schedule`` table, imported once from
config.yaml), unless the QBT_RULES_SCHEDULE_* variables replace it, as they replace
config.yaml's list: then those, fixed for the run. ``Config.schedule`` follows the revision
like the rules, so the scheduler and the Start-job contexts see an edit without a restart.
"""

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from qbt_rules import config as settings_module
from qbt_rules.errors import ConfigurationError
from qbt_rules.resolver import RuleResolver
from qbt_rules.rules_validation import check_rules_structure
from qbt_rules.state import SCHEDULE_IMPORT_ACTION

if TYPE_CHECKING:
    from qbt_rules.state import StateDB

logger = logging.getLogger(__name__)

# The library's source for a schedule from config.yaml itself; "default" is none at all, and
# anything else is the QBT_RULES_SCHEDULE_* variables (or the YAML file _FILE names)
_FROM_FILE = "file"


def schedule_override(settings: settings_module.Config) -> str | None:
    """What replaces the schedule for this run (the QBT_RULES_SCHEDULE_* variables), or None"""
    source = settings.sources.get("schedule", "default")
    return None if source in (_FROM_FILE, "default") else source


def file_schedule(settings: settings_module.Config) -> list[dict[str, str]]:
    """config.yaml's own schedule, as state.open_state imports it: empty while the variables
    replace it, so their list is never stored"""
    if settings.sources.get("schedule") != _FROM_FILE:
        return []
    return [{"cron": entry.cron, "context": entry.context} for entry in settings.schedule]


def load_yaml_file(file_path: Path) -> dict[str, Any]:
    """
    Load a YAML mapping, with errors a user can act on

    A missing or empty file is an empty mapping.

    Raises:
        ConfigurationError: If the file can't be read or isn't a YAML mapping
    """
    try:
        with open(file_path) as f:
            content: Any = yaml.safe_load(f)
    except FileNotFoundError:
        return {}
    except yaml.YAMLError as e:
        raise ConfigurationError(str(file_path), f"Invalid YAML syntax: {e!s}") from e
    except PermissionError as e:
        raise ConfigurationError(str(file_path), "Permission denied - cannot read file") from e
    except OSError as e:
        raise ConfigurationError(str(file_path), f"Cannot read file: {e!s}") from e

    if content is None:
        return {}
    if not isinstance(content, dict):
        raise ConfigurationError(str(file_path), "The top level must be a mapping")
    return content


class Config:
    """The settings, and the rules (rules.yml, or the state database) with hot reload"""

    def __init__(self, settings: settings_module.Config, state: "StateDB | None" = None):
        self.settings = settings
        self.state = state
        # The state database's ruleset revision last loaded (its ETag); 0 for rules.yml
        self.revision = 0
        self.config_file = settings.config_file
        self.rules_file = settings.rules_file
        self.history_dir = settings.history_dir
        # The variables' list when they replace the schedule: fixed, the database's ignored
        self.schedule_override = schedule_override(settings) if state is not None else None
        self._schedule: list[dict[str, str]] = [
            {"cron": entry.cron, "context": entry.context} for entry in settings.schedule
        ]
        # The worker, the scheduler and the API threads all reload and resolve through this one
        # instance: reentrant, since get_rules holds it across its reload and its resolve
        self._reload_lock = threading.RLock()
        # The revision whose schedule failed to load, so the warning is logged once for it
        self._schedule_failed: int | None = None

        # Resolver and cache for resolved rules (set by _load_rules)
        self._resolver: RuleResolver | None = None
        self._resolved_rules_cache: list[dict[str, Any]] | None = None

        self._load_rules()

        # rules.yml's identity when last loaded, for hot-reload. None makes
        # the first get_rules() re-read it.
        self._rules_stamp: tuple[int, ...] | None = None

    def _load_rules(self) -> None:
        """Load rules.yml and initialize resolver

        Everything is validated before any of it is assigned, so a reload
        that fails leaves the previously loaded rules, refs and resolver
        fully intact (get_rules() relies on that to keep serving them).
        """
        revision = 0
        if self.state is not None:
            logger.debug(f"Loading rules from the state database {self.state.path}")
            revision, raw_rules = self.state.load_with_revision()
            where = str(self.state.path)
        else:
            logger.debug(f"Loading rules from {self.rules_file}")
            if not self.rules_file.exists():
                logger.warning(
                    f"{self.rules_file} does not exist: no rules are loaded until it does (the "
                    "dashboard's rules editor creates it on its first save)"
                )
            raw_rules = load_yaml_file(self.rules_file)
            where = str(self.rules_file)

        # The same checks the rules editor runs before it will save a file
        # (rules_validation.check_rules_structure) -- here only the first
        # problem is reported, as a ConfigurationError.
        problems = check_rules_structure(raw_rules)
        if problems:
            raise ConfigurationError(where, problems[0].message)

        rules: list[dict[str, Any]] = raw_rules.get("rules") or []
        logger.debug(f"Loaded {len(rules)} rules")

        # Extract refs block and initialize resolver
        refs = raw_rules.get("refs") or {}
        instances = raw_rules.get("instances") or {}

        # Create resolver with global refs
        # TODO: Support per-instance resolvers when running against specific instances
        resolver = RuleResolver(refs=refs, instance_id=None, instances=instances)

        # Schema marker for rules.yml, defaulting to 1 for files written
        # before this existed. Not consulted by anything today -- purely a
        # forward-compat hook so a future migration can tell "this file
        # predates schema versioning" from "this file already declared one"
        # without sniffing structure. Refreshed on every hot-reload since
        # this is set inside _load_rules(), which get_rules() re-invokes
        # when rules.yml changes on disk.
        self.rules_version = raw_rules.get("version", 1)
        if self.state is not None and self.schedule_override is None:
            # Plain {cron, context} dicts, as config.yaml's gave: check_rules_structure has
            # checked each one
            schedule = [
                {"cron": str(e["cron"]), "context": str(e["context"])}
                for e in raw_rules.get("schedule") or []
            ]
            if not schedule and not self.state.has_audit(SCHEDULE_IMPORT_ACTION):
                # config.yaml's until the server's first start imports it (a database the
                # CLI made first, say); never again once it has
                schedule = file_schedule(self.settings)
            self._schedule = schedule
        self.rules = rules
        self._resolver = resolver
        self.revision = revision

        # Invalidate resolved rules cache
        self._resolved_rules_cache = None

        if refs:
            logger.debug(
                f"Initialized resolver with refs: vars={len(resolver.vars)}, "
                f"conditions={len(resolver.conditions)}, "
                f"actions={len(resolver.actions)}"
            )

    @property
    def schedule(self) -> list[dict[str, str]]:
        """
        The schedule entries ({cron, context}) as of the current revision

        From the state database, this checks the revision first (one indexed read), as a job
        does for the rules: the scheduler reads it on every tick, so an edit needs no restart.
        A reload that fails keeps the schedule last loaded, as get_rules() keeps the rules.
        """
        if self.state is not None and self.schedule_override is None:
            try:
                self.reload_rules()
                self._schedule_failed = None
            except Exception as e:
                # Each tick retries; one warning per revision that fails, not one per tick
                failed = self._safe_revision()
                if failed is None or failed != self._schedule_failed:
                    logger.warning(
                        f"Failed to reload the schedule from {self.state.path}: {e}. Using the "
                        "schedule last loaded."
                    )
                self._schedule_failed = failed
        return self._schedule

    def _safe_revision(self) -> int | None:
        try:
            return self.state.revision() if self.state is not None else None
        except Exception:
            return None

    def is_dry_run(self) -> bool:
        """Whether dry_run (QBT_RULES_DRY_RUN, or --dry-run) is on"""
        return self.settings.dry_run

    def _current_rules_stamp(self) -> tuple[int, ...]:
        """
        rules.yml's identity on disk: any change to it means reload

        Compared for inequality rather than "mtime went up", so a file
        swapped for an older one (a restored backup, `cp -p`, a git
        checkout) still reloads. Inode catches an atomic replace even
        within one mtime tick; size catches an in-place rewrite. A missing
        file is (0, 0, 0), so creating it reloads too.

        From the state database, the ruleset revision: one indexed read per job.
        """
        if self.state is not None:
            return (self.state.revision(),)
        try:
            st = self.rules_file.stat()
        except FileNotFoundError:
            return (0, 0, 0)
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def reload_rules(self, force: bool = False) -> bool:
        """
        Re-read rules.yml if it changed on disk since it was last loaded
        (or unconditionally with force=True)

        Raises whatever loading raises -- ConfigurationError for a file the
        loader rejects -- leaving the previously loaded rules in place.

        Returns:
            True if the rules were reloaded
        """
        with self._reload_lock:
            stamp = self._current_rules_stamp()
            if not force and stamp == self._rules_stamp:
                return False
            self._load_rules()
            # The revision actually loaded, which a write since the check may have moved on
            self._rules_stamp = (self.revision,) if self.state is not None else stamp
        if self.state is not None:
            logger.info(f"Rules reloaded from the state database (revision {self.revision})")
        else:
            logger.info(f"Rules reloaded from {self.rules_file}")
        return True

    def get_rules(self, resolved: bool = True) -> list[dict[str, Any]]:
        """
        Get list of rules with hot-reload support

        Re-reads rules.yml if the file has been modified since last load.
        This allows rules to be updated without restarting the server.

        Args:
            resolved: If True, return rules with refs/vars resolved (default: True)
                     If False, return raw rules without resolution

        Returns:
            List of rule dictionaries

        Note:
            If reload fails (syntax error, etc.), the previously loaded
            rules are retained and a warning is logged.

        Examples:
            >>> config.get_rules()  # Resolved rules (default)
            [{'id': 'cleanup', 'conditions': [...], 'actions': [...]}]

            >>> config.get_rules(resolved=False)  # Raw rules
            [{'id': 'cleanup', 'conditions': [{'$ref': 'conditions.well-seeded'}], ...}]
        """
        # Held across reload, resolve and cache, so a reload in another thread (the
        # scheduler's tick) can't pair new rules with an old resolver or cache stale ones
        with self._reload_lock:
            try:
                self.reload_rules()
            except Exception as e:
                # Keep existing rules on error - graceful degradation
                where = self.state.path if self.state is not None else self.rules_file
                logger.warning(f"Failed to reload rules from {where}: {e}. Using cached rules.")

            # Return raw rules if requested
            if not resolved:
                return self.rules

            # Return cached resolved rules if available
            if self._resolved_rules_cache is not None:
                return self._resolved_rules_cache

            # Resolve rules and cache the result
            if self._resolver is None:
                # No refs block - return raw rules
                self._resolved_rules_cache = self.rules
            else:
                # Resolve each rule
                resolved_rules = []
                for rule in self.rules:
                    try:
                        resolved_rule = self._resolver.resolve_rule(rule)
                        resolved_rules.append(resolved_rule)
                    except Exception as e:
                        # Log error with rule id for debugging
                        rule_id = rule.get("id", "unknown")
                        logger.error(f"Failed to resolve rule '{rule_id}': {e}")
                        raise  # Re-raise to surface the error

                self._resolved_rules_cache = resolved_rules
                logger.debug(f"Resolved and cached {len(resolved_rules)} rules")

            return self._resolved_rules_cache


def load_config(path: Path | None = None, environ: dict[str, str] | None = None) -> Config:
    """
    Load the settings (config.load_config) and rules.yml

    Args:
        path: The config file; None reads QBT_RULES_CONFIG, else /etc/qbt-rules/config.yaml
        environ: The environment; None is os.environ

    Raises:
        config.ConfigError: A setting is invalid, or one that was removed is still set
        ConfigurationError: rules.yml can't be loaded
    """
    return Config(settings_module.load_config(path, environ))
