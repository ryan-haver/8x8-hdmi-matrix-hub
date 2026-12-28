"""Transport-independent asynchronous hub contract and event projection.

All I/O methods are async; subscribe is synchronous and returns an idempotent
unsubscribe function. Subscribers receive an initial snapshot projection, then
changes. Snapshot dictionaries use one-based integer port numbers. Unknown
signals/cables/displays are absent, rather than reported as false.
"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

_LOG = logging.getLogger(__name__)


@dataclass
class HubSnapshot:
    connected: bool = False
    power: bool = False
    routing: dict[int, int] = field(default_factory=dict)
    input_names: dict[int, str] = field(default_factory=dict)
    output_names: dict[int, str] = field(default_factory=dict)
    preset_names: dict[int, str] = field(default_factory=dict)
    input_signals: dict[int, bool] = field(default_factory=dict)
    input_cables: dict[int, bool] = field(default_factory=dict)
    output_displays: dict[int, bool] = field(default_factory=dict)
    favorite_presets: list[int] = field(default_factory=list)
    profiles: list[dict[str, Any]] = field(default_factory=list)
    scenes: list[dict[str, Any]] = field(default_factory=list)
    shortcuts: list[dict[str, Any]] = field(default_factory=list)
    macros: list[dict[str, Any]] = field(default_factory=list)
    output_cables: dict[int, bool] = field(default_factory=dict)


@dataclass
class HubEvent:
    kind: str
    data: dict[str, Any]


@runtime_checkable
class HubClient(Protocol):
    async def snapshot(self) -> HubSnapshot: ...
    async def switch(self, input_num: int, output_num: int | None = None) -> bool: ...
    async def cycle_input(self, direction: str, output_num: int = 1, *, cycle: bool = True) -> bool: ...
    async def recall_preset(self, preset: int) -> bool: ...
    async def save_preset(self, preset: int) -> bool: ...
    async def power(self, on: bool) -> bool: ...
    async def send_cec(self, target_kind: str, port: int, command: str) -> bool: ...
    async def run_action(self, kind: str, action_id: str, *, passcode: str | None = None) -> dict[str, Any]: ...
    def subscribe(self, callback: Callable[[HubEvent], Any]) -> Callable[[], None]: ...
    async def close(self) -> None: ...


def port_map(value: Any) -> dict[int, Any]:
    if isinstance(value, dict):
        return {int(key): item for key, item in value.items() if str(key).isdigit()}
    if isinstance(value, list):
        return dict(enumerate(value, 1))
    return {}


def apply_status(snapshot: HubSnapshot, data: dict[str, Any], *, legacy_routing: bool = False) -> None:
    """Accept REST status/full and both current and legacy WS snapshots."""
    if "connected" in data:
        snapshot.connected = data["connected"] is True
    if "power" in data:
        snapshot.power = data["power"] in (True, 1, "on")
    routing = data.get("routing", data.get("outputs"))
    if routing is None and legacy_routing:
        routing = data.get("allconnect")
    routes = port_map(routing)
    if routes and all(isinstance(value, int) and not isinstance(value, bool) for value in routes.values()):
        snapshot.routing = routes
    for name in ("input_names", "output_names", "preset_names"):
        if name in data:
            setattr(snapshot, name, port_map(data[name]))
    if "favorite_presets" in data:
        snapshot.favorite_presets = [int(value) for value in data["favorite_presets"]]
    for key, field_name in (("inputs_inactive", "input_signals"), ("outputs_connected", "output_displays")):
        if key in data:
            setattr(
                snapshot,
                field_name,
                {port: bool(value) for port, value in port_map(data[key]).items() if value is not None},
            )
    for row in data.get("inputs", []):
        if not isinstance(row, dict):
            continue
        port = int(row.get("number", row.get("port", row.get("input", 0))))
        if port < 1:
            continue
        if "name" in row:
            snapshot.input_names[port] = row["name"]
        signal = row.get("signalActive", row.get("has_signal"))
        if signal is not None:
            snapshot.input_signals[port] = bool(signal)
        cable = row.get("cableConnected", row.get("sourceDetected"))
        if cable is not None:
            snapshot.input_cables[port] = bool(cable)
    for row in data.get("outputs_detail", []):
        port = int(row["number"])
        if "name" in row:
            snapshot.output_names[port] = row["name"]
        if row.get("connected") is not None:
            snapshot.output_displays[port] = bool(row["connected"])
        if row.get("cableConnected") is not None:
            snapshot.output_cables[port] = bool(row["cableConnected"])


def project(snapshot: HubSnapshot) -> list[HubEvent]:
    """Stable event payloads, shared by both transports."""
    return [
        HubEvent("hub_connection", {"connected": snapshot.connected}),
        HubEvent("power", {"on": snapshot.power}),
        HubEvent("routing", {"routing": snapshot.routing}),
        HubEvent("signal", {"input_signals": snapshot.input_signals}),
        HubEvent("cable", {"input_cables": snapshot.input_cables, "output_cables": snapshot.output_cables}),
        HubEvent("display", {"output_displays": snapshot.output_displays}),
        HubEvent("names", {"input_names": snapshot.input_names, "output_names": snapshot.output_names}),
        HubEvent("presets", {"preset_names": snapshot.preset_names, "favorite_presets": snapshot.favorite_presets}),
    ]


class EventPublisher:
    """Isolate subscriber errors and own every asynchronous callback task."""

    def __init__(self) -> None:
        self._snapshot = HubSnapshot()
        self._callbacks: dict[object, Callable[[HubEvent], Any]] = {}
        self._pending_initial: dict[object, Callable[[HubSnapshot], Awaitable[None]]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def _schedule(self, awaitable: Any) -> None:
        task = asyncio.create_task(awaitable)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _emit(self, event: HubEvent) -> None:
        for callback in list(self._callbacks.values()):
            await self._deliver(callback, event)

    async def _deliver(self, callback: Callable[[HubEvent], Any], event: HubEvent) -> None:
        try:
            result = callback(deepcopy(event))
            if inspect.isawaitable(result):
                await result
        except Exception:
            _LOG.exception("Hub subscriber failed")

    async def _publish_snapshot(self, snapshot: HubSnapshot) -> None:
        before = project(self._snapshot)
        after = project(snapshot)
        self._snapshot = deepcopy(snapshot)
        for old, new in zip(before, after, strict=True):
            if old != new:
                await self._emit(new)

    async def _start_events(self) -> None:
        """Start a transport's event source after the initial projection."""

    async def _recover_subscribers(self) -> None:
        """Give subscribers whose first read failed the full state, including defaults."""
        for token in list(self._pending_initial):
            deliver = self._pending_initial.pop(token, None)
            if deliver is not None:
                await deliver(deepcopy(self._snapshot))

    def subscribe(self, callback: Callable[[HubEvent], Any]) -> Callable[[], None]:
        if self._closed:
            raise RuntimeError("Hub client is closed")
        token = object()
        pending: list[HubEvent] = []
        initializing = True

        async def ordered(event: HubEvent) -> None:
            if initializing:
                if token not in self._pending_initial:
                    pending.append(event)
            else:
                await self._deliver(callback, event)

        self._callbacks[token] = ordered

        async def deliver(snapshot: HubSnapshot) -> None:
            nonlocal initializing
            for event in project(snapshot):
                if token not in self._callbacks:
                    return
                await self._deliver(callback, event)
            while pending and token in self._callbacks:
                await self._deliver(callback, pending.pop(0))
            initializing = False

        async def initial() -> None:
            try:
                snapshot = await self.snapshot()  # type: ignore[attr-defined]
            except Exception:
                _LOG.exception("Initial hub snapshot failed")
                if token in self._callbacks:
                    pending.clear()
                    self._pending_initial[token] = deliver
            else:
                await deliver(snapshot)
            # The reconnect supervisor performs its own full resync. A transient
            # first read must not prevent it from ever starting.
            if token in self._callbacks:
                try:
                    await self._start_events()
                except Exception:
                    _LOG.exception("Starting hub events failed")

        self._schedule(initial())

        def unsubscribe() -> None:
            self._callbacks.pop(token, None)
            self._pending_initial.pop(token, None)

        return unsubscribe

    async def _close_events(self) -> None:
        self._closed = True
        self._callbacks.clear()
        self._pending_initial.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


# ---------------------------------------------------------------- shared scenes
#
# Scenes that span several matrices (docs/api/MULTI_MATRIX_API_V1.md). They are kept apart
# from the profiles, presets and scenes above, whose IDs may be the same.

#: How often one start is sent, always with the same key, before the client gives up.
START_ATTEMPTS = 3


@dataclass(frozen=True)
class SharedScenes:
    """The shared scenes and the matrices they run on, as last read."""

    #: ``{"id", "name"}``
    scenes: list[dict[str, str]]
    #: ``{"id", "name", "state", "problem"}``; ``state`` is that of the API, or ``unknown``.
    matrices: list[dict[str, str | None]]

    @classmethod
    def read(cls, scenes: list[Any], devices: list[Any], setup: dict[str, Any]) -> "SharedScenes":
        """From the data of ``GET /scenes``, ``/devices`` and ``/setup``."""
        names = {device["device_id"]: device["name"] for device in setup["setup"]["devices"]}
        return cls(
            [{"id": item["scene"]["scene_id"], "name": item["scene"]["name"]} for item in scenes],
            [{"id": item["device_id"], "name": names.get(item["device_id"], item["device_id"]),
              "state": item["state"], "problem": item["problem"]} for item in devices],
        )


@dataclass(frozen=True)
class SharedSceneResult:
    """How a press ended. Only ``confirmed`` is done."""

    #: ``refused``: nothing was sent. ``failed``: some steps were not done. ``unknown``: nobody can tell.
    result: Literal["confirmed", "refused", "failed", "unknown"]
    #: What happened and what to do next, for the user.
    message: str
    #: Why the hub refused it: the ``code`` of the API, or ``unauthorized``.
    code: str | None = None
    run_id: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)


class SharedSceneRefusedError(Exception):
    """The hub answered that it did not start the scene."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SharedSceneAnswerLostError(Exception):
    """No usable answer came. The hub may have done what was asked."""


async def follow_shared_run(
    start: Callable[[], Awaitable[dict[str, Any]]],
    look: Callable[[str], Awaitable[dict[str, Any]]],
    *,
    limit: float,
    interval: float,
    attempts: int = START_ATTEMPTS,
) -> SharedSceneResult:
    """Start a run and wait at most ``limit`` seconds for its end.

    ``start`` sends the same key every time, so it may be repeated after a lost answer.
    ``attempts`` is how often. Each has the same part of the time.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + limit
    run: dict[str, Any] | None = None
    lost = 0
    while True:
        try:
            async with asyncio.timeout_at(min(end, loop.time() + limit / attempts)):
                run = await (start() if run is None else look(run["run_id"]))
        except SharedSceneRefusedError as refusal:
            if run is None and not lost:
                return _refused(refusal)
            if run is None:  # the lost start may have worked, whatever the hub says to this one
                return _unknown(f"The hub's first answer was lost, and then it said: {refusal}.")
        except (TimeoutError, SharedSceneAnswerLostError):
            lost += run is None
        if run is not None and run["finished"]:
            return _ended(run)
        if run is None and (lost >= attempts or loop.time() + interval >= end):
            return _unknown("The hub did not answer, so the scene may or may not have started.")
        if run is not None and loop.time() + interval >= end:
            return _unknown(f"The scene was not over after {limit:g} seconds and may still be running.", run)
        await asyncio.sleep(interval)


def _refused(refusal: SharedSceneRefusedError) -> SharedSceneResult:
    advice = {
        "not_found": "It was deleted; load the list of scenes again.",
        "unauthorized": "Give this client an API key of the hub.",
        "not_available": "Turn on multi-matrix control on the hub, or look into the hub's log.",
        "storage": "Look into the hub's log.",
    }.get(refusal.code, "Look at the scene on the hub's page for all matrices.")
    return SharedSceneResult("refused", f"The hub did not start the scene: {refusal}. {advice}", refusal.code)


def _unknown(what: str, run: dict[str, Any] | None = None) -> SharedSceneResult:
    return SharedSceneResult(
        "unknown", f"{what} Look at the hub's page for all matrices before you start it again.",
        run_id=run["run_id"] if run else None, steps=run["steps"] if run else [],
    )


def _ended(run: dict[str, Any]) -> SharedSceneResult:
    open_steps = [step for step in run["steps"] if step["state"] != "confirmed"]
    if not open_steps:
        return SharedSceneResult("confirmed", "Every step is confirmed.", run_id=run["run_id"], steps=run["steps"])
    named = [
        f"{step['step_id']} {step['state']}" + (f" ({why})" if (why := step["detail"] or step["outcome"]) else "")
        for step in open_steps
    ]
    more = f" and {len(named) - 5} more" if len(named) > 5 else ""
    text = f"{len(open_steps)} of {len(run['steps'])} steps are not confirmed: {', '.join(named[:5])}{more}."
    if any(step["state"] not in ("failed", "skipped", "cancelled") for step in open_steps):
        return _unknown(text, run)
    return SharedSceneResult(
        "failed", f"{text} What was done before stays. Correct the cause, then start the scene again.",
        run_id=run["run_id"], steps=run["steps"],
    )
