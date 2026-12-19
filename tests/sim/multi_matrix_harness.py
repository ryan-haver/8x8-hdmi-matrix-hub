"""Two or more simulated matrices behind one synthetic installation (P1.1).

A test double for multi-matrix work. It routes one input to one output on one
named device, and refuses everything else before a device is called. Each device
has its own in-memory simulator state; nothing listens on a port.

The topology comes from a published contract vector, with the revision the
contract gives for it. The simulator's BK-808 state stands in for the synthetic
devices and says nothing about their model or real ports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from tools.simulator.http_commands import dispatch
from tools.simulator.protocol import RESULT_OK
from tools.simulator.state import DeviceState

Outcome = Literal["applied", "installation_mismatch", "topology_conflict", "policy_rejected", "device_rejected"]

VIDEO_SWITCH = "video switch"


@dataclass(frozen=True)
class PortRef:
    """A port named by its device and stable ID. A port number alone never identifies one."""

    device_id: str
    port_id: str


@dataclass(frozen=True)
class RouteRequest:
    """Route ``source`` to ``destination`` on ``device_id``, as previewed at ``topology_revision``."""

    installation_id: str
    topology_revision: str
    device_id: str
    source: PortRef
    destination: PortRef


@dataclass(frozen=True)
class Attempt:
    """One call to a device, recorded before the call so that a failed one counts too."""

    installation_id: str
    device_id: str
    command: str
    output_number: int
    input_number: int


class MultiMatrixHarness:
    """Simulated devices of one installation, each with a fresh default state."""

    def __init__(self, projection: Mapping[str, Any], topology_revision: str) -> None:
        if not topology_revision:
            raise ValueError("a topology without a revision is not valid")
        self.installation_id: str = projection["installation_id"]
        self.topology_revision = topology_revision
        self._ports: dict[PortRef, tuple[str, int]] = {}
        self._states: dict[str, DeviceState] = {}
        for device in projection["devices"]:
            device_id = device["device_id"]
            if device_id in self._states:
                raise ValueError(f"duplicate device {device_id!r}")
            self._states[device_id] = DeviceState.default()
            for port in device["ports"]:
                ref = PortRef(device_id, port["port_id"])
                if ref in self._ports:
                    raise ValueError(f"duplicate port {ref}")
                if type(port["number"]) is not int:  # True is an int to Python, and would mean port 1
                    raise ValueError(f"port {ref} has no number")
                self._ports[ref] = (port["direction"], port["number"])
        for connection in projection["connections"]:
            for end, direction in (("from", "output"), ("to", "input")):
                ref = PortRef(connection[end]["device_id"], connection[end]["port_id"])
                if self._ports.get(ref, (None, 0))[0] != direction:
                    raise ValueError(f"connection {connection['connection_id']!r} has no {direction} {ref}")
        self._attempts: list[Attempt] = []

    @property
    def attempts(self) -> tuple[Attempt, ...]:
        """Every device call so far, in order."""
        return tuple(self._attempts)

    def routes(self) -> dict[str, tuple[int, ...]]:
        """The input number on each output of each device, detached from the live states."""
        return {device_id: tuple(o.source for o in state.outputs) for device_id, state in self._states.items()}

    def route(self, request: RouteRequest) -> Outcome:
        """Check the installation, then the revision, then the ports; only then call the device."""
        if request.installation_id != self.installation_id:
            return "installation_mismatch"
        if request.topology_revision != self.topology_revision:
            return "topology_conflict"
        input_number = self._port_number(request.device_id, request.source, "input")
        output_number = self._port_number(request.device_id, request.destination, "output")
        if input_number is None or output_number is None:
            return "policy_rejected"

        self._attempts.append(
            Attempt(self.installation_id, request.device_id, VIDEO_SWITCH, output_number, input_number)
        )
        state = self._states[request.device_id]
        result = dispatch(state, {"comhead": VIDEO_SWITCH, "source": [output_number, input_number]})
        applied = result.response.get("result") == RESULT_OK and state.outputs[output_number - 1].source == input_number
        return "applied" if applied else "device_rejected"

    def _port_number(self, device_id: str, ref: PortRef, direction: str) -> int | None:
        """The number of a declared port of this device and direction, else None.

        Number 0 is refused as well: the device takes it to mean every output.
        """
        if ref.device_id != device_id:
            return None
        declared, number = self._ports.get(ref, (None, 0))
        return number if declared == direction and number >= 1 else None
