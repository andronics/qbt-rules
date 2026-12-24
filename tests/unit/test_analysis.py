"""The ref analysis (analysis.py) on small rulesets."""

from __future__ import annotations

from typing import Any

from qbt_rules import analysis

SEEDED = {"field": "info.ratio", "operator": ">=", "value": "${vars.ratio}"}
STOP = [{"type": "stop"}]
PAUSE = {"type": "pause", "reason": "x"}

RAW: dict[str, Any] = {
    "refs": {
        "vars": {"ratio": 2, "spare": 1},
        "conditions": {
            "seeded": SEEDED,
            "uses-seeded": {"all": [{"$ref": "conditions.seeded"}]},
            "orphan": {"field": "info.name", "operator": "==", "value": "z"},
            "orphan-child": {"all": [{"$ref": "conditions.orphan"}]},
        },
        "actions": {"pause-it": [PAUSE]},
    },
    "rules": [
        {"id": "r1", "conditions": {"all": [{"$ref": "conditions.uses-seeded"}]}, "actions": STOP},
        {"id": "r2", "conditions": {"all": [dict(SEEDED)]}, "actions": [PAUSE, {"type": "stop"}]},
        {"id": "r3", "conditions": {"all": [{"$ref": "conditions.missing"}]}, "actions": STOP},
    ],
}


def test_where_used_lists_rules_and_refs() -> None:
    used = analysis.where_used(RAW)
    assert used["conditions.uses-seeded"] == {"rules": ["r1"], "refs": []}
    assert used["conditions.seeded"] == {"rules": [], "refs": ["conditions.uses-seeded"]}
    assert used["vars.ratio"]["rules"] == ["r2"]
    assert used["vars.ratio"]["refs"] == ["conditions.seeded"]


def test_unused_follows_refs_that_rules_reach_and_not_those_only_unused_refs_use() -> None:
    # seeded is reached through uses-seeded; pause-it is used by no rule
    assert analysis.unused(RAW) == [
        "actions.pause-it",
        "conditions.orphan",
        "conditions.orphan-child",
        "vars.spare",
    ]


def test_undefined_refs_are_reported_with_their_rules() -> None:
    assert analysis.undefined(RAW) == [{"ref": "conditions.missing", "rules": ["r3"]}]


def test_inline_copies_find_a_block_and_a_run_of_actions() -> None:
    copies = analysis.inline_copies(RAW)
    assert {"rule": "r2", "path": "conditions.all[0]", "ref": "conditions.seeded"} in copies
    assert {"rule": "r2", "path": "actions[0:1]", "ref": "actions.pause-it"} in copies


def test_repeated_blocks_ignore_refs_and_report_the_outermost() -> None:
    block = {
        "all": [
            {"field": "a", "operator": "==", "value": 1},
            {"field": "b", "operator": "==", "value": 2},
        ]
    }
    raw = {"rules": [{"id": f"r{i}", "conditions": dict(block), "actions": STOP} for i in range(2)]}
    [found] = analysis.repeated_blocks(raw)
    assert found["count"] == 2
    assert found["rules"] == ["r0", "r1"]
    assert found["block"] == block


def test_a_block_that_is_already_a_ref_is_not_repeated() -> None:
    raw = {
        "refs": {"conditions": {"c": SEEDED}},
        "rules": [
            {
                "id": f"r{i}",
                "conditions": {"all": [dict(SEEDED), {"field": f"f{i}", "operator": "=="}]},
            }
            for i in range(2)
        ],
    }
    assert analysis.repeated_blocks(raw) == []


def test_order_check_finds_a_rule_an_earlier_stop_takes_over() -> None:
    cond = {"all": [{"field": "info.state", "operator": "==", "value": "x"}]}
    raw = {
        "rules": [
            {"id": "first", "stop_on_match": True, "conditions": cond, "actions": STOP},
            {"id": "second", "conditions": dict(cond), "actions": STOP},
            {"id": "other", "conditions": {"all": []}, "actions": STOP},
        ]
    }
    [found] = analysis.order_check(raw)
    assert (found["rule"], found["shadowed_by"]) == ("second", "first")


def test_order_check_respects_contexts_and_disabled_rules() -> None:
    cond = {"all": [{"field": "info.state", "operator": "==", "value": "x"}]}
    raw = {
        "rules": [
            {"id": "a", "stop_on_match": True, "context": "one", "conditions": cond},
            {"id": "b", "conditions": dict(cond)},  # no context: runs where a does not
            {"id": "c", "context": ["one"], "conditions": dict(cond)},  # shadowed
            {"id": "d", "context": "one", "enabled": False, "conditions": dict(cond)},
        ]
    }
    assert [f["rule"] for f in analysis.order_check(raw)] == ["c"]


def test_a_catch_all_stop_shadows_every_later_rule() -> None:
    raw = {
        "rules": [
            {"id": "all", "stop_on_match": True, "conditions": {}},
            {"id": "later", "conditions": {"all": [{"field": "a", "operator": "==", "value": 1}]}},
        ]
    }
    assert analysis.order_check(raw)[0]["shadowed_by"] == "all"


def test_a_var_name_with_a_dot_is_read_whole() -> None:
    raw = {"refs": {"vars": {"a.b": 1}}, "rules": [{"id": "r", "conditions": {"v": "${vars.a.b}"}}]}
    assert analysis.where_used(raw)["vars.a.b"]["rules"] == ["r"]
    assert analysis.unused(raw) == []


def test_a_hyphenated_variable_used_as_a_whole_value_is_used() -> None:
    # The resolver substitutes a whole-string ${vars.min-ratio} whatever the name holds;
    # only an embedded token is limited to word characters
    raw: dict[str, Any] = {
        "refs": {"vars": {"min-ratio": 2}},
        "rules": [
            {
                "id": "r",
                "conditions": {"all": [{"field": "info.ratio", "value": "${vars.min-ratio}"}]},
            }
        ],
    }
    assert analysis.unused(raw) == []
    assert analysis.undefined(raw) == []
    assert analysis.where_used(raw)["vars.min-ratio"]["rules"] == ["r"]
