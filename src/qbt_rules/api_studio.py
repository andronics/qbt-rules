"""The Studio's read routes (records 0011 and 0009): the ruleset as JSON with its revision,
the refs, the analysis of them, the daily rollup and the contexts.

Registered after api_rules.py's router (api.create_app), so its fixed paths (``/api/rules/
source``, ``catalog``, ``history``, and the ones record 0011 adds later) win over
``/api/rules/{rule_id}``. Every route here is readable by the API key or a session (role V
in record 0010); roles do not exist yet, so a ``require_role`` dependency can replace
``KeyOrSession`` on ``router`` when they do. A rule id is any non-empty string to the
validator, so an id holding ``/`` cannot be addressed by ``{rule_id}``.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query, Request

from qbt_rules import analysis
from qbt_rules import api_models as m
from qbt_rules.api import (
    AUTH_ERRORS,
    ApiError,
    CompatJSONResponse,
    KeyOrSession,
    error_responses,
    services,
)
from qbt_rules.resolver import RuleResolver
from qbt_rules.state import ROLLUP_BY, StateDB

router = APIRouter(tags=["studio"], dependencies=KeyOrSession)

MAX_STATS_DAYS = 366
DEFAULT_STATS_DAYS = 30
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _state(request: Request) -> StateDB:
    rules = services(request).rules
    if rules is None or rules.state is None:
        raise ApiError(503, "This route needs the state database, which this server has no")
    return rules.state


def _day(value: str, name: str) -> date:
    try:
        if _DAY.match(value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ApiError(400, f"{name} must be a date as YYYY-MM-DD")


def _resolved(call: Any) -> tuple[Any, str | None]:
    try:
        return call(), None
    except Exception as e:  # any resolver error: shown to the reader, never the route's failure
        return None, f"{type(e).__name__}: {e}"


def _resolver(raw: dict[str, Any]) -> RuleResolver:
    return RuleResolver(
        raw.get("refs") or {}, instances=raw.get("instances"), warn_ref_siblings=False
    )


def _rule_view(resolver: RuleResolver, rule: dict[str, Any], position: int) -> dict[str, Any]:
    resolved, error = _resolved(lambda: resolver.resolve_rule(rule))
    return {
        "id": rule.get("id"),
        "position": position,
        "enabled": bool(rule.get("enabled", True)),  # an empty `enabled:` reads as off
        "raw": rule,
        "resolved": resolved,
        "resolve_error": error,
    }


def _ref_view(resolver: RuleResolver, kind: str, name: str, body: Any) -> dict[str, Any]:
    if kind in analysis.BLOCK_KINDS:
        resolved, error = _resolved(lambda: resolver.resolve_block(kind, body))
    else:
        resolved, error = body, None  # vars, meta and any other group hold plain data
    return {"kind": kind, "name": name, "raw": body, "resolved": resolved, "resolve_error": error}


def _ref_views(raw: dict[str, Any]) -> list[dict[str, Any]]:
    resolver = _resolver(raw)
    return [
        _ref_view(resolver, str(kind), str(name), body)
        for kind, group in (raw.get("refs") or {}).items()
        if isinstance(group, dict)
        for name, body in group.items()
    ]


def _json(body: dict[str, Any], revision: int) -> CompatJSONResponse:
    return CompatJSONResponse(
        {"revision": revision, **body},
        headers={"ETag": f'"{revision}"', "Cache-Control": "no-store"},
    )


@router.get(
    "/api/stats/daily",
    summary="The daily rollup of finished jobs",
    response_model=m.DailyStats,
    response_model_by_alias=True,
    responses={**error_responses(400, 503), **AUTH_ERRORS},
)
def stats_daily(
    request: Request,
    from_: str | None = Query(None, alias="from", description="First day (UTC), YYYY-MM-DD"),
    to: str | None = Query(None, description="Last day (UTC), YYYY-MM-DD; default today"),
    by: str = Query("day", description="Group by day, context or rule"),
    context: str | None = Query(None, description="Only jobs with this context"),
) -> CompatJSONResponse:
    """Counted when a job finishes and kept past `queue.cleanup_after`. At most a year;
    by default the last 30 days."""
    db = _state(request)
    if by not in ROLLUP_BY:
        raise ApiError(400, f"by must be one of {', '.join(ROLLUP_BY)}")
    last = _day(to, "to") if to else datetime.now(UTC).date()
    first = _day(from_, "from") if from_ else last - timedelta(days=DEFAULT_STATS_DAYS - 1)
    if first > last:
        raise ApiError(400, "from must not be after to")
    if (last - first).days >= MAX_STATS_DAYS:
        raise ApiError(400, f"At most {MAX_STATS_DAYS} days at once")
    rows = db.daily_stats(first.isoformat(), last.isoformat(), by, context)
    return CompatJSONResponse(
        {
            "from": first.isoformat(),
            "to": last.isoformat(),
            "by": by,
            "context": context,
            "rows": rows,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/api/contexts",
    summary="The contexts rules and the schedule refer to",
    response_model=m.Contexts,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def contexts(request: Request) -> CompatJSONResponse:
    """Each with its source: `rule`, `schedule` or both. A job with no context is not one."""
    rules = services(request).rules
    if rules is None:
        raise ApiError(503, "qbt-rules has no rules configuration")
    found: dict[str, set[str]] = {}
    for entry in rules.schedule:
        if entry.get("context"):
            found.setdefault(str(entry["context"]), set()).add("schedule")
    for rule in rules.get_rules(resolved=False):
        value = rule.get("context")
        for item in value if isinstance(value, list) else [value]:
            if item:
                found.setdefault(str(item), set()).add("rule")
    return CompatJSONResponse(
        {"contexts": [{"name": n, "source": sorted(s)} for n, s in sorted(found.items())]}
    )


@router.get(
    "/api/refs",
    summary="Every reusable ref, raw and resolved",
    response_model=m.RefList,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def refs_list(request: Request) -> CompatJSONResponse:
    """Grouped by `kind` (conditions, actions, vars, meta); `resolved` is null with
    `resolve_error` when the block does not resolve (or uses `${rule.*}`, which only a rule
    can supply). The revision is also the `ETag`."""
    revision, raw = _state(request).load_with_revision()
    return _json({"refs": _ref_views(raw)}, revision)


@router.get(
    "/api/refs/{kind}/{name}",
    summary="One reusable ref, raw and resolved",
    response_model=m.RefOne,
    responses={**error_responses(404, 503), **AUTH_ERRORS},
)
def refs_one(request: Request, kind: str, name: str) -> CompatJSONResponse:
    revision, raw = _state(request).load_with_revision()
    for view in _ref_views(raw):
        if view["kind"] == kind and view["name"] == name:
            return _json({"ref": view}, revision)
    raise ApiError(404, f"No ref {kind}.{name}")


@router.get(
    "/api/analysis/refs",
    summary="Where refs are used, unused, copied inline or repeated, and the order check",
    response_model=m.RefAnalysis,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def analysis_refs(request: Request) -> CompatJSONResponse:
    """`where_used` (the rules and refs using each ref and var), `undefined`, `unused`
    (unreachable from any rule), `inline_copies` (blocks a ref already holds),
    `repeated_blocks` (identical blocks in several places, not yet a ref) and `order_check`
    (rules an earlier `stop_on_match` rule always takes the torrent from)."""
    revision, raw = _state(request).load_with_revision()
    return _json(analysis.analyse(raw), revision)


# The {rule_id} routes come last, and the router is included after api_rules'
@router.get(
    "/api/rules",
    summary="The ruleset as JSON, raw and resolved",
    response_model=m.RuleList,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def rules_list(request: Request) -> CompatJSONResponse:
    """In execution order. `raw` is as stored, `resolved` has its refs and vars expanded
    (null with `resolve_error` when it does not resolve). The revision is also the `ETag`."""
    revision, raw = _state(request).load_with_revision()
    resolver = _resolver(raw)
    rules = [
        _rule_view(resolver, rule, position) for position, rule in enumerate(raw.get("rules") or [])
    ]
    return _json({"rules": rules}, revision)


@router.get(
    "/api/rules/{rule_id}",
    summary="One rule, raw and resolved",
    response_model=m.RuleOne,
    responses={**error_responses(404, 503), **AUTH_ERRORS},
)
def rules_one(request: Request, rule_id: str) -> CompatJSONResponse:
    revision, raw = _state(request).load_with_revision()
    resolver = _resolver(raw)
    for position, rule in enumerate(raw.get("rules") or []):
        if isinstance(rule, dict) and rule.get("id") == rule_id:
            return _json({"rule": _rule_view(resolver, rule, position)}, revision)
    raise ApiError(404, f"No rule {rule_id}")
