"""Turn a saved scene into a plan, or refuse it whole. A pure function: it reads only its arguments.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``, section "Planning".

A plan's steps can run in any order that ``after`` allows, and any of them can fail. So the
rules on protected and private pictures are checked for every set of finished steps that
``after`` allows, not only for the order in which the scene was written.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import cache
from graphlib import CycleError, TopologicalSorter
from itertools import combinations, pairwise
from typing import Literal, NoReturn

from .scene_permissions import Authority, PermissionRequest, Principal, check_scene_permission
from .scene_types import (
    Command,
    Connection,
    DeviceObservation,
    Direction,
    Outcome,
    PlannedStep,
    Policy,
    Port,
    PortRef,
    RequestBasis,
    Route,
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

#: Actions of a scene with all nested scenes written out. Nesting can double them at every level.
MAX_ACTIONS = 500
#: Cables followed while looking for the paths of one ``ShowSource``.
MAX_CABLES_FOLLOWED = 10_000
#: Steps that can change what a watched sink shows. Every combination of them is looked at: 2^12 = 4096.
MAX_WATCHED_STEPS = 12
#: Commands of other scenes on the way to one protected picture. Every combination of them may have arrived.
MAX_ON_THE_WAY = 4

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

#: How an output gets its picture, and from which inputs of its device.
#: "source" makes its own picture, "none" is known to show nothing, "unknown" may show any input
#: until it is observed or set, and "any" is a box that can be neither.
View = tuple[Literal["source", "none", "single", "quad", "unknown", "any"], tuple[PortRef, ...]]
#: What outputs show. A missing output is unknown.
State = Mapping[PortRef, View]
#: What goes wrong, and at which sink.
Harm = tuple[str, PortRef]


def plan_scene(
    scene_id: str,
    *,
    topology: Topology,
    policy: Policy,
    scenes: Iterable[Scene],
    observations: Iterable[DeviceObservation],
    authority: Authority,
    principal: Principal,
    now: datetime,
    valid_for: timedelta,
    fenced: Collection[PortRef] = (),
    under_way: Iterable[Command] = (),
) -> ScenePlan:
    """The plan of a saved scene, or ``SceneRefusedError``. Nothing is read or sent.

    ``fenced`` outputs may change at any time, so they are unknown whatever was observed. ``under_way`` are the
    commands of other scenes that may or may not have arrived: the plan must be safe either way.
    """
    if now.tzinfo is None or valid_for <= timedelta(0):
        raise ValueError("a plan needs a timezone-aware time and a positive validity")
    wiring = _Wiring(topology)
    if topology.policy_revision != policy.revision:
        _refuse("policy_rejected", "the topology belongs to another policy")
    _check_policy_ports(wiring, policy)

    used = _resolve(scene_id, topology.installation_id, scenes)
    actions = _expand(wiring, used, scene_id)
    commands = [action for action in actions if not isinstance(action, Wait)]
    _check_permission(topology.installation_id, authority, principal, commands)
    actions = _without_repeats(actions)

    observed = _observed_state(wiring, observations)
    before = {output: view for output, view in observed.items() if output not in fenced}
    pending = [
        (command.output, view)
        for command in under_way
        if (view := _view_or_none(wiring, command)) and view != observed.get(command.output)
    ]
    changes = {action.output: _view(wiring, action) for action in actions if not isinstance(action, Wait)}
    final = {**before, **changes}
    after = _scene_order(wiring, actions, before, final)
    _add_safe_order(wiring, policy, actions, observed, before, pending, changes, after)

    names = [f"step-{number}" for number in range(1, len(actions) + 1)]
    steps = tuple(
        PlannedStep(
            name,
            None if isinstance(action, Wait) else action,
            action.milliseconds if isinstance(action, Wait) else 0,
            tuple(names[i] for i in sorted(direct)),
        )
        for name, action, direct in zip(names, actions, _direct_only(after), strict=True)
    )
    # Nothing can write to a source's output, so only the outputs of switches need a lock.
    used_outputs = {output for output in wiring.upstream(changes, final) if wiring.switches(output.device_id)}
    revisions = {name: _revision_of(scene) for name, scene in used.items()}
    return ScenePlan(
        installation_id=topology.installation_id,
        scene_id=scene_id,
        scene_revision=revisions.pop(scene_id),
        dependency_revisions=tuple(sorted(revisions.items())),
        topology_revision=topology.revision,
        policy_revision=policy.revision,
        authority_epoch=authority.epoch,
        principal_id=principal.principal_id,
        expires_at=now.astimezone(UTC) + valid_for,
        steps=steps,
        exclusive=frozenset(changes),
        shared=frozenset(used_outputs - changes.keys()),
    )


def switched_devices(scene_id: str, topology: Topology, scenes: Iterable[Scene]) -> frozenset[str]:
    """The devices that the scene really gives a command to, which can be fewer than it names. Refused as in a plan."""
    actions = _expand(_Wiring(topology), _resolve(scene_id, topology.installation_id, scenes), scene_id)
    return frozenset(action.device_id for action in actions if not isinstance(action, Wait))


def request_basis(
    scene_id: str, *, topology: Topology, policy: Policy, scenes: Iterable[Scene], authority: Authority,
    principal: Principal,
) -> RequestBasis:
    """What a plan of this scene would be based on. It needs no device; refused if the scene is not a valid one."""
    revisions = {name: _revision_of(scene) for name, scene in _resolve(scene_id, topology.installation_id, scenes).items()}
    return RequestBasis(
        installation_id=topology.installation_id,
        scene_id=scene_id,
        scene_revision=revisions.pop(scene_id),
        dependency_revisions=tuple(sorted(revisions.items())),
        topology_revision=topology.revision,
        policy_revision=policy.revision,
        authority_epoch=authority.epoch,
        principal_id=principal.principal_id,
    )


def _refuse(outcome: Outcome, detail: str, subject: str | PortRef | None = None) -> NoReturn:
    """Refuse and name the subject, unless it is no valid ID: such text could hold an address or a password."""
    parts = (subject.device_id, subject.port_id) if isinstance(subject, PortRef) else (subject or "",)
    raise SceneRefusedError(outcome, detail, "/".join(parts) if all(map(_ID.fullmatch, parts)) else None)


# ------------------------------------------------------------------ topology


class _Wiring:
    """A topology with the lookups that planning needs. It refuses what the types do not check."""

    def __init__(self, topology: Topology) -> None:
        self.devices: dict[str, TopologyDevice] = {}
        self.ports: dict[PortRef, Port] = {}
        self.inputs: dict[str, tuple[PortRef, ...]] = {}
        #: The output at the other end of the cable into an input.
        self.feed: dict[PortRef, PortRef] = {}
        self.cables_from: dict[PortRef, list[Connection]] = {}
        for device in topology.devices:
            self._add_device(device)
        for cable in topology.connections:
            if not _ID.fullmatch(cable.connection_id):
                _refuse("policy_rejected", "a cable ID is invalid")
            if cable.destination in self.feed:
                _refuse("policy_rejected", "two cables go into one input", cable.destination)
            self.feed[cable.destination] = cable.source
            self.cables_from.setdefault(cable.source, []).append(cable)
        self.sink_feeds = [output for port, output in self.feed.items() if not self.switches(port.device_id)]
        try:
            _ = topology.revision
        except ValueError:
            _refuse("policy_rejected", "the topology has no canonical form")

    def _add_device(self, device: TopologyDevice) -> None:
        if not _ID.fullmatch(device.device_id):
            _refuse("policy_rejected", "a device ID is invalid")
        self.devices[device.device_id] = device
        for port in device.ports:
            if not _ID.fullmatch(port.port_id):
                _refuse("policy_rejected", "a port ID is invalid", device.device_id)
            self.ports[PortRef(device.device_id, port.port_id)] = port
        self.inputs[device.device_id] = tuple(
            PortRef(device.device_id, port.port_id)
            for port in sorted(device.ports, key=lambda port: port.number)
            if port.direction == "input"
        )

    def is_port(self, ref: PortRef, direction: Direction) -> bool:
        return ref in self.ports and self.ports[ref].direction == direction

    def can(self, device_id: str, capability: str) -> bool:
        return device_id in self.devices and capability in self.devices[device_id].capabilities

    def switches(self, device_id: str) -> bool:
        """Whether a step can set the device's outputs."""
        return self.can(device_id, "route") or self.can(device_id, "layout")

    def view(self, output: PortRef, state: State) -> View:
        inputs = self.inputs[output.device_id]
        if self.switches(output.device_id):
            return state.get(output) or ("unknown", inputs)
        if not inputs:
            return "source", ()
        # A box such as a splitter. With one input there is no doubt what it shows.
        return "single" if len(inputs) == 1 else "any", inputs

    def upstream(self, outputs: Iterable[PortRef], *states: State) -> set[PortRef]:
        """These outputs and all that feed them if every output is as in any one of the states.

        With one empty state every switch is unknown, so this follows all cables.
        """
        found: set[PortRef] = set()
        todo = list(outputs)
        while todo:
            output = todo.pop()
            if output in found:
                continue
            found.add(output)
            shown = {port for state in states for port in self.view(output, state)[1]}
            todo.extend(self.feed[port] for port in shown if port in self.feed)
        return found

    def _origin(self, at: PortRef, state: State) -> tuple[str, PortRef | None, tuple[PortRef, ...]]:
        """Where the picture at an input is made: a source, a quad, an unknown switch, a box, or nowhere."""
        passed: set[PortRef] = set()
        while (output := self.feed.get(at)) is not None and output not in passed:
            passed.add(output)
            kind, inputs = self.view(output, state)
            if kind != "single":
                return kind, None if kind in ("none", "quad") else output, inputs
            at = inputs[0]
        return "none", None, ()  # no cable, or a loop

    def same_picture(self, sink: PortRef, before: State, now: State) -> bool:
        """Whether the sink certainly shows the same, tile by tile. An unknown switch or a box equals only itself."""
        todo, compared = [(sink, sink)], set()
        while todo:
            pair = todo.pop()
            if pair in compared:
                continue
            compared.add(pair)
            *old, old_inputs = self._origin(pair[0], before)
            *new, new_inputs = self._origin(pair[1], now)
            if old != new or len(old_inputs) != len(new_inputs):
                return False
            todo.extend(zip(old_inputs, new_inputs, strict=True))
        return True


def _check_policy_ports(wiring: _Wiring, policy: Policy) -> None:
    """A limit on a port that does not exist would silently protect nothing."""
    limits: tuple[tuple[frozenset[PortRef], Direction], ...] = (
        (policy.private_sources, "output"),
        (policy.capture_inputs, "input"),
        (policy.protected_inputs, "input"),
    )
    for ports, direction in limits:
        for port in sorted(ports):
            if not wiring.is_port(port, direction):
                _refuse("policy_rejected", f"the policy names an {direction} that does not exist", port)


# -------------------------------------------------------------------- scenes


def _resolve(scene_id: str, installation_id: str, scenes: Iterable[Scene]) -> dict[str, Scene]:
    """The scene and everything it depends on, by ID."""
    saved: dict[str, Scene] = {}
    for scene in scenes:
        if scene.scene_id in saved:
            _refuse("policy_rejected", "two scenes have the same ID", scene.scene_id)
        saved[scene.scene_id] = scene

    used: dict[str, Scene] = {}
    todo = [scene_id]
    while todo:
        name = todo.pop()
        if name in used:
            continue
        if name not in saved:
            _refuse("policy_rejected", "a scene does not exist", name)
        scene = used[name] = saved[name]
        if scene.installation_id != installation_id:
            _refuse("installation_mismatch", "a scene belongs to another installation", name)
        if scene.scope == "local" and len(scene.device_ids) != 1:
            _refuse("policy_rejected", "a local scene names exactly one device", name)
        for step in scene.steps:
            if not isinstance(step, Wait | Route | SetLayout | ShowSource) and step.scene_id not in scene.dependency_ids:
                _refuse("policy_rejected", "a scene runs another one that it does not declare", name)
        _revision_of(scene)
        todo.extend(sorted(scene.dependency_ids, reverse=True))
    try:
        TopologicalSorter({name: sorted(scene.dependency_ids) for name, scene in used.items()}).prepare()
    except CycleError:
        _refuse("policy_rejected", "the scene runs itself again", scene_id)
    return used


def _revision_of(scene: Scene) -> str:
    try:
        return scene.revision
    except ValueError:
        _refuse("policy_rejected", "a scene has no canonical form", scene.scene_id)


def _expand(wiring: _Wiring, used: Mapping[str, Scene], scene_id: str) -> list[Command | Wait]:
    """Every command and wait of the scene in its order, with nested scenes and sources written out."""
    result: list[Command | Wait] = []
    root = used[scene_id]
    todo: list[tuple[SceneAction, frozenset[str]]] = [(step, root.device_ids) for step in reversed(root.steps)]
    count = 0
    while todo:
        count += 1
        if count > MAX_ACTIONS:
            _refuse("policy_rejected", f"the scene has more than {MAX_ACTIONS} actions", scene_id)
        action, allowed = todo.pop()
        if isinstance(action, Wait):
            result.append(action)
            continue
        if isinstance(action, ShowSource):
            commands = _path_commands(wiring, action)
        elif isinstance(action, Route | SetLayout):
            commands = [action]
        else:
            nested = used[action.scene_id]
            # A nested scene stays on its own devices and on those of the scene that runs it.
            todo.extend((step, allowed & nested.device_ids) for step in reversed(nested.steps))
            continue
        for command in commands:
            if command.device_id not in allowed:
                _refuse("policy_rejected", "a step is on a device that the scene does not name", command.device_id)
            _view(wiring, command)
        result.extend(commands)
    return result


def _view(wiring: _Wiring, command: Command) -> View:
    """What the output shows after the command; refused if the device cannot do it."""
    view = _view_or_none(wiring, command)
    if view is None:
        _refuse("policy_rejected", "a step does not fit its device", command.output)
    return view


def _view_or_none(wiring: _Wiring, command: Command) -> View | None:
    output = command.output
    capability = "route" if isinstance(command, Route) else "layout"
    if not wiring.is_port(output, "output") or not wiring.can(output.device_id, capability):
        return None
    shown = command.source if isinstance(command, Route) else command.input
    if shown is None:
        return "quad", wiring.inputs[output.device_id]
    return ("single", (shown,)) if shown in wiring.inputs[output.device_id] else None


def _path_commands(wiring: _Wiring, show: ShowSource) -> list[Command]:
    """The commands along the only path from the source to the sink, from the source on."""
    for port, direction in ((show.source, "output"), (show.destination, "input")):
        if port not in wiring.ports or wiring.ports[port].direction != direction or wiring.switches(port.device_id):
            _refuse("policy_rejected", "a picture goes from a source's output to a sink's input", port)

    wanted = set(show.via)
    paths = [path for path in _paths(wiring, show) if wanted <= {cable.connection_id for cable in path}]
    # Naming every cable of a path decides, even if a longer path uses the same cables.
    paths = [path for path in paths if len(path) == len(wanted)] or paths
    if len(paths) != 1:
        detail = "more than one path leads to the sink" if paths else "no such path leads to the sink"
        _refuse("policy_rejected", detail, show.destination)
    return [
        Route(cable.destination, following.source)
        if wiring.can(following.source.device_id, "route")
        else SetLayout(following.source, "single", cable.destination)
        for cable, following in pairwise(paths[0])
        if wiring.switches(following.source.device_id)
    ]


def _paths(wiring: _Wiring, show: ShowSource) -> list[tuple[Connection, ...]]:
    """All paths that use no output twice. A path may pass a matrix twice, for example around a multiviewer.

    It also passes a splitter, but no box with several inputs: no step can make that show the source.
    """
    if show.destination not in wiring.feed:
        return []
    leading = wiring.upstream([wiring.feed[show.destination]], {})
    paths: list[tuple[Connection, ...]] = []
    todo: list[tuple[Connection, ...]] = [(cable,) for cable in wiring.cables_from.get(show.source, [])]
    followed = 0
    while todo:
        followed += 1
        if followed > MAX_CABLES_FOLLOWED:
            _refuse("policy_rejected", "there are too many paths to the sink", show.destination)
        path = todo.pop()
        end = path[-1].destination
        if end == show.destination:
            paths.append(path)
        elif wiring.switches(end.device_id) or len(wiring.inputs[end.device_id]) == 1:
            passed = {cable.source for cable in path}
            todo.extend(
                (*path, cable)
                for output in leading - passed
                if output.device_id == end.device_id
                for cable in wiring.cables_from[output]
            )
    return paths


def _check_permission(
    installation_id: str, authority: Authority, principal: Principal, commands: list[Command]
) -> None:
    effects = tuple(command.effect for command in commands)
    decision = check_scene_permission(
        installation_id, authority, principal, PermissionRequest(installation_id, authority.epoch, effects)
    )
    if decision.outcome != "permitted":
        device_id = commands[decision.rejected_effects[0][0]].device_id if decision.rejected_effects else None
        _refuse(decision.outcome, "the caller may not run this scene", device_id)


def _without_repeats(actions: list[Command | Wait]) -> list[Command | Wait]:
    """Each output once, where the scene sets it first. Two different contents are a conflict."""
    result: list[Command | Wait] = []
    content: dict[PortRef, Command] = {}
    for action in actions:
        if isinstance(action, Wait):
            result.append(action)
        elif action.output not in content:
            content[action.output] = action
            result.append(action)
        elif content[action.output] != action:
            _refuse("policy_rejected", "two steps give one output different content", action.output)
    return result


# --------------------------------------------------------------------- order


def _observed_state(wiring: _Wiring, observations: Iterable[DeviceObservation]) -> dict[PortRef, View]:
    """What the devices reported. A report that does not fit the topology leaves its output unknown."""
    state: dict[PortRef, View] = {}
    seen: set[str] = set()
    for observation in observations:
        if observation.device_id in seen:
            _refuse("policy_rejected", "a device has two current observations", observation.device_id)
        seen.add(observation.device_id)
        for output, source in observation.routes.items():
            if output.device_id != observation.device_id or output in observation.layouts:
                continue
            if source is None and wiring.is_port(output, "output") and wiring.can(output.device_id, "route"):
                state[output] = "none", ()
            elif source in wiring.inputs.get(output.device_id, ()) and (
                view := _view_or_none(wiring, Route(source, output))
            ):
                state[output] = view
        for output, layout in observation.layouts.items():
            if output.device_id != observation.device_id or output in observation.routes or layout.output != output:
                continue
            if view := _view_or_none(wiring, layout):
                state[output] = view
    return state


class PictureGuard:
    """Recheck one command against all cable paths to the sinks it could affect."""

    def __init__(self, topology: Topology, policy: Policy, command: Command) -> None:
        self._command = command
        wiring = self._wiring = _Wiring(topology)
        captures, protected = set[PortRef](), set[PortRef]()
        self.outputs: set[PortRef] = set()
        for sink in (policy.capture_inputs | policy.protected_inputs) & wiring.feed.keys():
            # Follow even unselected cables. A selector can move during a wait.
            path = wiring.upstream([wiring.feed[sink]], {})
            if command.output not in path:
                continue
            if sink in policy.capture_inputs and path & policy.private_sources:
                captures.add(sink)
            if sink in policy.protected_inputs:
                protected.add(sink)
            if sink in captures or sink in protected:
                self.outputs.update(out for out in path if wiring.switches(out.device_id))
        self._policy = Policy(policy.private_sources, frozenset(captures), frozenset(protected))

    def check(self, observations: Iterable[DeviceObservation], fenced: Collection[PortRef],
              under_way: Iterable[Command]) -> None:
        wiring, command = self._wiring, self._command
        observed = _observed_state(wiring, observations)
        if not self.outputs <= observed.keys() or not self.outputs.isdisjoint(fenced):
            _refuse("policy_rejected", "the picture path is not verified")
        pending = [
            (other.output, _view(wiring, other)) for other in under_way
            if other.output in self.outputs and other.output != command.output
        ]
        changes = {command.output: _view(wiring, command)}
        _add_safe_order(wiring, self._policy, [command], observed, observed, pending, changes, [set()])


def _scene_order(wiring: _Wiring, actions: list[Command | Wait], before: State, final: State) -> list[set[int]]:
    """For every action the earlier ones it must follow: on its path, or on the other side of a wait."""
    outputs = [action.output for action in actions if not isinstance(action, Wait)]
    signals = [_signals(wiring, outputs, state) for state in (before, final)]
    after: list[set[int]] = []
    last_wait: set[int] = set()
    since_wait: dict[int, PortRef] = {}
    for index, action in enumerate(actions):
        if isinstance(action, Wait):
            after.append(set(since_wait) or last_wait)
            last_wait, since_wait = {index}, {}
            continue
        on_path = {
            i
            for i, output in since_wait.items()
            if any(output in passed[action.output] or action.output in passed[output] for passed in signals)
        }
        after.append(on_path | last_wait)
        since_wait[index] = action.output
    return after


def _signals(wiring: _Wiring, outputs: list[PortRef], state: State) -> dict[PortRef, set[PortRef]]:
    """For each output the ones that a signal passes on its way from a source through it to a sink."""
    shown = wiring.upstream(wiring.sink_feeds, state)
    feeds = {output: wiring.upstream([output], state) for output in outputs}
    fed = {output for output in outputs if any(not wiring.switches(port.device_id) for port in feeds[output])}
    return {output: feeds[output] & fed if output in shown else set() for output in outputs}


def _direct_only(after: list[set[int]]) -> list[set[int]]:
    """Without the predecessors that follow from others."""
    earlier: dict[int, set[int]] = {}
    for index in TopologicalSorter(dict(enumerate(after))).static_order():
        earlier[index] = after[index].union(*(earlier[i] for i in after[index]))
    return [direct - set[int]().union(*(earlier[i] for i in direct)) for direct in after]


def _add_safe_order(
    wiring: _Wiring,
    policy: Policy,
    actions: list[Command | Wait],
    observed: State,
    before: State,
    pending: list[tuple[PortRef, View]],
    changes: State,
    after: list[set[int]],
) -> None:
    """Add to ``after`` what the protected and private pictures need, or refuse."""
    _refuse_unknown_paths(wiring, policy, before, changes)
    # An unknown output that is left can only be on private paths that no step is on. The scene cannot
    # expose a picture there, so for the capture inputs it counts as showing nothing, or with a fence as what it
    # was seen to show: a picture that is exposed now stays exposed.
    nothing: View = ("none", ())
    settled = {**dict.fromkeys((output for output in wiring.ports if wiring.switches(output.device_id)), nothing), **observed}
    arrived = [{**settled, output: view} for output, view in pending]
    captures, protected, touched = _watched_sinks(wiring, policy, before, settled, pending, changes)
    if not captures and not protected:
        return
    steps = [i for i, action in enumerate(actions) if not isinstance(action, Wait) and action.output in touched]
    if len(steps) > MAX_WATCHED_STEPS:
        detail = f"more than {MAX_WATCHED_STEPS} steps can change a protected or private picture"
        _refuse("policy_rejected", detail, [*captures, *protected][0])
    outputs = [action.output for action in (actions[i] for i in steps) if not isinstance(action, Wait)]

    @cache
    def harmed(done: int) -> Harm | None:
        """What is wrong once exactly these steps are done, one bit for each step."""
        new = {output: changes[output] for bit, output in enumerate(outputs) if done >> bit & 1}
        for sink in captures:
            states = ({**state, **new} for state in (settled, *arrived))
            if policy.private_sources & wiring.upstream([wiring.feed[sink]], *states):
                return "a private picture reaches a capture input", sink
        for sink, arrivals in protected.items():
            if not all(wiring.same_picture(sink, before, {**before, **arrival, **new}) for arrival in arrivals):
                return "a protected picture changes", sink
        return None

    if at_the_end := harmed((1 << len(steps)) - 1):
        _refuse("policy_rejected", *at_the_end)

    earlier: list[set[int]] = []  # everything that comes before a step, also indirectly
    for direct in after:
        earlier.append(direct.union(*(earlier[i] for i in direct)))
    needs = [sum(1 << bit for bit, i in enumerate(steps) if i in earlier[step]) for step in steps]
    # If a picture is exposed already, the very first step of the plan has to end that.
    exposed = harmed(0)
    first = [bit for bit, step in enumerate(steps) if not exposed or not earlier[step]]
    if first and _always_safe(needs, harmed):
        order = first
    else:
        order = _safe_order(needs, first, harmed)
        if not order:
            _refuse("policy_rejected", "no order of the steps keeps this sink safe", [*captures, *protected][0])
        for one, other in _needed_pairs(needs, order, harmed):
            after[steps[other]].add(steps[one])
    if exposed:
        for index, direct in enumerate(after):
            if not direct and index not in steps:
                direct.add(steps[order[0]])


def _refuse_unknown_paths(wiring: _Wiring, policy: Policy, before: State, changes: State) -> None:
    """Refuse a step on a cable path from a private source to a capture input if any output there is unknown."""
    for sink in sorted(policy.capture_inputs & wiring.feed.keys()):
        feeds = {output: wiring.upstream([output], {}) for output in wiring.upstream([wiring.feed[sink]], {})}
        private = sorted(output for output, feeding in feeds.items() if policy.private_sources & feeding)
        for output in private:
            if wiring.view(output, before)[0] == "unknown" and any(
                step in feeds[output] or output in feeds[step] for step in private if step in changes
            ):
                _refuse("policy_rejected", "an output between a private source and a capture input is unknown", output)


def _watched_sinks(
    wiring: _Wiring,
    policy: Policy,
    before: State,
    settled: State,
    pending: list[tuple[PortRef, View]],
    changes: State,
) -> tuple[list[PortRef], dict[PortRef, list[State]], set[PortRef]]:
    """The capture and the protected inputs that need a check, and the changed outputs that can reach them.

    A protected input comes with every set of commands under way that may have arrived when a step is done.
    """
    changed = {output for output, view in changes.items() if before.get(output) != view}
    captures: list[PortRef] = []
    protected: dict[PortRef, list[State]] = {}
    touched: set[PortRef] = set()
    for sink in sorted(policy.capture_inputs & wiring.feed.keys()):
        arrived = [{**settled, output: view} for output, view in pending]
        possible = wiring.upstream([wiring.feed[sink]], settled, {**settled, **changes}, *arrived)
        if policy.private_sources & possible:
            captures.append(sink)
            touched |= possible & changed
    for sink in sorted(policy.protected_inputs & wiring.feed.keys()):
        arrived = [{**before, output: view} for output, view in pending]
        possible = wiring.upstream([wiring.feed[sink]], before, {**before, **changes}, *arrived)
        if possible & changed:
            on_the_way = [(output, view) for output, view in pending if output in possible - changes.keys()]
            if len(on_the_way) > MAX_ON_THE_WAY:
                _refuse("policy_rejected", "other scenes are changing the switches on the way to this picture", sink)
            protected[sink] = [
                dict(some) for count in range(len(on_the_way) + 1) for some in combinations(on_the_way, count)
            ]
            touched |= possible & changed
    return captures, protected, touched


def _always_safe(needs: list[int], harmed: Callable[[int], Harm | None]) -> bool:
    """Whether no sink is harmed after any step, in every order in which each step follows its needs."""
    reached, todo = {0}, [0]
    while todo:
        done = todo.pop()
        for bit, need in enumerate(needs):
            following = done | 1 << bit
            if following in reached or need & ~done:
                continue
            if harmed(following):
                return False
            reached.add(following)
            todo.append(following)
    return True


def _safe_order(needs: list[int], first: list[int], harmed: Callable[[int], Harm | None]) -> list[int]:
    """One order of all steps that harms no sink, as close to the scene's as possible; empty if there is none."""
    tried: set[int] = set()
    todo: list[list[int]] = [[bit] for bit in reversed(first) if not needs[bit]]
    while todo:
        order = todo.pop()
        done = sum(1 << bit for bit in order)
        if done in tried or harmed(done):
            continue
        tried.add(done)
        if len(order) == len(needs):
            return order
        todo.extend(
            [*order, bit]
            for bit in reversed(range(len(needs)))
            if not done >> bit & 1 and not needs[bit] & ~done
        )
    return []


def _needed_pairs(
    needs: list[int], order: list[int], harmed: Callable[[int], Harm | None]
) -> list[tuple[int, int]]:
    """The pairs of a safe order that safety needs. The others would only make independent steps wait."""
    pairs = [(one, other) for i, one in enumerate(order) for other in order[i + 1 :] if not needs[other] >> one & 1]
    strict = list(needs)
    for one, other in pairs:
        strict[other] |= 1 << one
    needed = []
    for one, other in pairs:
        strict[other] ^= 1 << one
        if not _always_safe(strict, harmed):
            strict[other] ^= 1 << one
            needed.append((one, other))
    return needed
