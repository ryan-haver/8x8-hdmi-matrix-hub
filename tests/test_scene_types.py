"""The shared scene types hash like the contract's vectors and cover every outcome."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, get_args

import pytest

from hub.domain.scene_permissions import EFFECT_KINDS
from hub.domain.scene_types import (
    STATE_OF_OUTCOME,
    Connection,
    DeviceObservation,
    Outcome,
    PlannedStep,
    Policy,
    Port,
    PortRef,
    Route,
    RunScene,
    Scene,
    ScenePlan,
    SetLayout,
    ShowSource,
    Topology,
    TopologyDevice,
    Wait,
    revision_of,
)

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures/multi_matrix/contract_v1.json").read_text(encoding="utf-8")
)
REVISIONS = {vector["id"]: vector for vector in VECTORS["revisions"]}
IN, OUT = PortRef("matrix-a", "in-1"), PortRef("matrix-a", "out-1")


def topology(projection: dict[str, Any]) -> Topology:
    def ref(end: dict[str, str]) -> PortRef:
        return PortRef(end["device_id"], end["port_id"])

    return Topology(
        projection["installation_id"],
        projection["policy_revision"],
        tuple(
            TopologyDevice(
                device["device_id"],
                device["model_id"],
                frozenset(name for name, flag in device["capabilities"].items() if flag),
                tuple(Port(port["port_id"], port["direction"], port["number"]) for port in device["ports"]),
                frozenset(name for name, flag in device["capabilities"].items() if not flag),
            )
            for device in projection["devices"]
        ),
        tuple(
            Connection(cable["connection_id"], ref(cable["from"]), ref(cable["to"]))
            for cable in projection["connections"]
        ),
    )


@pytest.mark.parametrize(
    "name", ["topology_baseline", "observation_and_collection_order", "verified_capability_changed"]
)
def test_topology_revision_matches_the_contract(name: str):
    vector = REVISIONS[name]
    assert topology(vector["projection"]).revision == vector["expected"]["revision"]


@pytest.mark.parametrize("name", ["scene_step_order_baseline", "scene_step_order_changed"])
def test_canonical_hash_matches_the_scene_vectors(name: str):
    vector = REVISIONS[name]
    projection = vector["projection"]
    ordered = {
        **projection,
        "device_ids": sorted(projection["device_ids"]),
        "dependency_ids": sorted(projection["dependency_ids"]),
    }
    assert revision_of(ordered) == vector["expected"]["revision"]


def test_a_route_has_the_contract_projection():
    assert Route(IN, OUT).projection() == REVISIONS["scene_step_order_baseline"]["projection"]["steps"][0]


@pytest.mark.parametrize("value", [1.5, -1, 2**53, "\u00e9", {"\u00e9": 1}, {1: 1}, (1,), [{"a": 0.5}]])
def test_values_without_a_canonical_form_are_refused(value: object):
    with pytest.raises(ValueError):
        revision_of(value)


def test_scene_revision_covers_what_it_does_and_not_its_name():
    scene = Scene("s", "install-a", "Movie", "local", frozenset({"matrix-a"}), frozenset(), (Route(IN, OUT),))
    assert replace(scene, name="Film", scene_id="t").revision == scene.revision
    others = [
        replace(scene, scope="global"),
        replace(scene, dependency_ids=frozenset({"x"})),
        *(
            replace(scene, steps=(step,))
            for step in (
                SetLayout(OUT, "quad"), SetLayout(OUT, "single", IN), ShowSource(OUT, IN),
                ShowSource(OUT, IN, ("cable",)), Wait(500), Wait(501), RunScene("x"),
            )
        ),
    ]
    assert len({scene.revision, *(other.revision for other in others)}) == len(others) + 1


def test_request_digest_ignores_only_the_expiry():
    plan = ScenePlan(
        "install-a", "s", "r", (("b", "2"), ("a", "1")), "t", "p", 1, "me",
        datetime(2026, 1, 1, tzinfo=UTC), (PlannedStep("1", Route(IN, OUT)),), frozenset({OUT}), frozenset(),
    )
    same = replace(
        plan, expires_at=datetime(2027, 1, 1, tzinfo=UTC), dependency_revisions=(("a", "1"), ("b", "2"))
    )
    assert same.request_digest == plan.request_digest
    changes: list[dict[str, Any]] = [
        {"installation_id": "x"}, {"scene_id": "x"}, {"scene_revision": "x"}, {"dependency_revisions": ()},
        {"topology_revision": "x"}, {"policy_revision": "x"}, {"authority_epoch": 2}, {"principal_id": "x"},
        {"steps": ()}, {"shared": frozenset({PortRef("other", "out")})},
    ]
    assert len({plan.request_digest, *(replace(plan, **change).request_digest for change in changes)}) == 11
    upstream = [PortRef("b", "out"), PortRef("c", "out")]
    assert replace(plan, shared=frozenset(reversed(upstream))).request_digest == revision_of({
        **plan.basis.projection(), "steps": [step.projection() for step in plan.steps],
        "depends_on": [port.projection() for port in upstream],
    })


def test_policy_revision_changes_with_each_list():
    policies = [
        Policy(),
        Policy(private_sources=frozenset({OUT})),
        Policy(capture_inputs=frozenset({OUT})),
        Policy(protected_inputs=frozenset({OUT})),
    ]
    assert len({policy.revision for policy in policies}) == 4


def test_every_outcome_of_a_finished_step_has_a_state():
    assert set(STATE_OF_OUTCOME) == set(get_args(Outcome)) - {"accepted"}
    contract = {vector["expected"]["outcome"] for vector in VECTORS["receipts"]}
    assert contract <= set(get_args(Outcome))


def test_commands_need_effects_the_permission_check_knows():
    assert {Route(IN, OUT).effect.kind, SetLayout(OUT, "quad").effect.kind} <= EFFECT_KINDS


def test_a_device_with_contradicting_fields_is_refused():
    one, two = Port("a", "input", 1), Port("b", "input", 1)
    for ports in ((one, two), (one, replace(two, port_id="a", number=2))):
        with pytest.raises(ValueError):
            TopologyDevice("matrix-a", "model", frozenset(), ports)
    with pytest.raises(ValueError):
        TopologyDevice("matrix-a", "model", frozenset({"route"}), (), frozenset({"route"}))
    for direction, number in (("sideways", 1), ("input", 0), ("input", True)):
        with pytest.raises(ValueError):
            Port("a", direction, number)  # type: ignore[arg-type]


def test_a_topology_with_double_ids_or_impossible_cables_is_refused():
    good = topology(REVISIONS["topology_baseline"]["projection"])
    cable = good.connections[0]
    impossible = [
        Connection("other", cable.destination, cable.source),
        Connection("other", PortRef("nowhere", "x"), cable.destination),
        Connection("other", cable.source, PortRef(cable.destination.device_id, "x")),
        cable,
    ]
    for extra in impossible:
        with pytest.raises(ValueError):
            replace(good, connections=(*good.connections, extra))
    with pytest.raises(ValueError):
        replace(good, devices=(*good.devices, good.devices[0]))


@pytest.mark.parametrize(
    "build",
    [
        lambda: Route(PortRef("matrix-b", IN.port_id), OUT),
        lambda: SetLayout(OUT, "single", PortRef("matrix-b", IN.port_id)),
        lambda: SetLayout(OUT, "single"),
        lambda: SetLayout(OUT, "quad", IN),
        lambda: SetLayout(OUT, "triple"),
        lambda: Wait(-1),
        lambda: Wait(0.5),
        lambda: PlannedStep("1", Route(IN, OUT), 5),
        lambda: PlannedStep("1", None, -1),
        lambda: PlannedStep("1", None, True),
        lambda: Wait(2**53),
    ],
)
def test_a_command_that_would_lose_something_in_its_hash_is_refused(build: Any):
    with pytest.raises(ValueError):
        build()


@pytest.mark.parametrize("wrong", ["", "Matrix-A", "matrix a", "http://admin:secret@matrix", "a" * 65])
def test_a_text_that_is_no_id_never_gets_into_a_topology(wrong: str):
    good = topology(REVISIONS["topology_baseline"]["projection"])
    for build in (
        lambda: PortRef(wrong, "in-1"),
        lambda: PortRef("matrix-a", wrong),
        lambda: Port(wrong, "input", 1),
        lambda: replace(good.devices[0], device_id=wrong),
        lambda: replace(good.devices[0], model_id=wrong),
        lambda: TopologyDevice("matrix-a", "model", frozenset({wrong}), ()),
        lambda: ShowSource(OUT, IN, (wrong,)),
        lambda: replace(good.connections[0], connection_id=wrong),
        lambda: replace(good, installation_id=wrong),
        lambda: replace(good, policy_revision=wrong),
    ):
        with pytest.raises(ValueError) as refused:
            build()
        assert "secret" not in str(refused.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"device_ids": frozenset({"matrix-a", "matrix-b"})},
        {"device_ids": frozenset()},
        {"scope": "global", "device_ids": frozenset()},
        {"scope": "everywhere"},
        {"device_ids": frozenset({"Matrix A"})},
        {"dependency_ids": frozenset({"bad id"})},
        {"steps": (RunScene("bad id"),)},
        {"installation_id": ""},
    ],
)
def test_an_invalid_scene_has_no_revision(changes: dict[str, Any]):
    good = Scene("s", "install-a", "Movie", "local", frozenset({"matrix-a"}), frozenset(), (Route(IN, OUT),))
    assert good.revision
    with pytest.raises(ValueError):
        _ = replace(good, **changes).revision


def test_times_are_utc():
    for wrong in (datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1)))):
        with pytest.raises(ValueError):
            DeviceObservation("matrix-a", wrong)
        with pytest.raises(ValueError):
            ScenePlan("install-a", "s", "r", (), "t", "p", 1, "me", wrong, (), frozenset(), frozenset())
