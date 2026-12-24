"""The Studio's write routes (record 0011): rules and refs, reorder, rename, extract and inline,
the revisions and the YAML export. The YAML import is in api_rules.py, beside the editor.

Every write is one revision on the state database, made the same way:

1. The caller sends the revision it read as ``If-Match: "<revision>"`` (428 without one, 412
   with the current ``revision`` when it has moved on).
2. The route builds the whole new ruleset from the current one and validates it with
   ``rules_validation`` as a save is validated (422 with the issues).
3. ``StateDB.replace`` stores it in one transaction that also checks the revision again and
   writes the audit entry (``rules.*`` or ``refs.*``, with the new revision), so a write and
   its audit entry land together or not at all. A write that changes nothing makes neither.

The editor role (records 0010, 0011); reads the viewer. Registered after api_rules.py's router
and before api_studio.py's, so the fixed paths here win over ``/api/rules/{rule_id}``.
"""

from __future__ import annotations

import copy
import difflib
import logging
import re
import sqlite3
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from qbt_rules import analysis, auth
from qbt_rules import api_models as m
from qbt_rules.api import (
    AUTH_ERRORS,
    TOO_LARGE_MESSAGE,
    ApiError,
    CompatJSONResponse,
    EditorWrite,
    Viewer,
    error_responses,
    services,
)
from qbt_rules.api_rules import (
    _db_editor_state,
    _is_number,
    _revision_content,
    _strip_etag,
    _TooLarge,
    read_json_body,
)
from qbt_rules.api_studio import _ref_view, _resolver, _rule_view, _state
from qbt_rules.resolver import TOKEN_PATTERN
from qbt_rules.rules_validation import validate_rules_text
from qbt_rules.state import (
    RevisionConflictError,
    RulesImportError,
    StateDB,
    export_yaml,
    normalise,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["studio"])

MAX_REVISIONS_LIMIT = 200
# The refs groups the validator knows; only the blocks are $ref targets
REF_KINDS = ("conditions", "actions", "vars", "meta")
BLOCK_KINDS = ("conditions", "actions")
# /api/rules/<these> are routes, so a rule with one as its id could not be addressed
FIXED_PATHS = frozenset(
    {"export", "import", "revisions", "reorder", "catalog", "history", "validate", "source"}
)

_WRITE_ERRORS: dict[int | str, dict[str, Any]] = {
    **error_responses(400, 403, 404, 413, 428, 503),
    409: {"model": m.ErrorBody, "description": "That id or name is taken"},
    412: {"model": m.Stale, "description": "The ruleset changed since that revision"},
    422: {"model": m.Invalid, "description": "The result would not validate: nothing written"},
    **AUTH_ERRORS,
}


def _body_schema(model: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


async def _body[Model: BaseModel](request: Request, model: type[Model]) -> Model:
    """The JSON body as ``model``: 400 when it isn't one (the body limit as for a save)"""
    try:
        data = await read_json_body(request)
    except _TooLarge:
        raise ApiError(413, TOO_LARGE_MESSAGE) from None
    try:
        return model.model_validate(data)
    except ValidationError as e:
        parts = [
            f"{'.'.join(str(p) for p in error['loc']) or 'body'}: {error['msg']}"
            for error in e.errors()
        ]
        raise ApiError(400, "; ".join(parts)) from None


# -- the write ------------------------------------------------------------------------------------


class _Edit:
    """One write: the ruleset at the revision the caller named, to change and then commit"""

    def __init__(self, request: Request, *, need_match: bool = True) -> None:
        self.request = request
        self.db: StateDB = _state(request)
        state = _db_editor_state(request, self.db)
        if not state["editable"]:
            raise ApiError(403, state["readonly_reason"])
        self.revision, current = self.db.load_with_revision()
        self.before: dict[str, Any] = current
        self.raw: dict[str, Any] = copy.deepcopy(current)
        named = _strip_etag(request.headers.get("If-Match"))
        if named is None:
            if need_match:
                raise ApiError(
                    428,
                    "Send the revision you read (GET /api/rules gives it, and its ETag) as "
                    "If-Match, so a write cannot overwrite changes made since",
                )
        elif not _is_number(named) or int(named) != self.revision:
            raise self.stale(self.revision)

    @staticmethod
    def stale(current: int) -> ApiError:
        return ApiError(
            412,
            f"The rules changed since that revision (now revision {current}): read them again",
            {"revision": current},
        )

    def rules(self) -> list[dict[str, Any]]:
        rules = self.raw.setdefault("rules", [])
        assert isinstance(rules, list)  # noqa: S101  the stored ruleset was checked
        return rules

    def find(self, rule_id: str) -> int:
        for i, rule in enumerate(self.rules()):
            if isinstance(rule, dict) and rule.get("id") == rule_id:
                return i
        raise ApiError(404, f"No rule {rule_id}")

    def group(self, kind: str, create: bool = False) -> dict[str, Any]:
        refs = self.raw.setdefault("refs", {}) if create else (self.raw.get("refs") or {})
        group = refs.get(kind)
        if group is None and create:
            group = refs[kind] = {}
        return group if isinstance(group, dict) else {}

    def check(self) -> tuple[bool, dict[str, Any]]:
        """(changed, validation): 422 when the new ruleset would not validate or store"""
        validation = validate_rules_text(export_yaml(self.raw))
        if not validation["valid"]:
            raise ApiError(
                422,
                f"The change leaves {validation['counts']['error']} error(s) -- not saved",
                {"validation": validation},
            )
        try:
            changed = normalise(self.raw) != self.before
        except RulesImportError as e:
            raise ApiError(422, f"Not saved: {e}", {"validation": validation}) from None
        return changed, validation

    def commit(self, action: str, detail: dict[str, Any], *, source: str = "api") -> bool:
        """Validate and store as one revision with its audit entry; False when unchanged"""
        changed, _ = self.check()
        if not changed:
            return False
        who = auth.current(self.request)
        assert who is not None  # noqa: S101  require_role set it
        db = self.db
        try:
            self.revision = db.replace(
                self.raw,
                actor=who.actor,
                source=source,
                if_revision=self.revision,
                audit=(action, auth.route_of(self.request), {"role": who.role, **detail}),
                audit_revision=True,
            )
        except RevisionConflictError as e:
            raise self.stale(e.current) from None
        except RulesImportError as e:
            raise ApiError(422, f"Not saved: {e}") from None
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                raise ApiError(503, f"{db.path} is busy, try again: {e}") from None
            raise ApiError(403, f"{db.path} could not be written: {e}") from None
        except sqlite3.Error as e:
            raise ApiError(403, f"{db.path} could not be written: {e}") from None
        rules = services(self.request).rules
        if rules is not None:
            try:
                rules.reload_rules(force=True)
            except Exception as e:  # the next job's revision check reloads it anyway
                logger.warning(f"Saved the rules but reloading them failed: {e}")
        return True

    def reply(self, body: dict[str, Any], changed: bool, status: int = 200) -> CompatJSONResponse:
        return CompatJSONResponse(
            {"revision": self.revision, "changed": changed, **body},
            status,
            headers={"ETag": f'"{self.revision}"', "Cache-Control": "no-store"},
        )

    def rule_view(self, index: int) -> dict[str, Any]:
        return _rule_view(_resolver(self.raw), self.rules()[index], index)

    def ref_view(self, kind: str, name: str) -> dict[str, Any]:
        return _ref_view(_resolver(self.raw), kind, name, self.group(kind)[name])


async def _write(
    request: Request, work: Callable[[_Edit], CompatJSONResponse], *, need_match: bool = True
) -> CompatJSONResponse:
    """Run ``work`` on an _Edit off the event loop: the validation and SQLite block"""
    return await run_in_threadpool(lambda: work(_Edit(request, need_match=need_match)))


def _name(value: str, what: str) -> str:
    if not value or "/" in value or value != value.strip():
        raise ApiError(422, f"{what} must be non-empty, without '/' or spaces at either end")
    return value


# What a ${vars.name} token inside a longer string can name (resolver.TOKEN_PATTERN)
_VAR_NAME = re.compile(r"^\w+(?:\.\w+)*$")


def _ref_name(kind: str, value: str) -> str:
    name = _name(value, "name")
    if kind == "vars" and not _VAR_NAME.match(name):
        raise ApiError(
            422,
            "A var's name is letters, digits and _ (dots between): ${vars.<name>} must match it",
        )
    return name


def _kind(kind: str) -> str:
    if kind not in REF_KINDS:
        raise ApiError(422, f"kind must be one of {', '.join(REF_KINDS)}")
    return kind


# -- rules ----------------------------------------------------------------------------------------


@router.post(
    "/api/rules/reorder",
    dependencies=EditorWrite,
    summary="Put every rule in a new order",
    response_model=m.Reordered,
    openapi_extra=_body_schema(m.Reorder),
    responses=_WRITE_ERRORS,
)
async def rules_reorder(request: Request) -> CompatJSONResponse:
    """`order` names every rule once. Audited as `rules.reorder`."""
    body = await _body(request, m.Reorder)

    def work(edit: _Edit) -> CompatJSONResponse:
        rules = edit.rules()
        by_id = {r.get("id"): r for r in rules if isinstance(r, dict)}
        if len(set(body.order)) != len(body.order) or set(body.order) != set(by_id):
            raise ApiError(422, "order must name every rule exactly once")
        edit.raw["rules"] = [by_id[rule_id] for rule_id in body.order]
        changed = edit.commit("rules.reorder", {"order": body.order})
        return edit.reply({"order": body.order}, changed)

    return await _write(request, work)


@router.post(
    "/api/rules",
    dependencies=EditorWrite,
    summary="Add a rule",
    status_code=201,
    response_model=m.RuleWritten,
    openapi_extra=_body_schema(m.RuleCreate),
    responses=_WRITE_ERRORS,
)
async def rules_create(request: Request) -> CompatJSONResponse:
    """At `position` (default the end). Audited as `rules.create`."""
    body = await _body(request, m.RuleCreate)

    def work(edit: _Edit) -> CompatJSONResponse:
        rule_id = body.rule.get("id")
        if not isinstance(rule_id, str):
            raise ApiError(422, "rule.id must be a string")
        _name(rule_id, "rule.id")
        if rule_id in FIXED_PATHS:
            raise ApiError(422, f"rule.id {rule_id!r} is a route under /api/rules: pick another")
        if any(isinstance(r, dict) and r.get("id") == rule_id for r in edit.rules()):
            raise ApiError(409, f"A rule {rule_id} exists already")
        rules = edit.rules()
        position = len(rules) if body.position is None else min(body.position, len(rules))
        rules.insert(position, body.rule)
        changed = edit.commit("rules.create", {"rule": rule_id})
        return edit.reply({"rule": edit.rule_view(position)}, changed, 201)

    return await _write(request, work)


@router.put(
    "/api/rules/{rule_id}",
    dependencies=EditorWrite,
    summary="Replace a rule",
    response_model=m.RuleWritten,
    openapi_extra=_body_schema(m.RuleReplace),
    responses=_WRITE_ERRORS,
)
async def rules_replace(request: Request, rule_id: str) -> CompatJSONResponse:
    """In its place. The id stays: a body's `id` must be the path's. Audited as
    `rules.replace`."""
    body = await _body(request, m.RuleReplace)

    def work(edit: _Edit) -> CompatJSONResponse:
        index = edit.find(rule_id)
        if body.rule.get("id", rule_id) != rule_id:
            raise ApiError(422, "rule.id must be the path's: a rule keeps its id")
        edit.rules()[index] = {"id": rule_id, **{k: v for k, v in body.rule.items() if k != "id"}}
        changed = edit.commit("rules.replace", {"rule": rule_id})
        return edit.reply({"rule": edit.rule_view(index)}, changed)

    return await _write(request, work)


@router.delete(
    "/api/rules/{rule_id}",
    dependencies=EditorWrite,
    summary="Delete a rule",
    response_model=m.RuleDeleted,
    responses=_WRITE_ERRORS,
)
async def rules_delete(request: Request, rule_id: str) -> CompatJSONResponse:
    """Audited as `rules.delete`."""

    def work(edit: _Edit) -> CompatJSONResponse:
        del edit.rules()[edit.find(rule_id)]
        changed = edit.commit("rules.delete", {"rule": rule_id})
        return edit.reply({"deleted": rule_id}, changed)

    return await _write(request, work)


# -- refs -----------------------------------------------------------------------------------------


@router.post(
    "/api/refs",
    dependencies=EditorWrite,
    summary="Add a ref",
    status_code=201,
    response_model=m.RefWritten,
    openapi_extra=_body_schema(m.RefCreate),
    responses=_WRITE_ERRORS,
)
async def refs_create(request: Request) -> CompatJSONResponse:
    """A condition or action block, a var, or a kind's meta. Audited as `refs.create`."""
    body = await _body(request, m.RefCreate)

    def work(edit: _Edit) -> CompatJSONResponse:
        kind = _kind(body.kind)
        name = _ref_name(kind, body.name)
        group = edit.group(kind, create=True)
        if name in group:
            raise ApiError(409, f"A ref {kind}.{name} exists already")
        group[name] = body.body
        changed = edit.commit("refs.create", {"ref": f"{kind}.{name}"})
        return edit.reply({"ref": edit.ref_view(kind, name)}, changed, 201)

    return await _write(request, work)


@router.put(
    "/api/refs/{kind}/{name}",
    dependencies=EditorWrite,
    summary="Replace a ref's body",
    response_model=m.RefWritten,
    openapi_extra=_body_schema(m.RefReplace),
    responses=_WRITE_ERRORS,
)
async def refs_replace(request: Request, kind: str, name: str) -> CompatJSONResponse:
    """Audited as `refs.replace`."""
    body = await _body(request, m.RefReplace)

    def work(edit: _Edit) -> CompatJSONResponse:
        group = edit.group(kind)
        if name not in group:
            raise ApiError(404, f"No ref {kind}.{name}")
        group[name] = body.body
        changed = edit.commit("refs.replace", {"ref": f"{kind}.{name}"})
        return edit.reply({"ref": edit.ref_view(kind, name)}, changed)

    return await _write(request, work)


@router.delete(
    "/api/refs/{kind}/{name}",
    dependencies=EditorWrite,
    summary="Delete a ref",
    response_model=m.RefDeleted,
    responses=_WRITE_ERRORS,
)
async def refs_delete(request: Request, kind: str, name: str) -> CompatJSONResponse:
    """Refused (422) while anything still uses it. Audited as `refs.delete`."""

    def work(edit: _Edit) -> CompatJSONResponse:
        group = edit.group(kind)
        if name not in group:
            raise ApiError(404, f"No ref {kind}.{name}")
        # The validator resolves rules only, so a ref that only another ref uses is checked here
        users = analysis.where_used(edit.raw).get(f"{kind}.{name}")
        if users and (users["rules"] or users["refs"]):
            where = [*(f"rule {u}" for u in users["rules"]), *users["refs"]]
            raise ApiError(422, f"{kind}.{name} is still used by {', '.join(where)}")
        del group[name]
        _drop_meta(edit, kind, name)
        if kind == "vars":
            _rename_instance_vars(edit, name, None)
        changed = edit.commit("refs.delete", {"ref": f"{kind}.{name}"})
        return edit.reply({"deleted": f"{kind}.{name}"}, changed)

    return await _write(request, work)


def _drop_meta(edit: _Edit, kind: str, name: str) -> None:
    meta = edit.group("meta").get(kind)
    if isinstance(meta, dict):
        meta.pop(name, None)


# -- the rewriting under rename, extract and inline -----------------------------------------------


def _map(node: Any, change: Callable[[Any], Any | None]) -> Any:
    """``node`` with each part ``change`` returns a replacement for replaced, outermost first.
    In a list, a ``$ref`` item replaced by a list is spliced in, as the resolver splices it."""
    found = change(node)
    if found is not None:
        return found
    if isinstance(node, dict):
        return {key: _map(value, change) for key, value in node.items()}
    if isinstance(node, list):
        out: list[Any] = []
        for item in node:
            new = _map(item, change)
            if isinstance(item, dict) and "$ref" in item and isinstance(new, list):
                out.extend(new)
            else:
                out.append(new)
        return out
    return node


def _rewrite_ref(old: str, new: str) -> Callable[[Any], Any | None]:
    def change(node: Any) -> Any | None:
        if isinstance(node, dict) and node.get("$ref") == old:
            return {**node, "$ref": new}
        return None

    return change


def _rewrite_var(old: str, new: str) -> Callable[[Any], Any | None]:
    """``${vars.old}`` to ``${vars.new}``, whole or embedded, as analysis reads a token"""

    def token(match: re.Match[str]) -> str:
        return f"${{vars.{new}}}" if match.group(1) == f"vars.{old}" else match.group(0)

    def change(node: Any) -> Any | None:
        if not isinstance(node, str) or "${" not in node:
            return None
        if node == f"${{vars.{old}}}":
            return f"${{vars.{new}}}"
        return TOKEN_PATTERN.sub(token, node)

    return change


def _apply(
    edit: _Edit, change: Callable[[Any], Any | None], kinds: tuple[str, ...] = BLOCK_KINDS
) -> tuple[list[dict[str, Any]], list[str]]:
    """Rewrite every rule, and every ref of ``kinds``; returns the changes and changed refs"""
    changes = []
    rules = edit.rules()
    for i, rule in enumerate(rules):
        new = _map(rule, change)
        if new != rule:
            changes.append({"rule": str(rule.get("id")), "before": rule, "after": new})
            rules[i] = new
    changed_refs = []
    for kind in kinds:
        group = edit.group(kind)
        for name, body in list(group.items()):
            new = _map(body, change)
            if new != body:
                group[name] = new
                changed_refs.append(f"{kind}.{name}")
    return changes, changed_refs


@router.post(
    "/api/refs/{kind}/{name}/rename",
    dependencies=EditorWrite,
    summary="Rename a ref and rewrite everything that uses it",
    response_model=m.Renamed,
    openapi_extra=_body_schema(m.RefRename),
    responses=_WRITE_ERRORS,
)
async def refs_rename(request: Request, kind: str, name: str) -> CompatJSONResponse:
    """A condition or action block (every `$ref` to it) or a var (every `${vars.name}`, and
    the instances' overrides), in one revision. Audited as `refs.rename`."""
    body = await _body(request, m.RefRename)

    def work(edit: _Edit) -> CompatJSONResponse:
        if kind not in (*BLOCK_KINDS, "vars"):
            raise ApiError(422, "Only conditions, actions and vars are renamed")
        new = _ref_name(kind, body.name)
        group = edit.group(kind)
        if name not in group:
            raise ApiError(404, f"No ref {kind}.{name}")
        if new == name:
            return edit.reply(
                {"ref": edit.ref_view(kind, name), "changed_rules": [], "changed_refs": []},
                False,
            )
        if new in group:
            raise ApiError(409, f"A ref {kind}.{new} exists already")
        # Renamed in place, so the group keeps its order
        edit.raw["refs"][kind] = {(new if k == name else k): v for k, v in group.items()}
        if kind == "vars":
            changes, changed_refs = _apply(edit, _rewrite_var(name, new), (*BLOCK_KINDS, "vars"))
            _rename_instance_vars(edit, name, new)
        else:
            changes, changed_refs = _apply(edit, _rewrite_ref(f"{kind}.{name}", f"{kind}.{new}"))
            meta = edit.group("meta").get(kind)
            if isinstance(meta, dict) and name in meta:
                meta[new] = meta.pop(name)
        changed = edit.commit("refs.rename", {"ref": f"{kind}.{name}", "to": f"{kind}.{new}"})
        return edit.reply(
            {
                "ref": edit.ref_view(kind, new),
                "changed_rules": [c["rule"] for c in changes],
                "changed_refs": changed_refs,
            },
            changed,
        )

    return await _write(request, work)


def _rename_instance_vars(edit: _Edit, old: str, new: str | None) -> None:
    """The instances' overrides of var ``old``: renamed to ``new``, or dropped for None"""
    instances = edit.raw.get("instances")
    if not isinstance(instances, dict):
        return
    for instance in instances.values():
        refs = instance.get("refs") if isinstance(instance, dict) else None
        overrides = refs.get("vars") if isinstance(refs, dict) else None
        if isinstance(refs, dict) and isinstance(overrides, dict) and old in overrides:
            refs["vars"] = {
                (new if k == old else k): v
                for k, v in overrides.items()
                if new is not None or k != old
            }


# A path as analysis gives it: the kind, then .key and [i] steps; an action run ends [from:to]
_PATH = re.compile(r"^(conditions|actions)((?:\.[^.\[\]]+|\[\d+\])*)(?:\[(\d+):(\d+)\])?$")
_STEP = re.compile(r"\.([^.\[\]]+)|\[(\d+)\]")


def _locate(rule: dict[str, Any], path: str) -> tuple[Any, Any, tuple[int, int] | None]:
    """(container, key, span) of the block at ``path`` in ``rule``; 422 when there is none"""
    match = _PATH.match(path)
    if match is None:
        raise ApiError(422, f"path {path!r} is not a conditions or actions path")
    container: Any = rule
    key: Any = match.group(1)
    for step in _STEP.finditer(match.group(2)):
        try:
            container = container[key]
        except (KeyError, IndexError, TypeError):
            raise ApiError(422, f"Nothing at {path} in rule {rule.get('id')}") from None
        key = step.group(1) if step.group(1) is not None else int(step.group(2))
    try:
        node = container[key]
    except (KeyError, IndexError, TypeError):
        raise ApiError(422, f"Nothing at {path} in rule {rule.get('id')}") from None
    span = None
    if match.group(3) is not None:
        span = (int(match.group(3)), int(match.group(4)))
        if not isinstance(node, list) or not 0 <= span[0] < span[1] <= len(node):
            raise ApiError(422, f"{path}: no such run of actions")
    elif not isinstance(node, dict | list) or (isinstance(node, dict) and "$ref" in node):
        raise ApiError(422, f"{path} is not a block that can become a ref")
    return container, key, span


@router.post(
    "/api/refactor/extract",
    dependencies=EditorWrite,
    summary="Extract a block of a rule into a new ref",
    response_model=m.Refactored,
    openapi_extra=_body_schema(m.Extract),
    responses=_WRITE_ERRORS,
)
async def refactor_extract(request: Request) -> CompatJSONResponse:
    """The block at `path` becomes the ref `<kind>.<name>` and a `$ref` to it; with
    `replace_copies`, every identical block in a rule too. `dry_run` previews the changes
    (validated, nothing written, no If-Match needed). Audited as `refs.extract`."""
    body = await _body(request, m.Extract)

    def work(edit: _Edit) -> CompatJSONResponse:
        index = edit.find(body.rule)
        rule = copy.deepcopy(edit.rules()[index])
        kind = body.path.split(".", 1)[0].split("[", 1)[0]
        container, key, span = _locate(rule, body.path)
        name = _name(body.name, "name")
        if name in edit.group(kind):
            raise ApiError(409, f"A ref {kind}.{name} exists already")
        ref = {"$ref": f"{kind}.{name}"}
        node = container[key]
        if span is not None:
            block: Any = node[span[0] : span[1]]
            node[span[0] : span[1]] = [ref]
        else:
            block = copy.deepcopy(node)
            # A whole action list becomes one $ref item, which the resolver splices back in
            container[key] = [ref] if isinstance(node, list) else ref
        before = copy.deepcopy(edit.rules())
        edit.rules()[index] = rule
        if body.replace_copies:
            _replace_copies(edit, kind, block, ref)
        # One entry per rule changed, however many of its blocks were replaced
        changes = [
            {"rule": str(old.get("id")), "before": old, "after": new}
            for old, new in zip(before, edit.rules(), strict=True)
            if old != new
        ]
        edit.group(kind, create=True)[name] = block
        return _refactored(edit, body.dry_run, "refs.extract", kind, name, block, changes, [])

    return await _write(request, work, need_match=not body.dry_run)


def _replace_copies(edit: _Edit, kind: str, block: Any, ref: dict[str, str]) -> None:
    """Every block in a rule's ``kind`` equal to ``block`` becomes a ``$ref`` to it"""

    def change(node: Any) -> Any | None:
        if node == block and isinstance(node, dict | list):
            return [ref] if isinstance(node, list) else dict(ref)
        return None

    rules = edit.rules()
    for i, rule in enumerate(rules):
        if kind in rule:
            rules[i] = {**rule, kind: _map(rule[kind], change)}


@router.post(
    "/api/refactor/inline",
    dependencies=EditorWrite,
    summary="Inline a ref into everything that uses it",
    response_model=m.Refactored,
    openapi_extra=_body_schema(m.Inline),
    responses=_WRITE_ERRORS,
)
async def refactor_inline(request: Request) -> CompatJSONResponse:
    """Every `$ref` to it becomes a copy of its body (an action list spliced in), and the ref
    goes unless `keep`. `dry_run` previews it (validated, nothing written, no If-Match
    needed). Audited as `refs.inline`."""
    body = await _body(request, m.Inline)

    def work(edit: _Edit) -> CompatJSONResponse:
        kind, name = body.kind, body.name
        group = edit.group(kind)
        if name not in group:
            raise ApiError(404, f"No ref {kind}.{name}")
        block = group[name]
        path = f"{kind}.{name}"

        def change(node: Any) -> Any | None:
            if isinstance(node, dict) and node.get("$ref") == path:
                return copy.deepcopy(block)
            return None

        if not body.keep:
            del group[name]
            _drop_meta(edit, kind, name)
        changes, changed_refs = _apply(edit, change)
        return _refactored(
            edit, body.dry_run, "refs.inline", kind, name, block, changes, changed_refs
        )

    return await _write(request, work, need_match=not body.dry_run)


def _refactored(
    edit: _Edit,
    dry_run: bool,
    action: str,
    kind: str,
    name: str,
    block: Any,
    changes: list[dict[str, Any]],
    changed_refs: list[str],
) -> CompatJSONResponse:
    if dry_run:
        changed, _ = edit.check()  # a preview is refused as the write would be
    else:
        changed = edit.commit(action, {"ref": f"{kind}.{name}"})
    return edit.reply(
        {
            "dry_run": dry_run,
            "ref": {"kind": kind, "name": name, "body": block},
            "changes": changes,
            "changed_refs": changed_refs,
        },
        changed,
    )


# -- revisions, export ----------------------------------------------------------------------------


@router.get(
    "/api/rules/revisions",
    dependencies=Viewer,
    summary="The ruleset's revisions, newest first",
    response_model=m.RevisionList,
    responses={**error_responses(503), **AUTH_ERRORS},
)
def revisions_list(
    request: Request,
    limit: int = Query(50, ge=0, description=f"At most {MAX_REVISIONS_LIMIT}"),
    offset: int = Query(0, ge=0, le=2**63 - 1),
) -> CompatJSONResponse:
    db = _state(request)
    limit = min(limit, MAX_REVISIONS_LIMIT)
    return CompatJSONResponse(
        {
            "total": db.revision_count(),
            "limit": limit,
            "offset": offset,
            "revisions": db.revisions(limit=limit, offset=offset),
        },
        headers={"Cache-Control": "no-store"},
    )


def _revision(db: StateDB, value: str) -> tuple[dict[str, Any], dict[str, Any]]:
    entry = db.revision_entry(int(value)) if _is_number(value) else None
    snapshot = db.revision_snapshot(int(value)) if entry is not None else None
    if entry is None or snapshot is None:
        raise ApiError(404, f"No revision {value}")
    return entry, snapshot


@router.get(
    "/api/rules/revisions/{revision}",
    dependencies=Viewer,
    summary="One revision: its ruleset, its text and its diff from the one before",
    response_model=m.RevisionOne,
    responses={**error_responses(404, 503), **AUTH_ERRORS},
)
def revisions_one(request: Request, revision: str) -> CompatJSONResponse:
    db = _state(request)
    entry, snapshot = _revision(db, revision)
    previous = db.revision_snapshot(entry["previous"]) if entry["previous"] else None
    diff = difflib.unified_diff(
        export_yaml(previous).splitlines(keepends=True) if previous is not None else [],
        export_yaml(snapshot).splitlines(keepends=True),
        f"revision {entry['previous']}",
        f"revision {entry['revision']}",
    )
    return CompatJSONResponse(
        {
            **entry,
            "ruleset": snapshot,
            "content": _revision_content(db, entry["revision"]) or "",
            "diff": "".join(diff),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/api/rules/revisions/{revision}/restore",
    dependencies=EditorWrite,
    summary="Make an earlier revision's ruleset the current one",
    response_model=m.Written,
    responses=_WRITE_ERRORS,
)
async def revisions_restore(request: Request, revision: str) -> CompatJSONResponse:
    """As a new revision, validated as any write. The whole revision comes back, its
    schedule too: one with no schedule clears it (unlike an import without the key). Audited
    as `rules.restore`."""

    def work(edit: _Edit) -> CompatJSONResponse:
        _, snapshot = _revision(edit.db, revision)
        edit.raw = snapshot
        changed = edit.commit("rules.restore", {"from": int(revision)}, source="restore")
        return edit.reply({}, changed)

    return await _write(request, work)


@router.get(
    "/api/rules/export",
    dependencies=Viewer,
    summary="The ruleset as rules.yml YAML",
    response_class=Response,
    responses={
        200: {
            "content": {"application/yaml": {"schema": {"type": "string"}}},
            "description": "rules, refs, vars and schedule; the ETag is the revision",
        },
        **error_responses(503),
        **AUTH_ERRORS,
    },
)
def rules_export(request: Request) -> Response:
    """What `qbt-rules rules export` writes; `POST /api/rules/import` takes it back."""
    revision, raw = _state(request).load_with_revision()
    text = export_yaml(raw if revision else {"rules": []})
    return Response(
        text,
        media_type="application/yaml",
        headers={
            "ETag": f'"{revision}"',
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="rules.yml"',
        },
    )
