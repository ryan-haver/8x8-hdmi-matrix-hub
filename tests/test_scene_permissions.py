"""P4: the pure permission check for scene effects.

The fixture ``scene_permissions_v1.json`` holds expected results worked out by
hand by another model family, from the rules in
``docs/api/MULTI_MATRIX_SCENE_PERMISSIONS_V1.md`` and without this code.
Change the rules and the fixture together, never the fixture to fit the code.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from hub.domain import scene_permissions
from hub.domain.scene_permissions import (
    Authority,
    Decision,
    Effect,
    EffectGroup,
    EffectNode,
    PermissionRequest,
    Principal,
    check_scene_permission,
)

pytestmark = pytest.mark.mock

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "scene_permissions_v1.json").read_text(encoding="utf-8")
)


def _node(node: dict[str, Any]) -> EffectNode:
    if node["kind"] == "group":
        return EffectGroup(tuple(_node(child) for child in node["effects"]))
    return Effect(node["kind"], node["device_id"])


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_independent_vectors(case):
    given = case["input"]
    principal, request = given["principal"], given["request"]
    decision = check_scene_permission(
        given["installation_id"],
        Authority(given["authority"]["mode"], given["authority"]["epoch"]),
        Principal(
            principal["installation_id"],
            principal["principal_id"],
            frozenset(principal["device_ids"]),
            principal["revoked"],
        ),
        PermissionRequest(
            request["installation_id"], request["authority_epoch"], tuple(_node(node) for node in request["effects"])
        ),
    )
    expected = case["expected"]
    assert decision == Decision(expected["outcome"], tuple(tuple(path) for path in expected["rejected_effects"]))
    assert decision.permitted is (expected["outcome"] == "permitted")


def test_every_rule_has_a_vector():
    assert {case["rule"] for case in CASES} == {1, 2, 3, 4, 5, 6, 7}


def test_very_deep_nesting_cannot_hide_an_effect():
    """A nested action must be refused, not end in a RecursionError."""
    effects: tuple[EffectNode, ...] = (Effect("route", "matrix-b"),)
    for _ in range(20_000):
        effects = (EffectGroup(effects),)
    decision = check_scene_permission(
        "install-a",
        Authority("standalone", 1),
        Principal("install-a", "caller", frozenset({"matrix-a"})),
        PermissionRequest("install-a", 1, effects),
    )
    assert decision.outcome == "policy_rejected"
    assert decision.rejected_effects == ((0,) * 20_001,)


def test_the_check_cannot_reach_a_device_or_storage():
    """Only these standard-library modules; anything that does I/O would be a new import."""
    tree = ast.parse(Path(scene_permissions.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported == {"__future__", "collections.abc", "dataclasses", "typing"}
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Import)]
