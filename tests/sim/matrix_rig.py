"""A fictional installation of connected HDMI devices, for multi-matrix tests (P1, 2C).

Two or more BK doubles from the 1A harness, a retro switch, a multiviewer with
two independent outputs, and the cables between them. It answers what picture
arrives at a given input. Everything is in memory; nothing listens on a port.

The command names and value orders of the retro switch and the multiviewer are
made up. They differ from the BK order on purpose, so that a caller which mixes
the two fails here, and they say nothing about real hardware.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .multi_matrix_harness import VIDEO_SWITCH, MultiMatrixHarness, Outcome, PortRef, RouteRequest

#: What arrives at an input: a source's device ID, the four tiles of a quad, or nothing.
Picture = str | list[Any] | None


def _numbered(prefix: str, count: int) -> dict[str, int]:
    return {f"{prefix}{number}": number for number in range(1, count + 1)}


#: The inputs and the outputs of each kind of device, by port name.
KINDS: dict[str, tuple[dict[str, int], dict[str, int]]] = {
    "bk": (_numbered("in", 8), _numbered("out", 8)),
    "retro": (_numbered("in", 8), _numbered("out", 8)),
    "multiview": (_numbered("in", 4), _numbered("out", 2)),
    "source": ({}, {"out": 1}),
    "sink": (_numbered("in", 8), {}),
}


@dataclass(frozen=True)
class LayoutRequest:
    """Show one input (``single``) or all four (``quad``) on one multiviewer output."""

    installation_id: str
    topology_revision: str
    device_id: str
    output: PortRef
    mode: str
    input: PortRef | None = None


@dataclass(frozen=True)
class RigAttempt:
    """One device call, with the values in the order that device expects."""

    device_id: str
    command: str
    values: tuple[int, ...]


@dataclass(frozen=True)
class Layout:
    """What one multiviewer output shows; ``input`` is a port name, or None for a quad."""

    mode: Literal["single", "quad"]
    input: str | None


class MatrixRig:
    """The devices and cables of one map, each device with its own start state."""

    def __init__(self, rig_map: Mapping[str, Any]) -> None:
        self.installation_id: str = rig_map["installation_id"]
        self.topology_revision: str = rig_map["topology_revision"]
        self._kinds: dict[str, str] = {}
        for device in rig_map["devices"]:
            if device["id"] in self._kinds:
                raise ValueError(f"duplicate device {device['id']!r}")
            if device["kind"] not in KINDS:
                raise ValueError(f"unknown kind {device['kind']!r}")
            self._kinds[device["id"]] = device["kind"]

        self._cable_into: dict[PortRef, PortRef] = {}
        for cable in rig_map["cables"]:
            start, end = PortRef(*cable["from"]), PortRef(*cable["to"])
            if self._number(start, "output") is None or self._number(end, "input") is None:
                raise ValueError(f"cable {start} to {end} does not join an output to an input")
            if end in self._cable_into or start in self._cable_into.values():
                raise ValueError(f"cable {start} to {end} uses a connected port")
            self._cable_into[end] = start

        self._bk = MultiMatrixHarness(self._bk_projection(), self.topology_revision)  # refuses an empty revision
        self._retro = {d: list(range(1, 9)) for d in self._of_kind("retro")}
        self._layouts = {
            d: {out: Layout("single", "in1") for out in KINDS["multiview"][1]} for d in self._of_kind("multiview")
        }
        self._attempts: list[RigAttempt] = []

    @property
    def attempts(self) -> tuple[RigAttempt, ...]:
        """Every device call so far, in order across all devices."""
        return tuple(self._attempts)

    def routes(self) -> dict[str, tuple[int, ...]]:
        """The input number on each output of every matrix, detached from the live states."""
        return {**self._bk.routes(), **{device_id: tuple(inputs) for device_id, inputs in self._retro.items()}}

    def layouts(self) -> dict[str, dict[str, Layout]]:
        """What each output of every multiviewer shows, detached from the live states."""
        return {device_id: dict(outputs) for device_id, outputs in self._layouts.items()}

    def route(self, request: RouteRequest) -> Outcome:
        """Switch one output of a BK or retro matrix."""
        if refused := self._refused(request.installation_id, request.topology_revision):
            return refused
        source = self._number(request.source, "input", request.device_id)
        output = self._number(request.destination, "output", request.device_id)
        kind = self._kinds.get(request.device_id)
        if source is None or output is None or kind not in ("bk", "retro"):
            return "policy_rejected"
        if kind == "bk":
            self._attempts.append(RigAttempt(request.device_id, VIDEO_SWITCH, (output, source)))
            return self._bk.route(request)
        self._attempts.append(RigAttempt(request.device_id, "retro route", (source, output)))
        self._retro[request.device_id][output - 1] = source
        return "applied"

    def set_layout(self, request: LayoutRequest) -> Outcome:
        """Change what one multiviewer output shows; the other output keeps its own layout."""
        if refused := self._refused(request.installation_id, request.topology_revision):
            return refused
        output = self._number(request.output, "output", request.device_id)
        if output is None or self._kinds.get(request.device_id) != "multiview":
            return "policy_rejected"
        values: tuple[int, ...]
        if request.mode == "quad" and request.input is None:
            values, layout = (output, 4), Layout("quad", None)
        elif request.mode == "single" and request.input is not None:
            shown = self._number(request.input, "input", request.device_id)
            if shown is None:
                return "policy_rejected"
            values, layout = (output, 1, shown), Layout("single", request.input.port_id)
        else:
            return "policy_rejected"
        self._attempts.append(RigAttempt(request.device_id, "layout", values))
        self._layouts[request.device_id][request.output.port_id] = layout
        return "applied"

    def picture(self, at: PortRef) -> Picture:
        """What arrives at an input of any device; raises ValueError if there is no such input."""
        if self._number(at, "input") is None:
            raise ValueError(f"{at} is not an input")
        return self._trace(at, frozenset())

    def _trace(self, at: PortRef, passed: frozenset[PortRef]) -> Picture:
        start = self._cable_into.get(at)
        if start is None or at in passed:  # no cable, or a loop
            return None
        passed |= {at}
        device_id, kind = start.device_id, self._kinds[start.device_id]
        if kind == "source":
            return device_id
        if kind == "multiview":
            layout = self._layouts[device_id][start.port_id]
            if layout.input is None:
                return [self._trace(PortRef(device_id, port), passed) for port in KINDS[kind][0]]
            return self._trace(PortRef(device_id, layout.input), passed)
        output = KINDS[kind][1][start.port_id]
        return self._trace(PortRef(device_id, f"in{self.routes()[device_id][output - 1]}"), passed)

    def _refused(self, installation_id: str, topology_revision: str) -> Outcome | None:
        if installation_id != self.installation_id:
            return "installation_mismatch"
        return None if topology_revision == self.topology_revision else "topology_conflict"

    def _number(self, ref: PortRef, direction: Literal["input", "output"], device_id: str | None = None) -> int | None:
        """The number of an existing port of this direction, on ``device_id`` if given, else None."""
        if ref.device_id not in self._kinds or device_id not in (None, ref.device_id):
            return None
        return KINDS[self._kinds[ref.device_id]][direction == "output"].get(ref.port_id)

    def _of_kind(self, kind: str) -> list[str]:
        return [device_id for device_id, its_kind in self._kinds.items() if its_kind == kind]

    def _bk_projection(self) -> dict[str, Any]:
        inputs, outputs = KINDS["bk"]
        ports = [
            {"port_id": port_id, "direction": direction, "number": number}
            for direction, names in (("input", inputs), ("output", outputs))
            for port_id, number in names.items()
        ]
        devices = [{"device_id": device_id, "ports": ports} for device_id in self._of_kind("bk")]
        return {"installation_id": self.installation_id, "devices": devices, "connections": []}
