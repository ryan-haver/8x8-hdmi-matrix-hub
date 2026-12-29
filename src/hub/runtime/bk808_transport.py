"""Connects a device session to a BK-808 through the existing driver.

It adds no protocol of its own. It only keeps the driver from repeating a send and from logging in again by
itself: after a lost login another unit may answer at the address, so only the session connects, and it verifies
the unit each time. The driver has to keep one network connection for all requests of a login, so that the unit
that was asked is the one that is read and gets the command. It says exactly as much about a send as the matrix answered. It takes ``result`` 1 to a switch
command as "carried out". The capture of firmware V1.10.01 in ``tests/fixtures/device`` fits that: 1 for the one
switch it holds, with the new route afterwards, and 0 for impossible ports. That the answer never comes before the
switch is still to be confirmed on a real matrix, before this is used with one. The rules are in
``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Protocol

from ..domain.scene_types import (
    Command,
    DeviceObservation,
    DeviceTransport,
    PortRef,
    Route,
    SendReport,
    TopologyDevice,
)

_SWITCH = "video switch"


class Bk808Driver(Protocol):
    """The part of ``OreiMatrix`` that is used here."""

    auto_reconnect: bool

    @property
    def connected(self) -> bool: ...

    async def connect(self) -> bool: ...

    async def disconnect(self) -> None: ...

    async def _send_command(
        self, command: dict[str, Any], retry_on_failure: bool = True
    ) -> tuple[bool, dict[str, Any] | None]: ...


class Bk808Transport:
    """A ``DeviceTransport`` for one matrix. ``driver`` must not be used by anything else."""

    def __init__(
        self,
        device: TopologyDevice,
        driver: Bk808Driver,
        clock: Callable[[], datetime],
        verdict: Callable[[object], bool | None],
        *,
        check_audio: Callable[[], bool] = lambda: False,
    ) -> None:
        """``verdict`` is the driver's own reading of an answer to a write: done, refused or neither."""
        self._device_id = device.device_id
        self._driver = driver
        self._clock = clock
        self._verdict = verdict
        self._check_audio = check_audio
        self._numbers = {PortRef(device.device_id, port.port_id): port.number for port in device.ports}
        self._inputs = {port.number: PortRef(device.device_id, port.port_id) for port in device.ports
                        if port.direction == "input"}
        self._outputs = {port.number: PortRef(device.device_id, port.port_id) for port in device.ports
                         if port.direction == "output"}
        driver.auto_reconnect = False  # the session decides when to connect again

    async def connect(self) -> None:
        if not await self._driver.connect():
            raise ConnectionError("the matrix did not accept the login")

    async def close(self) -> None:
        await self._driver.disconnect()

    async def unit(self) -> str:
        """The hardware address of the matrix that answers, in lower case without separators."""
        return _bare(str((await self._ask("get status")).get("macaddress", "")))

    async def read(self) -> DeviceObservation:
        video = await self._ask("get video status")
        sources = video.get("allsource")
        if not isinstance(sources, list) or len(sources) < max(self._outputs, default=0):
            raise ConnectionError("the matrix did not report its routes")
        isolated = False
        streaming: frozenset[PortRef] = frozenset()
        if self._check_audio():
            # Independent extraction can send audio to a receiver outside the HDMI graph.
            # Never silently disable a user's audio outputs or infer isolation from mode.
            audio = await self._ask("get ext-audio status")
            outputs = audio.get("allout")
            stream = await self._ask("get output status")
            flags = stream.get("allout")
            if isinstance(flags, list) and len(flags) in (8, 9):
                streaming = frozenset(ref for n, ref in self._outputs.items()
                                      if type(flags[n - 1]) is int and flags[n - 1] == 1)
            isolated = (all(type(r.get("power")) is int and r["power"] == 1 for r in (video, audio, stream))
                        and isinstance(outputs, list) and len(outputs) == 8
                        and all(type(v) is int and v == 0 for v in outputs))
        # The request began after everything that was sent before it, so the time of the answer is safe to use.
        return DeviceObservation(self._device_id, self._clock(), {
            # An input without a port in the topology is left out, so that output is unknown.
            output: self._inputs[sources[number - 1]]
            for number, output in self._outputs.items()
            if type(sources[number - 1]) is int and sources[number - 1] in self._inputs
        }, audio_isolated=isolated, streaming=streaming)

    async def _ask(self, what: str) -> dict[str, Any]:
        """One read on this connection. A lost login ends it instead of starting another one."""
        if self._driver.connected:
            _, answer = await self._driver._send_command({"comhead": what, "language": 0}, retry_on_failure=False)
            if isinstance(answer, dict) and answer.get("comhead") == what:
                return answer
        raise ConnectionError("the matrix did not answer")

    async def send(self, command: Command) -> SendReport:
        """One request and no repeat. Only an answer that names the command counts as one."""
        if not isinstance(command, Route) or not self._driver.connected:
            return "not_sent"
        output, shown = self._numbers.get(command.destination), self._numbers.get(command.source)
        if self._outputs.get(output or 0) != command.destination or self._inputs.get(shown or 0) != command.source:
            return "not_sent"  # number 0 would mean every output
        request = {"comhead": _SWITCH, "language": 0, "source": [output, shown]}
        _, answer = await self._driver._send_command(request, retry_on_failure=False)
        if not isinstance(answer, dict) or answer.get("comhead") != _SWITCH or "result" not in answer:
            return "unknown"
        done = self._verdict(answer)
        return "unknown" if done is None else "acknowledged" if done else "refused"


def bound_to(units: Mapping[str, str]) -> Callable[[str, str, DeviceTransport], Any]:
    """The ``BindingCheck`` for matrices whose hardware address was saved when they were set up."""

    async def verify(device_id: str, endpoint: str, transport: DeviceTransport) -> bool:
        expected = _bare(units.get(device_id, ""))
        return bool(expected) and isinstance(transport, Bk808Transport) and await transport.unit() == expected

    return verify


def _bare(address: str) -> str:
    return address.replace(":", "").replace("-", "").strip().lower()
