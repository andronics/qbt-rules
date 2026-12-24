"""Server-side analysis of the reusable references (records 0008 point 4 and 0011).

Pure functions over the ruleset as the state database assembles it (the dict rules.yml gives):
where each ref is used, which are unused, blocks written inline that a ref already holds,
blocks repeated across rules that could become one, and rules an earlier rule shadows.
Nothing here reads or writes the database; the route (api_studio.py) passes the ruleset in.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from qbt_rules.resolver import TOKEN_PATTERN, RuleResolver

# The groups a rule can $ref into, as the resolver knows them
BLOCK_KINDS = ("conditions", "actions")
# A condition group's keys: a single-key dict with one of these is a block worth naming
_GROUP_KEYS = ("all", "any", "none")


def _canon(node: Any) -> str:
    return json.dumps(node, sort_keys=True, ensure_ascii=False)


def _refs_in(node: Any) -> Iterator[str]:
    """Every ``$ref`` path under ``node``"""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            yield ref
        for value in node.values():
            yield from _refs_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _refs_in(item)


def _vars_in(node: Any) -> Iterator[str]:
    """Every ``${vars.name}`` under ``node`` (the name, without a nested path)"""
    if isinstance(node, dict):
        for value in node.values():
            yield from _vars_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _vars_in(item)
    elif isinstance(node, str):
        # A string that is one whole token is read as everything between ${ and } (so a name may
        # hold a hyphen); a token embedded in a longer string only matches TOKEN_PATTERN. This
        # is the split the resolver makes in _substitute_tokens.
        if node.startswith("${") and node.endswith("}") and node.count("${") == 1:
            paths = [node[2:-1]]
        else:
            paths = [match.group(1) for match in TOKEN_PATTERN.finditer(node)]
        for path in paths:
            head, _, name = path.partition(".")
            if head == "vars" and name:
                yield name  # the whole rest, as the resolver reads it (a name may hold dots)


def _uses(node: Any) -> set[str]:
    """The refs and variables under ``node``, as ``kind.name`` paths"""
    return set(_refs_in(node)) | {f"vars.{v}" for v in _vars_in(node)}


def _group(raw: dict[str, Any], kind: str) -> dict[str, Any]:
    group = (raw.get("refs") or {}).get(kind)
    return group if isinstance(group, dict) else {}


def _rules(raw: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in raw.get("rules") or [] if isinstance(r, dict) and "id" in r]


def _walk(
    node: Any, path: str, parents: tuple[str, ...] = ()
) -> Iterator[tuple[str, Any, tuple[str, ...]]]:
    """Every node under ``node`` with its path and the canonical forms of the dicts and lists
    above it; a ``$ref`` node is not entered"""
    yield path, node, parents
    if isinstance(node, dict) and "$ref" not in node:
        below = (*parents, _canon(node))
        for key, value in node.items():
            yield from _walk(value, f"{path}.{key}", below)
    elif isinstance(node, list):
        below = (*parents, _canon(node))
        for i, value in enumerate(node):
            yield from _walk(value, f"{path}[{i}]", below)


def where_used(raw: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
    """For each defined condition, action and var: the rules and refs that use it"""
    used: dict[str, dict[str, list[str]]] = {}
    for kind in (*BLOCK_KINDS, "vars"):
        for name in _group(raw, kind):
            used[f"{kind}.{name}"] = {"rules": [], "refs": []}
    for rule in _rules(raw):
        for ref in sorted(_uses(rule)):
            if ref in used:
                used[ref]["rules"].append(rule["id"])
    for kind in (*BLOCK_KINDS, "vars"):
        for name, body in _group(raw, kind).items():
            here = f"{kind}.{name}"
            for ref in sorted(_uses(body)):
                if ref in used and ref != here:
                    used[ref]["refs"].append(here)
    return used


def undefined(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """``$ref`` paths and variables that rules use and nothing defines"""
    defined = {f"{kind}.{name}" for kind in (*BLOCK_KINDS, "vars") for name in _group(raw, kind)}
    found: dict[str, list[str]] = {}
    for rule in _rules(raw):
        for ref in sorted(_uses(rule)):
            if ref not in defined:
                found.setdefault(ref, []).append(rule["id"])
    return [{"ref": ref, "rules": ids} for ref, ids in sorted(found.items())]


def unused(raw: dict[str, Any]) -> list[str]:
    """Refs no rule reaches, directly or through another ref that a rule reaches"""
    used = where_used(raw)
    reached: set[str] = set()
    frontier = [ref for ref, users in used.items() if users["rules"]]
    while frontier:
        ref = frontier.pop()
        if ref in reached:
            continue
        reached.add(ref)
        kind, _, name = ref.partition(".")
        frontier.extend(nxt for nxt in _uses(_group(raw, kind).get(name)) if nxt in used)
    return sorted(ref for ref in used if ref not in reached)


def _inside(path: str, outer: str) -> bool:
    return path.startswith(outer) and path[len(outer) :][:1] in (".", "[")


def inline_copies(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Blocks a rule spells out that a ref of the same kind already holds, outermost only; an
    action ref's list also matches a run of a rule's actions (the path then has ``[from:to]``)"""
    found = []
    for rule in _rules(raw):
        for kind in BLOCK_KINDS:
            if kind not in rule:
                continue
            group = _group(raw, kind)
            bodies = {_canon(body): name for name, body in group.items() if body}
            matched: list[str] = []
            for path, node, _ in _walk(rule[kind], kind):
                if any(_inside(path, outer) for outer in matched):
                    continue
                if isinstance(node, dict | list) and (name := bodies.get(_canon(node))):
                    found.append({"rule": rule["id"], "path": path, "ref": f"{kind}.{name}"})
                    matched.append(path)
                elif kind == "actions" and isinstance(node, list):
                    for name, body in group.items():
                        if not (isinstance(body, list) and 0 < len(body) < len(node)):
                            continue
                        for start in range(len(node) - len(body) + 1):
                            if node[start : start + len(body)] == body:
                                span = f"{path}[{start}:{start + len(body)}]"
                                found.append(
                                    {"rule": rule["id"], "path": span, "ref": f"actions.{name}"}
                                )
    return found


def _candidate(node: Any, kind: str) -> bool:
    if not isinstance(node, dict) or "$ref" in node:
        return False
    if kind == "conditions" and any(key in node for key in _GROUP_KEYS):
        return True
    return len(node) >= 2


def repeated_blocks(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Identical condition or action blocks written in two or more places, not already a ref,
    outermost only: a block whose every copy sits inside a repeated bigger block is left out"""
    ref_bodies = {
        kind: {_canon(body) for body in _group(raw, kind).values() if body} for kind in BLOCK_KINDS
    }
    seen: dict[tuple[str, str], list[tuple[str, str, tuple[str, ...]]]] = {}
    for rule in _rules(raw):
        for kind in BLOCK_KINDS:
            if kind not in rule:
                continue
            for path, node, parents in _walk(rule[kind], kind):
                if _candidate(node, kind):
                    key = _canon(node)
                    if key not in ref_bodies[kind]:
                        seen.setdefault((kind, key), []).append((rule["id"], path, parents))
    repeated = {key: found for key, found in seen.items() if len(found) > 1}
    out = []
    for (kind, key), found in repeated.items():
        above = [
            {p for p in parents if (kind, p) in repeated and p != key} for _, _, parents in found
        ]
        if set.intersection(*above):
            continue
        out.append(
            {
                "kind": kind,
                "count": len(found),
                "rules": sorted({rule for rule, _, _ in found}),
                "locations": [{"rule": rule, "path": path} for rule, path, _ in found],
                "block": json.loads(key),
            }
        )
    return sorted(out, key=lambda b: (-b["count"], _canon(b["block"])))


def _contexts(rule: dict[str, Any]) -> set[str] | None:
    """The contexts a rule runs in; None when it has no requirement (runs in every one)"""
    value = rule.get("context")
    if value in (None, "", []):
        return None
    return {str(c) for c in (value if isinstance(value, list) else [value])}


def order_check(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Rules that never see a torrent because an earlier ``stop_on_match`` rule takes it first:
    the earlier rule is enabled, runs wherever the later one does, and its resolved conditions
    are the later one's, or none at all (it matches every torrent)"""
    resolver = RuleResolver(
        raw.get("refs") or {}, instances=raw.get("instances"), warn_ref_siblings=False
    )
    rules = _rules(raw)
    conditions: list[Any] = []
    for rule in rules:
        try:
            conditions.append(resolver.resolve_rule(rule).get("conditions") or {})
        except Exception:
            conditions.append(None)  # a rule that does not resolve is the validator's to report
    found = []
    for i, later in enumerate(rules):
        if conditions[i] is None or not later.get("enabled", True):
            continue
        later_ctx = _contexts(later)
        for j in range(i):
            earlier = rules[j]
            if conditions[j] is None or not earlier.get("stop_on_match", False):
                continue
            if not earlier.get("enabled", True):
                continue
            earlier_ctx = _contexts(earlier)
            if earlier_ctx is not None and (later_ctx is None or not later_ctx <= earlier_ctx):
                continue
            everything = conditions[j] == {}
            if everything or _canon(conditions[j]) == _canon(conditions[i]):
                what = "matches every torrent" if everything else "has the same conditions"
                found.append(
                    {
                        "rule": later["id"],
                        "shadowed_by": earlier["id"],
                        "reason": f"{earlier['id']} stops on match, runs wherever this rule "
                        f"does and {what}, so this rule may never see a torrent",
                    }
                )
                break
    return found


def analyse(raw: dict[str, Any]) -> dict[str, Any]:
    """The whole analysis of a ruleset, as GET /api/analysis/refs serves it"""
    return {
        "where_used": where_used(raw),
        "undefined": undefined(raw),
        "unused": unused(raw),
        "inline_copies": inline_copies(raw),
        "repeated_blocks": repeated_blocks(raw),
        "order_check": order_check(raw),
    }
