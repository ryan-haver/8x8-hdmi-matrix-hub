"""3A: the scene planner follows the section "Planning" of ``MULTI_MATRIX_SCENE_ENGINE_V1.md``.

Pictures are judged by the simulated rig (``tests/sim/matrix_rig.py``), which knows
nothing about the planner: the steps of a plan are done on it in every order that
the plan allows, and the sinks are looked at after each one.
"""

from __future__ import annotations

import ast
import itertools
import json
import random
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from hub.domain import scene_plan
from hub.domain.scene_permissions import Authority, Principal
from hub.domain.scene_plan import MAX_ACTIONS, MAX_WATCHED_STEPS, plan_scene
from hub.domain.scene_types import (
    Connection,
    DeviceObservation,
    PlannedStep,
    Policy,
    Port,
    PortRef,
    Route,
    RunScene,
    Scene,
    SceneAction,
    ScenePlan,
    SceneRefusedError,
    SetLayout,
    ShowSource,
    Topology,
    TopologyDevice,
    Wait,
)

from .sim.matrix_rig import KINDS, LayoutRequest, MatrixRig
from .sim.multi_matrix_harness import PortRef as RigPort
from .sim.multi_matrix_harness import RouteRequest

pytestmark = pytest.mark.mock

MAPS: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "matrix_rig_v1.json").read_text(encoding="utf-8")
)["maps"]
#: Boxes that no step can set, before and behind the matrices. "split" has one input, "box" two.
MAPS["boxes"] = {
    "installation_id": "install-a",
    "topology_revision": "rev-1",
    "devices": [
        *({"id": name, "kind": "source"} for name in ("console-1", "console-2", "pc-1", "pc-2")),
        *({"id": name, "kind": "bk"} for name in ("bk-a", "bk-b")),
        {"id": "mv-a", "kind": "multiview"},
        *({"id": name, "kind": "split"} for name in ("split-a", "split-b")),
        {"id": "box-a", "kind": "box"},
        *({"id": name, "kind": "sink"} for name in ("capture-a", "monitor-a")),
    ],
    "cables": [
        {"from": start.split("/"), "to": end.split("/")}
        for start, end in (
            ("console-1/out", "split-a/in1"),
            ("split-a/out1", "bk-a/in1"),
            ("split-a/out2", "mv-a/in1"),
            ("console-2/out", "bk-a/in2"),
            ("pc-1/out", "bk-a/in3"),
            ("pc-2/out", "mv-a/in2"),
            ("bk-a/out1", "box-a/in1"),
            ("bk-a/out2", "box-a/in2"),
            ("box-a/out1", "bk-b/in1"),
            ("box-a/out2", "monitor-a/in2"),
            ("bk-a/out3", "bk-b/in2"),
            ("mv-a/out1", "bk-b/in3"),
            ("mv-a/out2", "monitor-a/in1"),
            ("bk-b/out1", "capture-a/in1"),
            ("bk-b/out2", "split-b/in1"),
            ("split-b/out1", "capture-a/in2"),
            ("split-b/out2", "monitor-a/in3"),
        )
    ],
}
#: The number of inputs of each kind of box. In the rig a box is a retro switch that nobody can observe.
BOXES = {"split": 1, "box": 2}
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
CAPABILITY = {"bk": "route", "retro": "route", "multiview": "layout"}


def port(name: str) -> PortRef:
    return PortRef(*name.split("/"))


def ports(*names: str) -> frozenset[PortRef]:
    return frozenset(port(name) for name in names)


def route(source: str, destination: str) -> Route:
    return Route(port(source), port(destination))


def single(shown: str, output: str) -> SetLayout:
    return SetLayout(port(output), "single", port(shown))


def quad(output: str) -> SetLayout:
    return SetLayout(port(output), "quad")


def show(source: str, destination: str, *via: str) -> ShowSource:
    return ShowSource(port(source), port(destination), via)


def scene(*steps: SceneAction, scene_id: str = "main", **changes: Any) -> Scene:
    nested = frozenset(step.scene_id for step in steps if isinstance(step, RunScene))
    everything = frozenset({"bk-a", "bk-b", "retro-a", "mv-a"})
    return replace(Scene(scene_id, "install-a", "A name", "global", everything, nested, steps), **changes)


class Home:
    """One map of the rig as the planner sees it, with the rig beside it."""

    def __init__(self, name: str = "bench", policy: Policy | None = None) -> None:
        self.map = MAPS[name]
        self.kinds = {device["id"]: device["kind"] for device in self.map["devices"]}
        self.rig = MatrixRig({
            **self.map,
            "devices": [{**item, "kind": "retro"} if item["kind"] in BOXES else item for item in self.map["devices"]],
        })
        self.do(*next(self.box_settings()))
        self.policy = policy or Policy()
        self.topology = Topology(
            "install-a",
            self.policy.revision,
            tuple(self._device(device_id, kind) for device_id, kind in self.kinds.items()),
            tuple(
                Connection(f"cable-{number}", PortRef(*cable["from"]), PortRef(*cable["to"]))
                for number, cable in enumerate(self.map["cables"])
            ),
        )

    @staticmethod
    def _device(device_id: str, kind: str) -> TopologyDevice:
        inputs, outputs = KINDS["retro" if kind in BOXES else kind]
        if kind in BOXES:
            inputs = {name: number for name, number in inputs.items() if number <= BOXES[kind]}
        return TopologyDevice(
            device_id,
            kind,
            frozenset({CAPABILITY[kind]} if kind in CAPABILITY else ()),
            (
                *(Port(name, "input", number) for name, number in inputs.items()),
                *(Port(name, "output", number) for name, number in outputs.items()),
            ),
        )

    def box_settings(self) -> Iterator[list[Route | SetLayout]]:
        """Everything that the boxes could be showing on their first two outputs, one setting after another."""
        outputs = [
            [route(f"{name}/in{shown}", f"{name}/out{number}") for shown in range(1, BOXES[kind] + 1)]
            for name, kind in self.kinds.items()
            if kind in BOXES
            for number in (1, 2)
        ]
        return map(list, itertools.product(*outputs))

    def with_policy(self, policy: Policy) -> Home:
        self.policy = policy
        self.topology = replace(self.topology, policy_revision=policy.revision)
        return self

    def do(self, *commands: Route | SetLayout) -> Home:
        """Change the devices themselves, without the planner."""
        for command in commands:
            output = RigPort(command.output.device_id, command.output.port_id)
            if isinstance(command, Route):
                source = RigPort(command.source.device_id, command.source.port_id)
                outcome = self.rig.route(RouteRequest("install-a", "rev-1", command.device_id, source, output))
            else:
                shown = RigPort(command.input.device_id, command.input.port_id) if command.input else None
                outcome = self.rig.set_layout(
                    LayoutRequest("install-a", "rev-1", command.device_id, output, command.mode, shown)
                )
            assert outcome == "applied"
        return self

    def observations(self) -> list[DeviceObservation]:
        result = []
        for device_id, inputs in self.rig.routes().items():
            if self.kinds[device_id] in BOXES:
                continue
            routes = {
                PortRef(device_id, f"out{number}"): PortRef(device_id, f"in{shown}")
                for number, shown in enumerate(inputs, 1)
            }
            result.append(DeviceObservation(device_id, NOW, routes=routes))
        for device_id, layouts in self.rig.layouts().items():
            result.append(DeviceObservation(device_id, NOW, layouts={
                PortRef(device_id, output): SetLayout(
                    PortRef(device_id, output), layout.mode, PortRef(device_id, layout.input) if layout.input else None
                )
                for output, layout in layouts.items()
            }))
        return result

    def plan(self, *steps: SceneAction, **changes: Any) -> ScenePlan:
        given: dict[str, Any] = {
            "topology": self.topology,
            "policy": self.policy,
            "scenes": [scene(*steps)],
            "observations": self.observations(),
            "authority": Authority("standalone", 7),
            "principal": Principal("install-a", "caller", frozenset({"bk-a", "bk-b", "retro-a", "mv-a"})),
            "now": NOW,
            "valid_for": timedelta(seconds=30),
        }
        return plan_scene("main", **{**given, **changes})

    def refusal(self, *steps: SceneAction, **changes: Any) -> tuple[str, str | None]:
        with pytest.raises(SceneRefusedError) as caught:
            self.plan(*steps, **changes)
        return caught.value.outcome, caught.value.subject

    def picture(self, sink: PortRef) -> Any:
        return self.rig.picture(RigPort(sink.device_id, sink.port_id))

    def exposed(self) -> set[PortRef]:
        """The capture inputs that show a private picture now."""
        private = {source.device_id for source in self.policy.private_sources}
        return {sink for sink in self.policy.capture_inputs if private & set(_tiles(self.picture(sink)))}

    def harmed_by(self, done: Iterable[Any], start: list[Route | SetLayout], *, excused: bool = False) -> bool:
        """Whether these steps, done from the start state, harm a sink with any setting of the boxes.

        ``excused`` leaves out capture inputs that were exposed at the start already.
        """
        steps = [command for command in done if not isinstance(command, Wait)]
        for setting in self.box_settings():
            self.do(*start, *setting)
            pictures = {sink: self.picture(sink) for sink in self.policy.protected_inputs}
            already = self.exposed() if excused else set()
            self.do(*steps)
            if self.exposed() - already or any(self.picture(sink) != shown for sink, shown in pictures.items()):
                return True
        return False

    def start(self) -> list[Route | SetLayout]:
        """The commands that bring the connected outputs back to how they are now."""
        cabled = {cable.source for cable in self.topology.connections}
        return [
            command
            for observation in self.observations()
            for command in _as_commands(observation)
            if command.output in cabled
        ]


def _tiles(picture: Any) -> Iterator[Any]:
    if isinstance(picture, list):
        for tile in picture:
            yield from _tiles(tile)
    else:
        yield picture


def commands(plan: ScenePlan) -> list[Any]:
    return [step.command or Wait(step.wait_ms) for step in plan.steps]


def _joined(pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
    return {(one, other) for one, middle in pairs for same, other in pairs if middle == same}


def order(plan: ScenePlan) -> set[tuple[Any, Any]]:
    """Every (earlier, later) pair that the plan demands, also indirectly."""
    content = dict(zip([step.step_id for step in plan.steps], commands(plan), strict=True))
    direct = {(name, step.step_id) for step in plan.steps for name in step.after}
    pairs = set(direct)
    while more := _joined(pairs) - pairs:
        pairs |= more
    assert not direct & _joined(pairs), "a predecessor that follows from others is named"
    assert not {(one, other) for one, other in pairs if (other, one) in pairs}, "steps wait for each other"
    return {(content[one], content[other]) for one, other in pairs}


def reached(steps: Iterable[Any], pairs: set[tuple[Any, Any]]) -> set[frozenset[Any]]:
    """Every set of finished steps that is possible when each step waits for its pairs."""
    every = list(steps)
    needs = {step: {one for one, other in pairs if other == step} for step in every}
    found, todo = {frozenset[Any]()}, [frozenset[Any]()]
    while todo:
        done = todo.pop()
        for step in every:
            following = done | {step}
            if needs[step] <= done and following not in found:
                found.add(following)
                todo.append(following)
    return found


def assert_never_harmed(home: Home, plan: ScenePlan, *, excused: bool = False) -> None:
    start = home.start()
    for done in reached(commands(plan), order(plan)) - {frozenset()}:
        assert not home.harmed_by(done, start, excused=excused), f"harmed after {done}"
    home.do(*start)


def _as_commands(observation: DeviceObservation) -> list[Route | SetLayout]:
    routes = [Route(source, output) for output, source in observation.routes.items() if source]
    return [*routes, *observation.layouts.values()]


EXPECTED: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "scene_plan_v1.json").read_text(encoding="utf-8")
)["cases"]


def _command(item: dict[str, Any]) -> Route | SetLayout:
    if item["kind"] == "route":
        return route(item["source"], item["destination"])
    return SetLayout(port(item["output"]), item["mode"], port(item["input"]) if item["input"] else None)


def _action(item: dict[str, Any]) -> SceneAction:
    if item["kind"] == "show_source":
        return show(item["source"], item["destination"], *item["via"])
    if item["kind"] == "wait":
        return Wait(item["milliseconds"])
    return RunScene(item["scene_id"]) if item["kind"] == "run_scene" else _command(item)


def _plan_case(given: dict[str, Any], scene_id: str) -> ScenePlan:
    topology, now = given["topology"], datetime.fromisoformat(given["now"])
    return plan_scene(
        scene_id,
        topology=Topology(
            topology["installation_id"],
            topology["policy_revision"],
            tuple(
                TopologyDevice(
                    device["device_id"],
                    device["model_id"],
                    frozenset(device["capabilities"]),
                    tuple(Port(**item) for item in device["ports"]),
                    frozenset(device["absent_capabilities"]),
                )
                for device in topology["devices"]
            ),
            tuple(
                Connection(cable["connection_id"], port(cable["source"]), port(cable["destination"]))
                for cable in topology["connections"]
            ),
        ),
        policy=Policy(**{name: ports(*names) for name, names in given["policy"].items()}),
        scenes=[
            Scene(**{
                **item,
                "device_ids": frozenset(item["device_ids"]),
                "dependency_ids": frozenset(item["dependency_ids"]),
                "steps": tuple(map(_action, item["steps"])),
            })
            for item in given["scenes"]
        ],
        observations=[
            DeviceObservation(
                item["device_id"],
                datetime.fromisoformat(item["observed_at"]),
                {port(output): port(source) if source else None for output, source in item["routes"].items()},
                {port(output): cast(SetLayout, _command(layout)) for output, layout in item["layouts"].items()},
            )
            for item in given["observations"]
        ],
        authority=Authority(**given["authority"]),
        principal=Principal(**{**given["principal"], "device_ids": frozenset(given["principal"]["device_ids"])}),
        now=now,
        valid_for=datetime.fromisoformat(given["expires_at"]) - now,
    )


@pytest.mark.parametrize("case", EXPECTED, ids=[case["id"] for case in EXPECTED])
def test_independent_expected_results(case):
    """Worked out from the rules by another model, without this code. Never change them to fit the code."""
    (request,), expected = case["do"], case["expect"]
    if expected["error"]:
        with pytest.raises(SceneRefusedError) as caught:
            _plan_case(case["given"], request["scene_id"])
        assert caught.value.outcome == expected["error"]["outcome"]
        assert caught.value.subject in expected["error"]["subject_any_of"]
        return
    wanted = expected["plan"]
    assert _plan_case(case["given"], request["scene_id"]) == ScenePlan(**{
        **wanted,
        "dependency_revisions": tuple(map(tuple, wanted["dependency_revisions"])),
        "expires_at": datetime.fromisoformat(wanted["expires_at"]),
        "steps": tuple(
            PlannedStep(
                step["step_id"],
                _command(step["command"]) if step["command"] else None,
                step["wait_ms"],
                tuple(step["after"]),
            )
            for step in wanted["steps"]
        ),
        "exclusive": ports(*wanted["exclusive"]),
        "shared": ports(*wanted["shared"]),
    })


# ------------------------------------------------------------------ topology


def test_a_broken_topology_never_becomes_a_plan():
    """The types refuse most of it when it is built, and the planner refuses the rest."""
    home = Home()
    good = home.topology
    first, *others = good.connections
    matrix, *rest = good.devices
    input_1 = matrix.ports[0]
    impossible: dict[str, Callable[[], object]] = {
        "a device twice": lambda: replace(good, devices=(*good.devices, matrix)),
        "a port twice": lambda: replace(matrix, ports=(*matrix.ports, input_1)),
        "one physical port with two IDs": lambda: replace(
            matrix, ports=(*matrix.ports, replace(input_1, port_id="other"))
        ),
        "port number 0": lambda: replace(input_1, number=0),
        "a cable twice": lambda: replace(good, connections=(*good.connections, first)),
        "a dangling port": lambda: replace(good, connections=(replace(first, source=port("console-9/out")),)),
        "from an input": lambda: replace(good, connections=(replace(first, source=port("bk-a/in1")),)),
        "into an output": lambda: replace(good, connections=(replace(first, destination=port("bk-a/out1")),)),
        "a cable ID with other characters": lambda: replace(first, connection_id="To TV"),
        "a device ID with other characters": lambda: replace(matrix, device_id="BK A"),
        "a model ID with other characters": lambda: replace(matrix, model_id="Mod\u00e8le"),
        "a port ID with other characters": lambda: Port("In 9", "input", 9),
    }
    for what, build in impossible.items():
        with pytest.raises(ValueError):
            build()
            pytest.fail(what)
    refused = {
        "two cables into one input": replace(
            good, connections=(first, *others, Connection("extra", port("bk-b/out1"), first.destination))
        ),
    }
    for what, topology in refused.items():
        outcome, _ = home.refusal(route("bk-a/in1", "bk-a/out1"), topology=topology)
        assert outcome == "policy_rejected", what


def test_a_refusal_never_repeats_text_that_is_no_id():
    """Such a name could be an address with a login."""
    home = Home()
    secret = "http://admin:hunter2@192.168.1.5"
    with pytest.raises(SceneRefusedError) as refused:
        home.plan(scenes=[scene(RunScene(secret))])
    assert "hunter2" not in f"{refused.value} {refused.value.subject}"
    for build in (lambda: replace(home.topology.devices[0], device_id=secret), lambda: PortRef(secret, "in1")):
        with pytest.raises(ValueError) as invalid:
            build()
        assert "hunter2" not in str(invalid.value)


def test_a_policy_that_cannot_be_kept_is_refused():
    home = Home(policy=Policy(protected_inputs=ports("monitor-z/in1")))
    assert home.refusal(route("bk-a/in1", "bk-a/out1")) == ("policy_rejected", "monitor-z/in1")
    home = Home()
    assert home.refusal(route("bk-a/in1", "bk-a/out1"), policy=Policy(capture_inputs=ports("capture-a/in4"))) == (
        "policy_rejected",
        None,
    )


# --------------------------------------------------------------- expansion


def test_show_source_goes_through_every_device_on_the_way():
    plan = Home().plan(show("pc-1/out", "capture-a/in4"))
    assert commands(plan) == [route("bk-a/in8", "bk-a/out8"), route("bk-b/in1", "bk-b/out4")]
    assert order(plan) == {(route("bk-a/in8", "bk-a/out8"), route("bk-b/in1", "bk-b/out4"))}
    assert plan.exclusive == ports("bk-a/out8", "bk-b/out4")
    assert plan.shared == frozenset()


def test_show_source_needs_exactly_one_path():
    home = Home()
    assert home.refusal(show("pc-1/out", "monitor-a/in1")) == ("policy_rejected", "monitor-a/in1")
    assert home.refusal(show("pc-1/out", "capture-a/in1")) == ("policy_rejected", "capture-a/in1")  # no cable

    # console-3 reaches the monitor over each of the four cables between the retro switch and the multiviewer.
    to_monitor = [cable for cable in home.topology.connections if cable.destination.device_id == "mv-a"]
    assert home.refusal(show("console-3/out", "monitor-a/in1")) == ("policy_rejected", "monitor-a/in1")
    for cable in to_monitor:
        plan = home.plan(show("console-3/out", "monitor-a/in1", cable.connection_id))
        assert commands(plan) == [
            Route(port("retro-a/in3"), cable.source),
            SetLayout(port("mv-a/out1"), "single", cable.destination),
        ]
    # A cable that the picture does not pass decides nothing.
    assert home.refusal(show("console-3/out", "monitor-a/in1", "cable-0"))[0] == "policy_rejected"
    both = [cable.connection_id for cable in to_monitor[:2]]
    assert home.refusal(show("console-3/out", "monitor-a/in1", *both))[0] == "policy_rejected"


def test_show_source_starts_at_a_source_and_ends_at_a_sink():
    home = Home()
    assert home.refusal(show("bk-a/out8", "capture-a/in4")) == ("policy_rejected", "bk-a/out8")
    assert home.refusal(show("pc-1/out", "bk-b/in1")) == ("policy_rejected", "bk-b/in1")


def _tied_together(count: int, ties: int) -> Topology:
    """A source, ``count`` matrices in a ring with ``ties`` cables between neighbours, and a sink."""
    ids = [f"m-{number}" for number in range(count)]
    matrix_ports = tuple(Port(f"{side[:-3]}{n}", side, n) for side in ("input", "output") for n in range(1, 9))
    devices = [TopologyDevice(name, "matrix", frozenset({"route"}), matrix_ports) for name in ids]
    devices += [
        TopologyDevice("pc-1", "source", frozenset(), (Port("out", "output", 1),)),
        TopologyDevice("tv-1", "sink", frozenset(), (Port("in1", "input", 1),)),
    ]
    out, into = matrix_ports[8].port_id, matrix_ports[0].port_id
    cables = [Connection("first", port("pc-1/out"), PortRef(ids[0], into))]
    cables += [Connection("last", PortRef(ids[-1], out), port("tv-1/in1"))]
    cables += [
        Connection(f"tie-{i}-{tie}", PortRef(name, matrix_ports[8 + tie].port_id), PortRef(ids[(i + 1) % count], matrix_ports[tie].port_id))
        for i, name in enumerate(ids)
        for tie in range(1, ties + 1)
    ]
    return Topology("install-a", Policy().revision, tuple(devices), tuple(cables))


def test_looking_for_paths_ends_in_loops_and_in_large_installations():
    names = frozenset(f"m-{number}" for number in range(8))
    caller = Principal("install-a", "caller", names)
    home = Home()

    def outcome(topology: Topology, *via: str) -> Any:
        steps = scene(show("pc-1/out", "tv-1/in1", *via), device_ids=names)
        try:
            return commands(home.plan(topology=topology, scenes=[steps], principal=caller, observations=[]))
        except SceneRefusedError as error:
            return error.detail

    ring = _tied_together(2, 1)  # m-0 -> m-1 -> m-0, and the source and the sink on different matrices
    assert [command.device_id for command in outcome(ring)] == ["m-0", "m-1"]
    assert "more than one path" in outcome(_tied_together(3, 2))
    assert "too many paths" in outcome(_tied_together(8, 7))


def test_naming_every_cable_picks_the_short_one_of_two_paths():
    """A multiviewer hangs on the matrix: the picture can go straight to the TV, or around through it."""
    matrix = TopologyDevice("bk-a", "bk", frozenset({"route"}), Home._device("bk-a", "bk").ports)
    viewer = Home._device("mv-a", "multiview")
    source, sink = Home._device("pc-1", "source"), Home._device("tv-1", "sink")
    topology = Topology("install-a", Policy().revision, (matrix, viewer, source, sink), (
        Connection("in", port("pc-1/out"), port("bk-a/in1")),
        Connection("to-tv", port("bk-a/out1"), port("tv-1/in1")),
        Connection("to-viewer", port("bk-a/out2"), port("mv-a/in1")),
        Connection("from-viewer", port("mv-a/out1"), port("bk-a/in2")),
    ))
    home = Home()
    assert home.refusal(show("pc-1/out", "tv-1/in1"), topology=topology)[0] == "policy_rejected"
    straight = home.plan(show("pc-1/out", "tv-1/in1", "in", "to-tv"), topology=topology)
    assert commands(straight) == [route("bk-a/in1", "bk-a/out1")]
    around = home.plan(show("pc-1/out", "tv-1/in1", "to-viewer"), topology=topology)
    assert commands(around) == [
        route("bk-a/in1", "bk-a/out2"),
        single("mv-a/in1", "mv-a/out1"),
        route("bk-a/in2", "bk-a/out1"),
    ]


def test_a_nested_scene_is_replaced_in_place():
    inner = scene(route("bk-a/in2", "bk-a/out2"), Wait(5), scene_id="inner")
    outer = scene(route("bk-a/in1", "bk-a/out1"), RunScene("inner"), route("bk-a/in3", "bk-a/out3"))
    plan = Home().plan(scenes=[outer, inner])
    assert commands(plan) == [
        route("bk-a/in1", "bk-a/out1"),
        route("bk-a/in2", "bk-a/out2"),
        Wait(5),
        route("bk-a/in3", "bk-a/out3"),
    ]
    assert plan.scene_revision == outer.revision
    assert plan.dependency_revisions == (("inner", inner.revision),)


def test_nested_scenes_that_cannot_be_run_are_refused():
    home = Home()
    step = route("bk-a/in1", "bk-a/out1")
    first = scene(step, RunScene("second"))
    assert home.refusal(scenes=[first]) == ("policy_rejected", "second")
    assert home.refusal(scenes=[]) == ("policy_rejected", "main")
    assert home.refusal(scenes=[first, scene(step, RunScene("main"), scene_id="second")])[0] == "policy_rejected"
    assert home.refusal(scenes=[scene(step, RunScene("main"))])[0] == "policy_rejected"
    elsewhere = scene(step, scene_id="second", installation_id="install-b")
    assert home.refusal(scenes=[first, elsewhere]) == ("installation_mismatch", "second")
    assert home.refusal(scenes=[replace(first, dependency_ids=frozenset())]) == ("policy_rejected", "main")
    assert home.refusal(scenes=[first, scene(step, scene_id="second"), scene(step, scene_id="second")]) == (
        "policy_rejected",
        "second",
    )


def test_nesting_that_doubles_at_every_level_is_refused_quickly():
    levels = [scene(RunScene(f"level-{n + 1}"), RunScene(f"level-{n + 1}"), scene_id=f"level-{n}") for n in range(60)]
    last = scene(route("bk-a/in1", "bk-a/out1"), scene_id="level-60")
    outcome, _ = Home().refusal(scenes=[scene(RunScene("level-0")), *levels, last])
    assert outcome == "policy_rejected"


def test_a_very_long_chain_of_scenes_ends_in_a_refusal():
    chain = [scene(RunScene(f"level-{n + 1}"), scene_id=f"level-{n}") for n in range(5000)]
    last = scene(route("bk-a/in1", "bk-a/out1"), scene_id="level-5000")
    assert Home().refusal(scenes=[scene(RunScene("level-0")), *chain, last])[0] == "policy_rejected"


def test_steps_stay_on_the_devices_that_every_enclosing_scene_names():
    home = Home()
    only_a: dict[str, Any] = {"device_ids": frozenset({"bk-a"})}
    on_b = route("bk-b/in1", "bk-b/out1")
    assert home.refusal(scenes=[scene(on_b, **only_a)]) == ("policy_rejected", "bk-b")
    assert home.refusal(scenes=[scene(show("pc-1/out", "capture-a/in4"), **only_a)]) == ("policy_rejected", "bk-b")
    inner = scene(on_b, scene_id="inner")
    assert home.refusal(scenes=[scene(RunScene("inner"), **only_a), inner]) == ("policy_rejected", "bk-b")
    assert home.refusal(scenes=[scene(RunScene("inner")), replace(inner, **only_a)]) == ("policy_rejected", "bk-b")
    # A local scene names exactly one device.
    local = scene(route("bk-a/in1", "bk-a/out1"), scope="local", **only_a)
    assert len(home.plan(scenes=[local]).steps) == 1
    two = replace(local, device_ids=frozenset({"bk-a", "bk-b"}))
    assert home.refusal(scenes=[two]) == ("policy_rejected", "main")


def test_a_command_that_the_device_cannot_do_is_refused():
    home = Home()
    for step in (
        route("bk-a/in9", "bk-a/out1"),
        route("bk-a/out2", "bk-a/out1"),
        route("bk-a/in2", "bk-a/in1"),
        route("mv-a/in1", "mv-a/out1"),
        quad("bk-a/out1"),
        single("mv-a/in5", "mv-a/out1"),
        single("mv-a/out2", "mv-a/out1"),
    ):
        # The harmless second step makes sure that the bad one is what is refused.
        assert home.refusal(step, route("bk-a/in5", "bk-a/out5"))[0] == "policy_rejected", step


# ------------------------------------------------------- repeats and conflicts


def test_the_same_content_twice_is_one_step():
    twice = route("bk-a/in1", "bk-a/out1")
    plan = Home().plan(twice, Wait(5), route("bk-a/in2", "bk-a/out2"), twice)
    assert commands(plan) == [twice, Wait(5), route("bk-a/in2", "bk-a/out2")]


def test_different_content_for_one_output_is_refused():
    home = Home()
    assert home.refusal(route("bk-a/in1", "bk-a/out1"), Wait(5), route("bk-a/in2", "bk-a/out1")) == (
        "policy_rejected",
        "bk-a/out1",
    )
    assert home.refusal(quad("mv-a/out1"), single("mv-a/in1", "mv-a/out1")) == ("policy_rejected", "mv-a/out1")
    # Two sources to one sink meet at the last output.
    assert home.refusal(show("pc-1/out", "capture-a/in4"), route("bk-b/in8", "bk-b/out4")) == (
        "policy_rejected",
        "bk-b/out4",
    )
    # The same output number on two matrices is no conflict.
    assert len(home.plan(route("bk-a/in1", "bk-a/out1"), route("bk-b/in2", "bk-b/out1")).steps) == 2


# -------------------------------------------------------- order and resources


def test_steps_on_one_path_keep_the_scenes_order_and_others_have_none():
    first, second = route("bk-b/in1", "bk-b/out4"), route("bk-a/in8", "bk-a/out8")
    assert order(Home().plan(first, second)) == {(first, second)}
    assert order(Home().plan(second, first)) == {(second, first)}
    aside = route("bk-b/in1", "bk-b/out5")
    assert order(Home().plan(first, aside, route("bk-a/in1", "bk-a/out1"))) == set()


def test_a_path_also_joins_steps_through_a_device_that_the_scene_leaves_alone():
    """bk-a feeds bk-b, which already shows it to the multiviewer that the scene sets."""
    home = Home("four-pc").do(route("bk-b/in1", "bk-b/out1"), route("bk-b/in5", "bk-b/out2"))
    far, near = route("bk-a/in3", "bk-a/out1"), single("mv-a/in1", "mv-a/out1")
    plan = home.plan(far, near)
    assert order(plan) == {(far, near)}
    assert plan.shared == ports("bk-b/out1")

    # The multiviewer leaves bk-a's picture: the two share a path only before the scene.
    other = single("mv-a/in2", "mv-a/out1")
    assert order(home.plan(far, other)) == {(far, other)}
    assert order(home.plan(other, far)) == {(other, far)}
    home.do(other, route("bk-b/in5", "bk-b/out3"))
    assert order(home.plan(far, single("mv-a/in3", "mv-a/out1"))) == set()


def test_a_signal_that_no_source_sends_or_no_sink_shows_joins_nothing():
    home = Home()
    second = route("bk-b/in1", "bk-b/out4")
    assert order(home.plan(route("bk-a/in1", "bk-a/out8"), second)) == set()  # nothing is plugged into bk-a/in1
    assert order(home.plan(route("bk-a/in8", "bk-a/out8"), route("bk-b/in1", "bk-b/out1"))) == set()  # nor bk-b/out1


def test_a_quad_depends_on_each_tile_and_the_tiles_not_on_each_other():
    tiles = [route(f"retro-a/in{n}", f"retro-a/out{5 - n}") for n in range(1, 5)]
    plan = Home().plan(*tiles, quad("mv-a/out1"))
    assert order(plan) == {(tile, quad("mv-a/out1")) for tile in tiles}
    alone = Home().plan(quad("mv-a/out1"))
    assert alone.exclusive == ports("mv-a/out1")
    assert alone.shared == ports(*(f"retro-a/out{n}" for n in range(1, 5)))


def test_an_unknown_switch_on_a_path_may_show_any_input():
    home = Home("four-pc")
    observations = [item for item in home.observations() if item.device_id != "bk-b"]
    far, near = route("bk-a/in1", "bk-a/out3"), single("mv-a/in1", "mv-a/out1")
    plan = home.plan(far, near, observations=observations)
    assert order(plan) == {(far, near)}
    assert plan.shared == ports("bk-b/out1", "bk-a/out1", "bk-a/out2", "bk-a/out4")


def test_a_wait_separates_everything_before_it_from_everything_after_it():
    a, b, c, d = (route(f"bk-a/in{n}", f"bk-a/out{n}") for n in range(1, 5))
    plan = Home().plan(a, b, Wait(1), Wait(2), c, d)
    assert order(plan) == {
        *((one, Wait(n)) for one in (a, b) for n in (1, 2)),
        *((Wait(n), other) for other in (c, d) for n in (1, 2)),
        *((one, other) for one in (a, b) for other in (c, d)),
        (Wait(1), Wait(2)),
    }


# ------------------------------------------------------------- permission


def test_the_permission_check_decides_and_its_outcome_is_passed_on():
    home = Home()
    step = route("bk-a/in1", "bk-a/out1")
    caller = Principal("install-a", "caller", frozenset({"bk-a"}))
    assert home.plan(step, principal=caller).principal_id == "caller"
    assert home.refusal(step, principal=replace(caller, revoked=True)) == ("policy_rejected", None)
    assert home.refusal(step, principal=replace(caller, installation_id="install-b"))[0] == "installation_mismatch"
    assert home.refusal(step, authority=Authority("unknown", 7))[0] == "authority_unknown"
    assert home.refusal(step, quad("mv-a/out1"), principal=caller) == ("policy_rejected", "mv-a")
    assert home.refusal(Wait(5))[0] == "policy_rejected"  # a scene without any effect


# --------------------------------------------------- the plan as a promise


def test_the_plan_names_everything_it_depends_on():
    home = Home()
    local_time = NOW.astimezone(timezone(timedelta(hours=2)))
    plan = home.plan(route("bk-a/in1", "bk-a/out1"), now=local_time)
    assert (plan.installation_id, plan.scene_id, plan.authority_epoch) == ("install-a", "main", 7)
    assert (plan.topology_revision, plan.policy_revision) == (home.topology.revision, home.policy.revision)
    assert plan.expires_at == NOW + timedelta(seconds=30)
    assert plan.expires_at.tzinfo is UTC
    with pytest.raises(ValueError):
        home.plan(route("bk-a/in1", "bk-a/out1"), now=NOW.replace(tzinfo=None))


def test_the_same_request_gives_the_same_plan_in_any_order_of_the_collections():
    policy = Policy(ports("console-1/out", "console-2/out"), ports("capture-a/in4", "capture-a/in5"))
    home = Home(policy=policy).do(single("mv-a/in4", "mv-a/out2"))
    inner = scene(route("retro-a/in3", "retro-a/out1"), route("retro-a/in4", "retro-a/out2"), scene_id="inner")
    scenes = [scene(quad("mv-a/out2"), RunScene("inner"), route("bk-b/in2", "bk-b/out4")), inner]
    first = home.plan(scenes=scenes)
    shuffle = random.Random(1).shuffle
    for _ in range(20):
        devices = [replace(item, ports=tuple(reversed(item.ports))) for item in home.topology.devices]
        connections, observations = list(home.topology.connections), home.observations()
        for collection in (devices, connections, observations, scenes):
            shuffle(collection)
        topology = replace(home.topology, devices=tuple(devices), connections=tuple(connections))
        again = home.plan(topology=topology, scenes=scenes, observations=observations)
        assert again == first
        assert again.request_digest == first.request_digest
    later = home.plan(scenes=scenes, now=NOW + timedelta(hours=1))
    assert later.request_digest == first.request_digest


# ------------------------------------------------ protected and private pictures


def test_a_protected_picture_may_not_change():
    home = Home(policy=Policy(protected_inputs=ports("monitor-a/in1")))  # it shows console-1 over retro-a/out1
    assert home.refusal(route("retro-a/in2", "retro-a/out1")) == ("policy_rejected", "monitor-a/in1")
    assert home.refusal(single("mv-a/in2", "mv-a/out1")) == ("policy_rejected", "monitor-a/in1")
    assert home.refusal(quad("mv-a/out1")) == ("policy_rejected", "monitor-a/in1")
    for harmless in (
        route("retro-a/in1", "retro-a/out1"),
        route("retro-a/in1", "retro-a/out2"),
        quad("mv-a/out2"),
    ):
        assert_never_harmed(home, home.plan(harmless))


def test_one_tile_of_a_protected_quad_may_not_change():
    home = Home(policy=Policy(protected_inputs=ports("monitor-a/in1"))).do(quad("mv-a/out1"))
    assert home.refusal(route("retro-a/in5", "retro-a/out4")) == ("policy_rejected", "monitor-a/in1")


def test_a_protected_picture_may_move_to_another_cable_once_that_shows_the_same():
    home = Home(policy=Policy(protected_inputs=ports("monitor-a/in1")))
    copy, move = route("retro-a/in1", "retro-a/out2"), single("mv-a/in2", "mv-a/out1")
    plan = home.plan(copy, move)
    assert order(plan) == {(copy, move)}
    assert_never_harmed(home, plan)
    # The other way round the scene's own order would show console-2 in between.
    assert home.refusal(move, copy) == ("policy_rejected", "monitor-a/in1")


def test_an_unknown_switch_in_front_of_a_protected_sink_may_not_be_touched():
    home = Home(policy=Policy(protected_inputs=ports("monitor-a/in1")))
    observations = [item for item in home.observations() if item.device_id != "mv-a"]
    for step in (single("mv-a/in1", "mv-a/out1"), route("retro-a/in5", "retro-a/out3")):
        assert home.refusal(step, observations=observations) == ("policy_rejected", "monitor-a/in1")
    assert home.plan(route("bk-a/in1", "bk-a/out1"), observations=observations)
    # Something else that is unknown does no harm.
    others = [item for item in home.observations() if item.device_id != "bk-a"]
    assert home.plan(quad("mv-a/out2"), observations=others)


PRIVATE = Policy(private_sources=ports("console-1/out"), capture_inputs=ports("capture-a/in4"))


def test_a_private_picture_may_not_reach_a_capture_input():
    home = Home(policy=PRIVATE).do(single("mv-a/in2", "mv-a/out2"))
    to_capture = route("bk-b/in8", "bk-b/out4")
    assert_never_harmed(home, home.plan(to_capture))
    assert home.refusal(to_capture, single("mv-a/in1", "mv-a/out2")) == ("policy_rejected", "capture-a/in4")
    assert home.refusal(to_capture, quad("mv-a/out2")) == ("policy_rejected", "capture-a/in4")  # as a tile
    assert home.refusal(to_capture, route("retro-a/in1", "retro-a/out2")) == ("policy_rejected", "capture-a/in4")
    # To the monitor it may go, also while the capture input shows the multiviewer's other output.
    home.do(to_capture)
    assert_never_harmed(home, home.plan(route("retro-a/in1", "retro-a/out3"), quad("mv-a/out1")))


def test_an_order_is_added_where_an_unlucky_one_would_expose_the_picture():
    """The capture input shows an idle input of the retro switch and leaves it before console-1 comes there."""
    home = Home(policy=PRIVATE).do(
        route("retro-a/in5", "retro-a/out2"), single("mv-a/in2", "mv-a/out2"), route("bk-b/in8", "bk-b/out4")
    )
    leave, enter = route("bk-b/in1", "bk-b/out4"), route("retro-a/in1", "retro-a/out2")
    unrelated = route("bk-a/in1", "bk-a/out1")
    for steps in ((leave, unrelated, enter), (enter, unrelated, leave)):
        plan = home.plan(*steps)
        assert order(plan) == {(leave, enter)}
        assert_never_harmed(home, plan)
        assert order(home.plan(*steps, policy=Policy(), topology=Home().topology)) == set()


def test_an_added_order_makes_no_other_step_wait():
    """bk-a also feeds the capture input at the end, but whether it is early or late exposes nothing."""
    home = Home(policy=PRIVATE).do(
        route("retro-a/in5", "retro-a/out2"), single("mv-a/in2", "mv-a/out2"), route("bk-b/in8", "bk-b/out4")
    )
    leave, enter = route("bk-b/in1", "bk-b/out4"), route("retro-a/in1", "retro-a/out2")
    beside = route("bk-a/in2", "bk-a/out8")
    plan = home.plan(enter, beside, leave)
    assert order(plan) == {(leave, enter)}
    assert_never_harmed(home, plan)


def test_an_added_order_fits_the_scenes_own():
    """The capture input turns to the multiviewer, which must leave the retro switch before console-1 is there."""
    home = Home(policy=PRIVATE).do(
        route("retro-a/in2", "retro-a/out1"), single("mv-a/in1", "mv-a/out2"), route("bk-b/in1", "bk-b/out4")
    )
    enter, turn, leave = (
        route("retro-a/in1", "retro-a/out1"),
        route("bk-b/in8", "bk-b/out4"),
        single("mv-a/in3", "mv-a/out2"),
    )
    plan = home.plan(enter, turn, leave)
    assert [(step.step_id, step.command, step.after) for step in plan.steps] == [
        ("step-1", enter, ("step-3",)),
        ("step-2", turn, ()),
        ("step-3", leave, ("step-2",)),
    ]
    assert_never_harmed(home, plan)


def test_no_order_is_added_against_a_wait():
    home = Home(policy=PRIVATE).do(single("mv-a/in2", "mv-a/out2"), route("bk-b/in8", "bk-b/out4"))
    leave, enter = route("bk-b/in1", "bk-b/out4"), single("mv-a/in1", "mv-a/out2")
    assert_never_harmed(home, home.plan(leave, Wait(5), enter))
    assert home.refusal(enter, Wait(5), leave) == ("policy_rejected", "capture-a/in4")


def test_an_exposed_picture_has_to_be_hidden_by_the_very_first_step():
    home = Home(policy=PRIVATE).do(route("bk-b/in8", "bk-b/out4"))  # shows console-1 through the multiviewer
    hide, unrelated = route("bk-b/in1", "bk-b/out4"), route("bk-a/in1", "bk-a/out1")
    plan = home.plan(unrelated, hide)
    assert order(plan) == {(hide, unrelated)}
    assert_never_harmed(home, plan)
    assert home.refusal(unrelated) == ("policy_rejected", "capture-a/in4")
    assert home.refusal(Wait(5), hide) == ("policy_rejected", "capture-a/in4")
    assert_never_harmed(home, home.plan(hide, Wait(5), unrelated))


def test_an_unknown_state_between_a_private_source_and_a_capture_input_is_refused():
    home = Home(policy=PRIVATE)
    on_the_path = [route("retro-a/in2", "retro-a/out1"), single("mv-a/in3", "mv-a/out2"), route("bk-b/in1", "bk-b/out4")]
    beside = [route("bk-a/in1", "bk-a/out1"), route("bk-a/in1", "bk-a/out8"), quad("mv-a/out1")]
    for unknown in on_the_path:
        observations = _without(home, unknown.output)
        for step in on_the_path:  # also the one that would set the unknown output itself
            assert home.refusal(step, observations=observations) == (
                "policy_rejected",
                f"{unknown.output.device_id}/{unknown.output.port_id}",
            )
        # One offline matrix does not stop a scene that sets nothing on the path.
        for step in beside:
            assert commands(home.plan(step, observations=observations)) == [step]
    # bk-a feeds the same capture input, but no private source feeds bk-a.
    assert home.plan(on_the_path[2], observations=_without(home, port("bk-a/out8")))


def test_an_unknown_state_on_another_private_path_does_not_stop_a_scene():
    """The four cables between the retro switch and the multiviewer are four paths. Each one counts alone."""
    home = Home(policy=PRIVATE).do(single("mv-a/in4", "mv-a/out2"))
    step = route("retro-a/in5", "retro-a/out2")
    assert commands(home.plan(step, observations=_without(home, port("retro-a/out1")))) == [step]
    assert home.refusal(step, single("mv-a/in3", "mv-a/out2"), observations=_without(home, port("retro-a/out1"))) == (
        "policy_rejected",
        "retro-a/out1",
    )


def test_a_picture_known_to_be_exposed_still_stops_an_unrelated_scene():
    home = Home(policy=replace(PRIVATE, capture_inputs=ports("capture-a/in4", "capture-a/in5")))
    home.do(route("bk-b/in8", "bk-b/out4"))
    observations = _without(home, port("bk-b/out5"))
    assert home.refusal(route("bk-a/in1", "bk-a/out1"), observations=observations) == (
        "policy_rejected",
        "capture-a/in4",
    )


def test_an_exposed_picture_stays_exposed_behind_a_fence():
    """A fence makes the output uncertain. That is no reason to forget what the capture input shows."""
    home = Home(policy=PRIVATE).do(route("bk-b/in8", "bk-b/out4"))
    unrelated = route("bk-a/in1", "bk-a/out1")
    assert home.refusal(unrelated, fenced={port("bk-b/out4")}) == ("policy_rejected", "capture-a/in4")
    home.do(route("bk-b/in1", "bk-b/out4"))
    assert commands(home.plan(unrelated, fenced={port("bk-b/out4")})) == [unrelated]
    assert home.refusal(route("bk-b/in2", "bk-b/out4"), fenced={port("bk-b/out4")}) == ("policy_rejected", "bk-b/out4")


#: Everything on the way of console-1 to the capture input, and beside it.
MOVES = [
    route("retro-a/in1", "retro-a/out1"), route("retro-a/in3", "retro-a/out1"), route("retro-a/in1", "retro-a/out2"),
    single("mv-a/in1", "mv-a/out2"), single("mv-a/in2", "mv-a/out2"), quad("mv-a/out2"), quad("mv-a/out1"),
    route("bk-b/in1", "bk-b/out4"), route("bk-b/in8", "bk-b/out4"), route("bk-a/in1", "bk-a/out1"),
]


def test_a_command_of_another_scene_that_is_under_way_may_arrive_or_not():
    """The plan is allowed exactly when the independent rig finds it safe both without and with that command."""
    answers: set[tuple[bool, bool]] = set()
    for hidden, coming in itertools.product((route("bk-b/in1", "bk-b/out4"), route("bk-b/in8", "bk-b/out4")), MOVES):
        for step in MOVES:
            if step.output == coming.output:
                continue  # the lock on that output keeps them apart
            home = Home(policy=PRIVATE).do(route("retro-a/in2", "retro-a/out1"), hidden)
            start = home.start()
            if home.exposed() or home.harmed_by([coming], start):
                continue  # no plan allows such a command
            safe = not home.harmed_by([step], start) and not home.harmed_by([coming, step], start)
            home.do(*start)
            try:
                allowed = bool(home.plan(step, under_way=[coming]))
            except SceneRefusedError:
                allowed = False
            assert allowed == safe, (hidden, coming, step)
            try:
                alone = bool(home.plan(step))
            except SceneRefusedError:
                alone = False
            answers.add((alone, allowed))
            assert allowed <= alone
    assert answers == {(True, True), (True, False), (False, False)}


def test_a_command_under_way_near_a_protected_picture():
    home = Home(policy=Policy(protected_inputs=ports("capture-a/in4"))).do(route("bk-b/in8", "bk-b/out4"))
    shown = single("mv-a/in1", "mv-a/out2")
    home.do(shown)
    beside, behind = route("retro-a/in3", "retro-a/out2"), single("mv-a/in2", "mv-a/out2")
    assert commands(home.plan(beside)) == commands(home.plan(beside, under_way=[shown])) == [beside]
    assert home.refusal(beside, under_way=[behind]) == ("policy_rejected", "capture-a/in4")


def test_a_command_under_way_that_keeps_the_protected_picture_holds_up_nothing():
    """A splitter gives one picture to two inputs of bk-a and, through the multiviewer, to bk-b."""
    protected = Policy(protected_inputs=ports("monitor-a/in3"))
    home = Home("boxes", protected).do(
        route("bk-a/in1", "bk-a/out3"), single("mv-a/in1", "mv-a/out1"), route("bk-b/in2", "bk-b/out2")
    )
    step, coming = route("bk-a/in2", "bk-a/out3"), route("bk-b/in3", "bk-b/out2")
    assert home.refusal(step, under_way=[coming]) == ("policy_rejected", "monitor-a/in3")
    home.topology = replace(home.topology, connections=tuple(
        replace(cable, source=port("split-a/out3")) if cable.destination == port("bk-a/in2") else cable
        for cable in home.topology.connections
    ))
    assert commands(home.plan(step, under_way=[coming])) == [step]
    assert commands(home.plan(coming, under_way=[step])) == [coming]
    away = route("bk-b/in4", "bk-b/out2")
    assert home.refusal(step, under_way=[away]) == ("policy_rejected", "monitor-a/in3")


def test_an_unknown_tile_that_no_step_is_near_does_not_count_as_exposed():
    """The capture input shows a quad. The scene hides console-1 on one tile, and another tile is unknown."""
    home = Home(policy=PRIVATE).do(
        quad("mv-a/out2"), route("bk-b/in8", "bk-b/out4"), route("retro-a/in3", "retro-a/out1"),
        route("retro-a/in1", "retro-a/out2"),
    )
    hide = route("retro-a/in3", "retro-a/out2")
    plan = home.plan(hide, observations=_without(home, port("retro-a/out1")))
    assert commands(plan) == [hide]
    assert_never_harmed(home, plan)


def _without(home: Home, hidden: PortRef) -> list[DeviceObservation]:
    """What the planner knows when one output is unknown."""
    return [
        replace(
            item,
            routes={output: shown for output, shown in item.routes.items() if output != hidden},
            layouts={output: shown for output, shown in item.layouts.items() if output != hidden},
        )
        for item in home.observations()
    ]


# ------------------------------------------------------------ splitters and boxes

BEHIND_A_SPLITTER = Policy(ports("console-1/out"), ports("capture-a/in1", "capture-a/in2"))


def test_a_private_picture_behind_a_splitter_is_noticed():
    home = Home("boxes", BEHIND_A_SPLITTER).do(
        route("bk-b/in4", "bk-b/out1"), route("bk-b/in4", "bk-b/out2"), route("bk-a/in2", "bk-a/out3")
    )
    # The splitter behind console-1 feeds bk-a, and the one behind bk-b feeds the capture input.
    enter = route("bk-a/in1", "bk-a/out3")
    assert home.refusal(enter, route("bk-b/in2", "bk-b/out1")) == ("policy_rejected", "capture-a/in1")
    assert home.refusal(enter, route("bk-b/in2", "bk-b/out2")) == ("policy_rejected", "capture-a/in2")
    assert_never_harmed(home, home.plan(enter))
    assert_never_harmed(home, home.plan(route("bk-b/in2", "bk-b/out2")))


def test_a_box_with_several_inputs_may_show_any_of_them():
    home = Home("boxes", BEHIND_A_SPLITTER).do(
        *(route("bk-a/in2", f"bk-a/out{n}") for n in (1, 2, 3)), route("bk-b/in1", "bk-b/out1"), route("bk-b/in4", "bk-b/out2")
    )
    for output in ("bk-a/out1", "bk-a/out2"):
        assert home.refusal(route("bk-a/in1", output)) == ("policy_rejected", "capture-a/in1")
    assert_never_harmed(home, home.plan(route("bk-a/in1", "bk-a/out3")))


def test_a_change_in_front_of_a_protected_input_behind_a_box_is_noticed():
    home = Home("boxes", Policy(protected_inputs=ports("monitor-a/in2", "monitor-a/in3")))
    home.do(*(route("bk-a/in2", f"bk-a/out{n}") for n in (1, 2, 3)), route("bk-b/in2", "bk-b/out2"))
    for output in ("bk-a/out1", "bk-a/out2"):
        assert home.refusal(route("bk-a/in3", output)) == ("policy_rejected", "monitor-a/in2")
    assert home.refusal(route("bk-a/in3", "bk-a/out3")) == ("policy_rejected", "monitor-a/in3")
    assert home.refusal(route("bk-b/in3", "bk-b/out2")) == ("policy_rejected", "monitor-a/in3")
    assert_never_harmed(home, home.plan(route("bk-b/in3", "bk-b/out1")))


def test_no_step_can_set_a_box_and_its_state_is_not_an_unknown_one():
    home = Home("boxes", BEHIND_A_SPLITTER)
    names = frozenset({"bk-a", "split-a"})
    changes: dict[str, Any] = {"principal": Principal("install-a", "caller", names)}
    step = scene(route("split-a/in1", "split-a/out1"), device_ids=names)
    assert home.refusal(scenes=[step], **changes) == ("policy_rejected", "split-a/out1")
    # There is no observation of a splitter, and none is missed.
    assert home.plan(route("bk-a/in2", "bk-a/out3"))


def test_show_source_goes_through_a_splitter_and_not_through_a_box():
    home = Home("boxes")
    plan = home.plan(show("console-1/out", "capture-a/in1", "cable-10"))
    assert commands(plan) == [route("bk-a/in1", "bk-a/out3"), route("bk-b/in2", "bk-b/out1")]
    assert order(plan) == {(route("bk-a/in1", "bk-a/out3"), route("bk-b/in2", "bk-b/out1"))}
    # No step could make the box show pc-1, so the way over bk-a/out3 is the only one.
    assert commands(home.plan(show("pc-1/out", "monitor-a/in3"))) == [
        route("bk-a/in3", "bk-a/out3"),
        route("bk-b/in2", "bk-b/out2"),
    ]
    assert home.refusal(show("pc-1/out", "monitor-a/in2")) == ("policy_rejected", "monitor-a/in2")


def test_a_path_and_its_locks_go_through_a_box():
    home = Home("boxes").do(route("bk-a/in2", "bk-a/out2"))
    far, near = route("bk-a/in3", "bk-a/out1"), route("bk-b/in1", "bk-b/out1")
    plan = home.plan(far, near)
    assert order(plan) == {(far, near)}
    assert plan.shared == ports("bk-a/out2")


def test_a_report_that_makes_no_sense_counts_as_unknown():
    home = Home(policy=PRIVATE)
    good = {item.device_id: item for item in home.observations()}
    output, step = port("bk-b/out4"), route("bk-b/in1", "bk-b/out4")
    for routes in ({output: port("bk-a/in1")}, {output: port("bk-b/out1")}, {output: port("bk-b/in9")}):
        bad = {**good, "bk-b": DeviceObservation("bk-b", NOW, routes=routes)}
        assert home.refusal(step, observations=bad.values()) == ("policy_rejected", "bk-b/out4")
    nothing = {**good, "bk-b": DeviceObservation("bk-b", NOW, routes={output: None})}
    assert home.plan(step, observations=nothing.values())
    twice = [*home.observations(), good["bk-b"]]
    assert home.refusal(route("bk-a/in1", "bk-a/out1"), observations=twice) == ("policy_rejected", "bk-b")


@pytest.mark.parametrize("seed", range(150))
def test_random_scenes_are_never_harmful_and_never_refused_without_need(seed):
    """Against the rig: a plan is safe in every order, and a refusal means that no order of the scene is."""
    rng = random.Random(seed)
    name = rng.choice(["bench", "four-pc", "boxes"])
    home = Home(name)
    outputs = sorted(
        cable.source for cable in home.topology.connections if home.kinds[cable.source.device_id] in CAPABILITY
    )

    def command(output: PortRef) -> Route | SetLayout:
        inputs = sorted(
            cable.destination
            for cable in home.topology.connections
            if cable.destination.device_id == output.device_id
        )
        if rng.random() < 0.2:
            inputs = [PortRef(output.device_id, name) for name in KINDS[home.kinds[output.device_id]][0]]
        if home.kinds[output.device_id] == "multiview":
            return SetLayout(output, "quad") if rng.random() < 0.4 else SetLayout(output, "single", rng.choice(inputs))
        return Route(rng.choice(inputs), output)

    home.do(*map(command, outputs))
    steps: list[SceneAction] = [command(output) for output in rng.sample(outputs, 6)]
    if rng.random() < 0.3:
        steps.insert(rng.randrange(7), Wait(5))
    free = order(home.plan(*steps))

    cables = home.topology.connections
    sources = sorted(cable.source for cable in cables if home.kinds[cable.source.device_id] == "source")
    sinks = sorted(cable.destination for cable in cables if home.kinds[cable.destination.device_id] == "sink")
    home.with_policy(
        Policy(
            frozenset({rng.choice(sources)}),
            frozenset(rng.sample(sinks, 2)),
            frozenset(rng.sample(sinks, 1)) if rng.random() < 0.5 else frozenset(),
        )
    )
    try:
        plan = home.plan(*steps)
    except SceneRefusedError as error:
        assert error.outcome == "policy_rejected"
        assert not _some_order_is_safe(home, steps, free), error.detail
    else:
        assert free <= order(plan)
        assert_never_harmed(home, plan)

    # With one output unknown to the planner, what it still plans exposes nothing new on the real devices.
    hidden = rng.choice(outputs)
    mine = {step.output for step in steps if isinstance(step, Route | SetLayout)}
    in_doubt = any(hidden in path and mine & path for path in _private_paths(home))
    try:
        plan = home.plan(*steps, observations=_without(home, hidden))
    except SceneRefusedError as error:
        assert in_doubt or "is unknown" not in error.detail
        return
    assert not in_doubt
    assert_never_harmed(home, plan, excused=True)


def _some_order_is_safe(home: Home, steps: list[SceneAction], pairs: set[tuple[Any, Any]]) -> bool:
    start = home.start()
    safe = {frozenset[Any]()}
    for done in sorted(reached(steps, pairs) - safe, key=len):
        if any(done - {step} in safe for step in done) and not home.harmed_by(done, start):
            safe.add(done)
    home.do(*start)
    return frozenset(steps) in safe


def _private_paths(home: Home) -> list[set[PortRef]]:
    """The outputs on each cable path from a private source to a capture input."""
    todo = [[source] for source in home.policy.private_sources]
    paths = []
    while todo:
        path = todo.pop()
        for cable in home.topology.connections:
            if cable.source != path[-1]:
                continue
            if cable.destination in home.policy.capture_inputs:
                paths.append(set(path))
            outputs = {other.source for other in home.topology.connections} - set(path)
            todo.extend([*path, out] for out in outputs if out.device_id == cable.destination.device_id)
    return paths


# ------------------------------------------------------------------- limits


def test_a_large_scene_is_planned_and_a_larger_one_refused():
    home = Home()
    waits = [Wait(1)] * (MAX_ACTIONS - 1)
    assert len(home.plan(route("bk-a/in1", "bk-a/out1"), *waits).steps) == MAX_ACTIONS
    assert home.refusal(route("bk-a/in1", "bk-a/out1"), *waits, Wait(1)) == ("policy_rejected", "main")


def _wide(count: int) -> tuple[Home, list[Route]]:
    """A quad of ``count`` tiles into the capture input, all of them off, and a private source on the matrix."""
    numbers = range(1, count + 1)
    both = tuple(Port(f"in{n}", "input", n) for n in range(1, count + 2)) + tuple(
        Port(f"out{n}", "output", n) for n in numbers
    )
    devices = (
        TopologyDevice("bk-a", "wide", frozenset({"route"}), both),
        TopologyDevice("mv-a", "wide", frozenset({"layout"}), (*both[:count], Port("out1", "output", 1))),
        TopologyDevice("pc-1", "source", frozenset(), (Port("out", "output", 1),)),
        TopologyDevice("tv-1", "sink", frozenset(), (Port("in1", "input", 1),)),
    )
    cables = [Connection(f"tile-{n}", PortRef("bk-a", f"out{n}"), PortRef("mv-a", f"in{n}")) for n in numbers]
    cables += [Connection("in", port("pc-1/out"), port("bk-a/in1")), Connection("out", port("mv-a/out1"), port("tv-1/in1"))]
    home = Home()
    home.policy = Policy(private_sources=ports("pc-1/out"), capture_inputs=ports("tv-1/in1"))
    home.topology = Topology("install-a", home.policy.revision, devices, tuple(cables))
    return home, [route(f"bk-a/in{n + 1}", f"bk-a/out{n}") for n in numbers]


def test_too_many_steps_near_a_private_picture_are_refused_instead_of_trying_every_order():
    for count, planned in ((MAX_WATCHED_STEPS - 1, True), (MAX_WATCHED_STEPS, False)):
        home, routes = _wide(count)
        # The last tile starts on the private source, so the quad has to wait for its route.
        shown = {PortRef("bk-a", f"out{n}"): None for n in range(1, count)} | {routes[-1].destination: port("bk-a/in1")}
        observations = [
            DeviceObservation("bk-a", NOW, routes=shown),
            DeviceObservation("mv-a", NOW, layouts={port("mv-a/out1"): single("mv-a/in1", "mv-a/out1")}),
        ]
        steps = [*routes, quad("mv-a/out1")]
        if planned:
            assert (routes[-1], quad("mv-a/out1")) in order(home.plan(*steps, observations=observations))
        else:
            with pytest.raises(SceneRefusedError, match=f"more than {MAX_WATCHED_STEPS} steps"):
                home.plan(*steps, observations=observations)


def test_the_planner_cannot_reach_a_device_or_storage():
    tree = ast.parse(Path(scene_plan.__file__).read_text(encoding="utf-8"))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names}
    assert imported == {
        "__future__",
        "collections.abc",
        "datetime",
        "functools",
        "graphlib",
        "itertools",
        "re",
        "scene_permissions",
        "scene_types",
        "typing",
    }
