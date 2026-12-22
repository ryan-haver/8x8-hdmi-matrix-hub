"""One independent connection per device, with its state and last observation.

A session connects, verifies which unit it reached, polls and reconnects by
itself, and never sends by itself. It does not decide whether a send is allowed;
the command gate does.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, TypeVar
from uuid import uuid4

from ..domain.scene_types import (
    Command,
    DeviceObservation,
    DeviceTransport,
    SendPermit,
    SendReport,
    SessionState,
    SessionStatus,
)

T = TypeVar("T")

#: Makes an unconnected transport for a device ID and its endpoint. Every connection gets a new one.
TransportFactory = Callable[[str, str], DeviceTransport]
#: Whether the unit behind this connected transport is the one bound to the device ID and endpoint.
BindingCheck = Callable[[str, str, DeviceTransport], Awaitable[bool]]


@dataclass(frozen=True)
class SessionTiming:
    """Seconds. Each limit is for one call, and the same call gets ``close`` to stop after it was cancelled."""

    connect: float = 10.0
    read: float = 5.0
    send: float = 5.0
    close: float = 2.0
    poll: float = 5.0
    first_delay: float = 1.0
    longest_delay: float = 60.0


class _Session:
    """One device at one endpoint. Another endpoint or a replacement is another object, so nothing old reaches it."""

    def __init__(
        self,
        device_id: str,
        endpoint: str,
        open_transport: TransportFactory,
        verify: BindingCheck,
        new_binding_id: Callable[[], str],
        timing: SessionTiming,
    ) -> None:
        self.device_id = device_id
        self._endpoint = endpoint
        self._open_transport = open_transport
        self._verify = verify
        self._new_binding_id = new_binding_id
        self._timing = timing
        self._state: SessionState = "connecting"
        self._binding_id: str | None = None
        self._observation: DeviceObservation | None = None
        self._last_error: str | None = None
        self._transport: DeviceTransport | None = None
        self._delay = timing.first_delay
        self._lost = asyncio.Event()
        #: Held for each read, send and close, so that they never overlap.
        self._busy = asyncio.Lock()

    def status(self) -> SessionStatus:
        return SessionStatus(self.device_id, self._state, self._binding_id, self._observation, self._last_error)

    async def refresh(self) -> SessionStatus:
        """Read the device now and return the new status. A failed read keeps the older observation."""
        async with self._busy:
            transport = self._ready_transport()
            if transport is not None:
                try:
                    observation = await self._use("read", self._read(transport), self._timing.read)
                except Exception:
                    return self.status()
                # Asked after the reading: what another unit shows must never count as this one's.
                if await self._is_bound_unit(transport) and self._ready_transport() is transport:
                    self._observation = observation
                    self._delay = self._timing.first_delay
            return self.status()

    async def send(self, command: Command, permit: SendPermit) -> SendReport:
        """Send once. After the transport was called, everything but its own report is "unknown"."""
        async with self._busy:  # waiting for it may have changed anything, so the permit is asked only now
            transport = self._ready_transport()
            if transport is None or command.device_id != self.device_id or not await self._is_bound_unit(transport):
                return "not_sent"
            binding_id = await permit()
            transport = self._ready_transport()
            if transport is None or binding_id is None or binding_id != self._binding_id:
                return "not_sent"
            try:
                return await self._use("send", _begin(transport.send(command)), self._timing.send)
            except Exception:
                return "unknown"

    async def _is_bound_unit(self, transport: DeviceTransport) -> bool:
        """Another unit can take over the address at any time: below a transport, each request may be a connection."""
        check = self._verify(self.device_id, self._endpoint, transport)
        try:
            bound = await self._use("verify", check, self._timing.read)
        except Exception:
            return False
        if not bound:
            self._forget_unit()
            self._lost.set()
        return bound

    def _forget_unit(self) -> None:
        """What the old binding showed does not count any more either."""
        if self._state != "retired":
            self._state, self._last_error = "offline", "binding not verified"
        self._binding_id = self._observation = None

    def retire(self) -> None:
        """Refuse every later send at once. The connection closes when a begun send has ended."""
        self._state = "retired"
        self._lost.set()

    async def run(self) -> None:
        """Connect, poll and reconnect until this task is cancelled."""
        while True:
            self._state = "connecting"
            await self._one_connection()
            await asyncio.sleep(self._delay)
            self._delay = min(self._delay * 2, self._timing.longest_delay)

    async def _one_connection(self) -> None:
        try:
            transport = self._open_transport(self.device_id, self._endpoint)
        except Exception as error:
            self._lose("connect", error)
            return
        try:
            await self._connect(transport)
            while self._ready_transport() is not None:
                await self.refresh()
                await self._sleep_or_lost()
        finally:
            await _to_the_end(self._close(transport))

    async def _sleep_or_lost(self) -> None:
        try:
            await asyncio.wait_for(self._lost.wait(), self._timing.poll)
        except TimeoutError:
            pass

    async def _connect(self, transport: DeviceTransport) -> None:
        """Become ``ready``, but only when the unit is proven to be the bound one."""
        try:
            await self._call(transport.connect(), self._timing.connect)
        except Exception as error:
            self._lose("connect", error)
            return
        try:
            verified = await self._call(self._verify(self.device_id, self._endpoint, transport), self._timing.connect)
        except Exception:
            verified = False
        if not verified:
            self._forget_unit()
            return
        self._binding_id = self._binding_id or self._new_binding_id()
        self._transport = transport
        self._lost.clear()
        self._state, self._last_error = "ready", None

    async def _close(self, transport: DeviceTransport) -> None:
        async with self._busy:
            try:
                await self._call(transport.close(), self._timing.close)
            except Exception:
                pass  # this connection is never used again, closed or not

    async def _read(self, transport: DeviceTransport) -> DeviceObservation:
        observation = await transport.read()
        if observation.device_id != self.device_id:
            raise ValueError("the observation is of another device")
        return observation

    def _ready_transport(self) -> DeviceTransport | None:
        return self._transport if self._state == "ready" else None

    def _lose(self, what: str, error: BaseException) -> None:
        """Only the kind of the error is kept: its text may hold an address or a login."""
        if self._state != "retired":
            self._state, self._last_error = "offline", f"{what} failed: {type(error).__name__}"
        self._lost.set()

    async def _use(self, what: str, call: Awaitable[T], seconds: float) -> T:
        """Give up the connection when a call on it breaks off: its late answer could pass for the next one."""
        try:
            return await self._call(call, seconds)
        except BaseException as error:
            self._lose(what, error)
            raise

    async def _call(self, call: Awaitable[T], seconds: float) -> T:
        """Await a call for a limited time, even when it ignores being cancelled."""
        task = asyncio.ensure_future(call)
        task.add_done_callback(_discard_error)
        try:
            await asyncio.wait({task}, timeout=seconds)
            if not task.done():
                raise TimeoutError
            if task.cancelled():  # by the transport itself; passed on, it would end the caller's task
                raise ConnectionError
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=self._timing.close)


def _begin(call: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """Start the call now. A normal task starts at the next turn, after whatever else is due, like a withdrawal."""
    return asyncio.Task(call, loop=asyncio.get_running_loop(), eager_start=True)


def _discard_error(task: asyncio.Future[Any]) -> None:
    """Otherwise asyncio logs the text of an error that comes too late, with any address in it."""
    if not task.cancelled():
        task.exception()


async def _to_the_end(work: Coroutine[Any, Any, None]) -> None:
    """Finish ``work`` although retiring cancels this task, so that no connection stays open."""
    task = asyncio.create_task(work)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():  # however often it is cancelled
            with suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        raise


@dataclass
class _Device:
    """What outlives a session of one device."""

    #: Held by the session that may use the device; its successor waits until the old connection is closed.
    turn: asyncio.Lock = field(default_factory=asyncio.Lock)
    session: _Session | None = None
    task: asyncio.Task[None] | None = None
    #: The running sessions, with those that are still closing.
    tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def retire(self) -> None:
        if self.session is not None and self.task is not None:
            self.session.retire()
            self.task.cancel()
        self.session = self.task = None


class DeviceSessions:
    """The ``SessionDirectory``. Each device runs in its own task, so none waits for another one."""

    def __init__(
        self,
        open_transport: TransportFactory,
        verify: BindingCheck,
        *,
        new_binding_id: Callable[[], str] = lambda: uuid4().hex,
        timing: SessionTiming = SessionTiming(),
    ) -> None:
        self._open_transport = open_transport
        self._verify = verify
        self._new_binding_id = new_binding_id
        self._timing = timing
        self._devices: dict[str, _Device] = {}
        self._closed = False

    def session(self, device_id: str) -> _Session | None:
        device = self._devices.get(device_id)
        return device.session if device else None

    def start(self, device_id: str, endpoint: str) -> _Session:
        """Begin a new session: for a new device, a changed endpoint or a replaced unit. An old one is retired."""
        if self._closed:
            raise RuntimeError("the device sessions are closed")
        device = self._devices.setdefault(device_id, _Device())
        device.retire()
        session = _Session(device_id, endpoint, self._open_transport, self._verify, self._new_binding_id, self._timing)
        task = asyncio.create_task(self._run(device, session))
        device.session, device.task = session, task
        device.tasks.add(task)
        task.add_done_callback(device.tasks.discard)
        return session

    async def retire(self, device_id: str) -> None:
        """End the session for good. Returns when its connection is closed or was given up."""
        device = self._devices.get(device_id)
        if device is not None:
            device.retire()
            await _ended(device.tasks)

    def retire_soon(self, device_id: str) -> None:
        """The same without waiting: nothing can be sent from now on, and the connection closes by itself."""
        device = self._devices.get(device_id)
        if device is not None:
            device.retire()

    async def close(self) -> None:
        """Retire every device at the same time. No session can be started afterwards."""
        self._closed = True
        for device in self._devices.values():
            device.retire()
        await _ended({task for device in self._devices.values() for task in device.tasks})

    @staticmethod
    async def _run(device: _Device, session: _Session) -> None:
        async with device.turn:
            await session.run()


async def _ended(tasks: set[asyncio.Task[None]]) -> None:
    if tasks:
        await asyncio.wait(set(tasks))
