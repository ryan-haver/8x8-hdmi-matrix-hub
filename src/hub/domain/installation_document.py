"""The saved form of a multi-matrix installation: its setup, its scenes and what starts them.

``parse_*`` turns JSON from a client or from disk into the types of the scene engine, or
raises :class:`DocumentError` with the place of the first mistake. Pure: no files, no
network. The format is in ``docs/api/MULTI_MATRIX_API_V1.md``.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from ..persistence.multi_matrix_registry import is_identifier
from .scene_permissions import Principal
from .scene_triggers import Once, Trigger, Weekly
from .scene_types import (
    Connection,
    Policy,
    Port,
    PortRef,
    Route,
    RunScene,
    Scene,
    SceneAction,
    SetLayout,
    ShowSource,
    Topology,
    TopologyDevice,
    Wait,
)

T = TypeVar("T")

#: The caller for whom the hub's own screens and buttons act. It may use every matrix.
OPERATOR = "operator"
MAX_NAME = 80
MAX_ITEMS = 256
MAX_STEPS = 128


@dataclass(frozen=True)
class Model:
    capabilities: frozenset[str]
    inputs: int
    outputs: int
    #: The hub has a driver for it. The other models only describe the wiring.
    can_connect: bool


#: Devices whose ports the hub knows. Every other model is a plain source, sink or splitter.
MODELS = {
    "bk-808": Model(frozenset({"route"}), 8, 8, True),
    "multiviewer": Model(frozenset({"layout"}), 4, 2, False),
}


class DocumentError(ValueError):
    """What is wrong, and where. Never repeats the value, which could be a password."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__(f"{path}: {detail}")
        self.path = path
        self.detail = detail


@dataclass(frozen=True)
class Link:
    """Where a matrix answers, and the hardware address that proves it is the right one."""

    host: str
    port: int
    hardware_address: str


@dataclass(frozen=True)
class Setup:
    topology: Topology
    policy: Policy
    links: Mapping[str, Link]
    principals: Mapping[str, Principal]
    zone: ZoneInfo


def digest(document: object) -> str:
    """The revision a client sends back with a change. It covers names too, unlike the engine's revisions."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ----------------------------------------------------------------- setup


def parse_setup(document: object, installation_id: str) -> Setup:
    """``{time_zone, devices, connections, policy, clients}``."""
    body = _object(document, "setup", {"time_zone", "devices", "connections", "policy", "clients"})
    links: dict[str, Link] = {}
    devices = tuple(
        _device(item, path, links) for item, path in _items(body["devices"], "setup.devices")
    )
    addresses = [link.hardware_address for link in links.values()]
    if len(set(addresses)) != len(addresses):
        # Two IDs for one matrix would get two locks, and two scenes could write to it at once.
        raise DocumentError("setup.devices", "two devices have the same hardware address")
    limits = _object(body["policy"], "setup.policy", {"private_sources", "capture_inputs", "protected_inputs"})
    policy = Policy(**{
        name: frozenset(_port(item, path) for item, path in _items(limits[name], f"setup.policy.{name}"))
        for name in limits
    })
    # Older editors only marked the ports present when a recorder was created.
    # Enforce its full input set on every load, without rewriting the document.
    recorder_inputs = frozenset(
        PortRef(device.device_id, port.port_id)
        for device in devices if device.model_id == "hdmi-capture"
        for port in device.ports if port.direction == "input"
    )
    policy = replace(policy, capture_inputs=policy.capture_inputs | recorder_inputs)
    directions = {
        PortRef(device.device_id, port.port_id): port.direction for device in devices for port in device.ports
    }
    for name, direction in (("private_sources", "output"), ("capture_inputs", "input"), ("protected_inputs", "input")):
        if any(directions.get(port) != direction for port in getattr(policy, name)):
            raise DocumentError(f"setup.policy.{name}", f"names something that is no {direction} of a device")
    cables = []
    for item, path in _items(body["connections"], "setup.connections"):
        cable = _object(item, path, {"connection_id", "from", "to"})
        connection_id = _id(cable["connection_id"], f"{path}.connection_id")
        cables.append(Connection(connection_id, _port(cable["from"], f"{path}.from"), _port(cable["to"], f"{path}.to")))
    if len({cable.destination for cable in cables}) != len(cables):
        raise DocumentError("setup.connections", "two cables end at the same input")
    topology = _valid("setup", lambda: Topology(installation_id, policy.revision, devices, tuple(cables)))
    controlled = frozenset(device.device_id for device in devices if device.capabilities)
    principals = {OPERATOR: Principal(installation_id, OPERATOR, controlled)}
    for item, path in _items(body["clients"], "setup.clients"):
        client = _object(item, path, {"client_id", "device_ids"})
        client_id = _id(client["client_id"], f"{path}.client_id")
        if client_id in principals:
            raise DocumentError(f"{path}.client_id", "is already used")
        allowed = _ids(client["device_ids"], f"{path}.device_ids")
        if not allowed <= controlled:
            raise DocumentError(f"{path}.device_ids", "names a device that cannot be controlled")
        principals[client_id] = Principal(installation_id, client_id, allowed)
    return Setup(topology, policy, links, principals, _zone(body["time_zone"], "setup.time_zone"))


def _device(document: object, path: str, links: dict[str, Link]) -> TopologyDevice:
    body = _object(document, path, {"device_id", "name", "model_id", "ports", "connection"})
    device_id = _id(body["device_id"], f"{path}.device_id")
    _text(body["name"], f"{path}.name")
    model_id = _id(body["model_id"], f"{path}.model_id")
    model = MODELS.get(model_id)
    ports = []
    for item, where in _items(body["ports"], f"{path}.ports"):
        port = _object(item, where, {"port_id", "name", "direction", "number"})
        _text(port["name"], f"{where}.name")
        port_id, direction, number = _id(port["port_id"], f"{where}.port_id"), port["direction"], port["number"]
        ports.append(_valid(where, functools.partial(Port, port_id, direction, number)))
        if model and number > (model.inputs if direction == "input" else model.outputs):
            raise DocumentError(f"{where}.number", "is a port that this model does not have")
    if body["connection"] is not None:
        if model is None or not model.can_connect:
            raise DocumentError(f"{path}.connection", "the hub cannot connect to this model")
        links[device_id] = _link(body["connection"], f"{path}.connection")
    return _valid(path, lambda: TopologyDevice(device_id, model_id, model.capabilities if model else frozenset(),
                                               tuple(ports)))


def _link(document: object, path: str) -> Link:
    body = _object(document, path, {"host", "port", "hardware_address"})
    host, port = _text(body["host"], f"{path}.host", 253), body["port"]
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", host):
        raise DocumentError(f"{path}.host", "is a host name or an IP address, without a scheme or a login")
    if type(port) is not int or not 1 <= port <= 65535:
        raise DocumentError(f"{path}.port", "is a number from 1 to 65535")
    address = body["hardware_address"]
    if not isinstance(address, str) or not re.fullmatch(r"[0-9A-Fa-f]{2}([:-]?[0-9A-Fa-f]{2}){5}", address):
        raise DocumentError(f"{path}.hardware_address", "is a MAC address")
    return Link(host.lower(), port, re.sub("[:-]", "", address).lower())


# ---------------------------------------------------------------- scenes


def parse_scene(document: object, installation_id: str) -> Scene:
    """``{scene_id, name, scope, device_ids, steps}``. The scenes it runs are its dependencies."""
    body = _object(document, "scene", {"scene_id", "name", "scope", "device_ids", "steps"})
    scene_id = _id(body["scene_id"], "scene.scene_id")
    name = _text(body["name"], "scene.name")
    steps = tuple(_step(item, path) for item, path in _items(body["steps"], "scene.steps", MAX_STEPS))
    if not steps:
        raise DocumentError("scene.steps", "a scene has at least one step")
    scene = Scene(
        scene_id=scene_id,
        installation_id=installation_id,
        name=name,
        scope=body["scope"],
        device_ids=_ids(body["device_ids"], "scene.device_ids"),
        dependency_ids=frozenset(step.scene_id for step in steps if isinstance(step, RunScene)),
        steps=steps,
    )
    _valid("scene", lambda: scene.revision)
    return scene


def _step(document: object, path: str) -> SceneAction:
    kind = document.get("kind") if isinstance(document, dict) else None
    if kind == "show_source":
        body = _object(document, path, {"kind", "source", "destination", "via"})
        via = tuple(_id(item, where) for item, where in _items(body["via"], f"{path}.via"))
        return ShowSource(_port(body["source"], f"{path}.source"), _port(body["destination"], f"{path}.destination"), via)
    if kind == "route":
        body = _object(document, path, {"kind", "device_id", "source_port_id", "destination_port_id"})
        device_id = _id(body["device_id"], f"{path}.device_id")
        return Route(
            PortRef(device_id, _id(body["source_port_id"], f"{path}.source_port_id")),
            PortRef(device_id, _id(body["destination_port_id"], f"{path}.destination_port_id")),
        )
    if kind == "set_layout":
        body = _object(document, path, {"kind", "device_id", "output_port_id", "mode", "input_port_id"})
        device_id, shown = _id(body["device_id"], f"{path}.device_id"), body["input_port_id"]
        output = PortRef(device_id, _id(body["output_port_id"], f"{path}.output_port_id"))
        single = None if shown is None else PortRef(device_id, _id(shown, f"{path}.input_port_id"))
        return _valid(path, lambda: SetLayout(output, body["mode"], single))
    if kind == "wait":
        body = _object(document, path, {"kind", "milliseconds"})
        return _valid(path, lambda: Wait(body["milliseconds"]))
    if kind == "run_scene":
        body = _object(document, path, {"kind", "scene_id"})
        return RunScene(_id(body["scene_id"], f"{path}.scene_id"))
    raise DocumentError(f"{path}.kind", "is show_source, route, set_layout, wait or run_scene")


def unknown_reference(scene: Scene, topology: Topology, scene_ids: Collection[str]) -> str | None:
    """The first thing the scene names that does not exist, or None."""
    controlled = {device.device_id for device in topology.devices if device.capabilities}
    ports = {PortRef(device.device_id, port.port_id) for device in topology.devices for port in device.ports}
    cables = {cable.connection_id for cable in topology.connections}
    for device_id in sorted(scene.device_ids - controlled):
        return f"{device_id} is not a device that can be controlled"
    for step in scene.steps:
        if isinstance(step, RunScene):
            if step.scene_id not in scene_ids:
                return f"there is no scene {step.scene_id}"
        elif not isinstance(step, Wait):
            named = [step.output, step.input] if isinstance(step, SetLayout) else [step.source, step.destination]
            for port in named:
                if port is not None and port not in ports:
                    return f"there is no port {port.device_id}/{port.port_id}"
            for cable in step.via if isinstance(step, ShowSource) else ():
                if cable not in cables:
                    return f"there is no cable {cable}"
    return None


# -------------------------------------------------------------- triggers


def parse_trigger(document: object, principal_id: str, saved_at: datetime) -> Trigger | None:
    """``{trigger_id, name, scene_id, enabled, when}``. None when it is switched off."""
    body = _object(document, "trigger", {"trigger_id", "name", "scene_id", "enabled", "when"})
    trigger_id = _id(body["trigger_id"], "trigger.trigger_id")
    _text(body["name"], "trigger.name")
    scene_id = _id(body["scene_id"], "trigger.scene_id")
    if type(body["enabled"]) is not bool:
        raise DocumentError("trigger.enabled", "is true or false")
    trigger = _valid(
        "trigger", lambda: Trigger(trigger_id, scene_id, principal_id, _when(body["when"], "trigger.when"), saved_at)
    )
    return trigger if body["enabled"] else None


def _when(document: object, path: str) -> Any:
    kind = document.get("kind") if isinstance(document, dict) else None
    if kind in ("button", "event"):
        _object(document, path, {"kind"})
        return kind
    if kind == "once":
        body = _object(document, path, {"kind", "date", "time"})
        try:
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", str(body["date"]), re.ASCII):
                raise ValueError
            day = date.fromisoformat(body["date"])
        except ValueError:
            raise DocumentError(f"{path}.date", "is a date such as 2026-12-24") from None
        return Once(day, _time(body["time"], f"{path}.time"))
    if kind == "weekly":
        body = _object(document, path, {"kind", "days", "time"})
        days = [item for item, _ in _items(body["days"], f"{path}.days")]
        if not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
            raise DocumentError(f"{path}.days", "names days from 0 (Monday) to 6 (Sunday)")
        return Weekly(frozenset(days), _time(body["time"], f"{path}.time"))
    raise DocumentError(f"{path}.kind", "is button, event, once or weekly")


def _time(value: object, path: str) -> time:
    if not isinstance(value, str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise DocumentError(path, "is a time such as 19:30")
    return time(int(value[:2]), int(value[3:]))


# --------------------------------------------------------------- helpers


def _object(value: object, path: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DocumentError(path, "is an object")
    if missing := sorted(keys - value.keys()):
        raise DocumentError(path, f"has no {missing[0]}")
    if value.keys() - keys:
        raise DocumentError(path, "has a field that is not known")
    return value


def _items(value: object, path: str, limit: int = MAX_ITEMS) -> list[tuple[Any, str]]:
    if not isinstance(value, list) or len(value) > limit:
        raise DocumentError(path, f"is a list of at most {limit}")
    return [(item, f"{path}[{index}]") for index, item in enumerate(value)]


def _id(value: object, path: str) -> str:
    if not isinstance(value, str) or not is_identifier(value):
        raise DocumentError(path, "is an ID: 1 to 64 lower-case letters, digits, - or _, beginning with one of the first two")
    return value


def _ids(value: object, path: str) -> frozenset[str]:
    items = [_id(item, where) for item, where in _items(value, path)]
    if len(set(items)) != len(items):
        raise DocumentError(path, "names one twice")
    return frozenset(items)


def _text(value: object, path: str, limit: int = MAX_NAME) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise DocumentError(path, f"is a text of 1 to {limit} characters")
    return value


def _port(value: object, path: str) -> PortRef:
    body = _object(value, path, {"device_id", "port_id"})
    return PortRef(_id(body["device_id"], f"{path}.device_id"), _id(body["port_id"], f"{path}.port_id"))


def _zone(value: object, path: str) -> ZoneInfo:
    try:
        return ZoneInfo(_text(value, path))
    except (OSError, ValueError, LookupError):  # ZoneInfoNotFoundError is a KeyError
        raise DocumentError(path, "is a time zone such as America/New_York") from None


def _valid(path: str, build: Callable[[], T]) -> T:
    """What ``build`` makes. The types of the engine check themselves and never repeat a value."""
    try:
        return build()
    except DocumentError:
        raise
    except (ValueError, TypeError) as error:
        raise DocumentError(path, str(error) if isinstance(error, ValueError) else "has a value of the wrong type") from None
