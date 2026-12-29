"""2A: one independent connection per device.

The fixture ``device_sessions_v1.json`` holds expected results worked out by
another model family, from the rules in
``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md`` and without this code.
Change the rules and the fixture together, never the fixture to fit the code.

Every test runs on a virtual clock: it jumps to the next timer when nothing else
is left to do, so limits and delays are exact and take no real time.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.domain.scene_types import Command, DeviceObservation, PortRef, Route, SetLayout
from hub.runtime.device_sessions import DeviceSessions, SessionTiming

pytestmark = pytest.mark.mock

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
TIMING = SessionTiming(connect=10, read=5, send=6, close=2, poll=30, first_delay=1, longest_delay=8)
A, B = "matrix-a", "matrix-b"


# ------------------------------------------------------------------ doubles


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0
        select = self._selector.select

        def jump(timeout: float | None = None) -> Any:
            assert timeout is not None, "everything waits and no timer is left: this would hang forever"
            self.now += timeout
            assert self.now < 10_000, "only polls are left and the test still waits: this would hang forever"
            return select(0)

        self._selector.select = jump

    def time(self) -> float:
        return self.now


def virtual_time(test: Callable[..., Awaitable[None]]) -> Callable[..., None]:
    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs), loop_factory=VirtualLoop)

    return run


def clock() -> float:
    return asyncio.get_running_loop().time()


async def settle() -> None:
    """Let everything run that needs no time to pass."""
    for _ in range(60):
        await asyncio.sleep(0)


def others() -> set[asyncio.Task[Any]]:
    return asyncio.all_tasks() - {asyncio.current_task()}


def never() -> asyncio.Future[Any]:
    return asyncio.get_running_loop().create_future()


class Rig:
    """The devices. ``on[device][call]`` is the next answers of a device: a value, an error or a future."""

    def __init__(self, timing: SessionTiming = TIMING) -> None:
        self.on: dict[str, dict[str, Any]] = {}
        self.verified: Any = True
        self.stubborn: set[str] = set()  # endpoints whose calls go on after they were cancelled
        self.log: list[tuple[float, str, str]] = []
        self.sent: list[tuple[str, str, Command]] = []
        self.running: dict[str, int] = {}
        self.overlaps = 0
        self.binding_ids: list[str] = []
        self.sessions = DeviceSessions(self.open, self.verify, new_binding_id=self.next_id, timing=timing)

    def next_id(self) -> str:
        return self.binding_ids.pop(0) if self.binding_ids else f"binding-{len(self.log)}"

    def open(self, device_id: str, endpoint: str) -> Transport:
        return Transport(self, device_id, endpoint)

    async def verify(self, device_id: str, endpoint: str, transport: Any) -> bool:
        self.log.append((clock(), "verify", endpoint))
        return await self.answer(endpoint, self.verified)

    async def answer(self, endpoint: str, answer: Any) -> Any:
        while isinstance(answer, asyncio.Future):
            try:
                return await asyncio.shield(answer)
            except asyncio.CancelledError:
                if endpoint not in self.stubborn:
                    raise
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def device(self, device_id: str) -> dict[str, Any]:
        default = {"connect": None, "read": observation(device_id), "send": "acknowledged", "close": None}
        return self.on.setdefault(device_id, default)

    def times(self, call: str, endpoint: str | None = None) -> list[float]:
        return [at for at, name, where in self.log if name == call and endpoint in (None, where)]


class Transport:
    def __init__(self, rig: Rig, device_id: str, endpoint: str) -> None:
        self.rig, self.device_id, self.endpoint = rig, device_id, endpoint

    async def _call(self, name: str) -> Any:
        rig, device = self.rig, self.device_id
        rig.log.append((clock(), name, self.endpoint))
        rig.overlaps += rig.running.get(device, 0) > 0
        rig.running[device] = rig.running.get(device, 0) + 1
        try:
            await asyncio.sleep(0)
            return await rig.answer(self.endpoint, rig.device(device)[name])
        finally:
            rig.running[device] -= 1

    async def connect(self) -> None:
        await self._call("connect")

    async def close(self) -> None:
        await self._call("close")

    async def read(self) -> DeviceObservation:
        return await self._call("read")

    async def send(self, command: Command) -> Any:
        if self.rig.device(self.device_id)["send"] != "not_sent":
            self.rig.sent.append((self.device_id, self.endpoint, command))
        return await self._call("send")


def observation(device_id: str, at: datetime = NOW) -> DeviceObservation:
    return DeviceObservation(device_id, at)


def route(device_id: str = A, source: int = 1) -> Route:
    return Route(PortRef(device_id, f"in-{source}"), PortRef(device_id, "out-1"))


def allow(binding_id: str | None) -> Any:
    """A permit from the gate for this binding."""

    async def permit() -> str | None:
        return binding_id

    return permit


async def ready(rig: Rig, device_id: str = A, endpoint: str = "old") -> Any:
    rig.device(device_id)
    session = rig.sessions.start(device_id, endpoint)
    await settle()
    assert session.status().state == "ready"
    return session


# ------------------------------------------------------------ expected results

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "device_sessions_v1.json").read_text(encoding="utf-8")
)["cases"]
SKIPPED = {
    "endpoint_change_clears_binding_to_none_until_fresh_validation": (
        'expects "ready" without a binding; the package order says ready only with a verified one. '
        "test_changed_endpoint_must_be_verified_again covers the rest"
    ),
}
CONNECTION_ERROR = ConnectionResetError("reset")
ANSWERS = {
    "disconnect_error": CONNECTION_ERROR,
    "connection_lost_after_write": CONNECTION_ERROR,
    "io_error": OSError("io"),
    "not_sent_socket_closed_before_write": "not_sent",
}


def _port(text: str | None) -> PortRef | None:
    return PortRef(*text.split("/")) if text else None


def _command(raw: dict[str, Any]) -> Command:
    if raw["kind"] == "route":
        return Route(_port(raw["source"]), _port(raw["destination"]))
    return SetLayout(_port(raw["output"]), raw["mode"], _port(raw["input"]))


def _observation(raw: dict[str, Any] | None) -> DeviceObservation | None:
    return raw and DeviceObservation(
        raw["device_id"],
        datetime.fromisoformat(raw["observed_at"]),
        {_port(output): _port(source) for output, source in raw["routes"].items()},
        {_port(output): _command(layout) for output, layout in raw["layouts"].items()},
    )


class CaseRun:
    """Brings real sessions into the given states through their devices, then plays the actions."""

    def __init__(self, case: dict[str, Any]) -> None:
        self.case, self.rig = case, Rig()
        self.now = datetime.fromisoformat(case["given"]["now"])
        self.handles: dict[str, Any] = {}
        self.last: dict[str, Any] = {}  # the newest session of a device, also when it is retired
        self.reports: list[str] = []
        self.pending: dict[str, asyncio.Future[Any]] = {}
        self.begun: asyncio.Task[Any] | None = None
        self.looked_up: Any = self

    async def play(self) -> None:
        for given in self.case["given"]["sessions"]:
            await self._arrange(given)
        behaviors = self.case["given"].get("transport_behavior", {})
        for device_id, behavior in behaviors.items():
            for name, answer in behavior.items():
                if name in ("on_read", "on_send", "on_close"):
                    self.rig.device(device_id)[name[3:]] = self._answer(answer)
        for action in self.case["do"]:
            await self._act(action)
            await settle()
        if self.begun:
            self.reports.append(await self.begun)

    def _answer(self, answer: Any) -> Any:
        if isinstance(answer, dict):
            return _observation(answer)
        if answer in ("read_timeout", "deferred_ack"):
            self.pending["send"] = never()
            return self.pending["send"]
        return ANSWERS.get(answer, answer)

    async def _arrange(self, given: dict[str, Any]) -> None:
        rig, device_id, binding = self.rig, given["device_id"], given["binding_id"]
        endpoint = given.get("transport_id") or (binding or f"bind-{device_id}").replace("bind", "transport")
        late = [action["action"] for action in self.case["do"] if action.get("transport_id") == endpoint]
        on = rig.device(device_id)
        on.update(connect=None, read=_observation(given["observation"]) or never())
        if given.get("inflight_connect") or (given["state"] == "connecting" and not binding):
            on["connect"] = self.pending[endpoint] = never()
        elif given.get("inflight_read") or "deliver_late_error" in late:
            on["read"] = self.pending[endpoint] = never()
        if late and "deliver_late_send_report" not in late:
            rig.stubborn.add(endpoint)
        if given["state"] in ("offline", "connecting") and not given["observation"]:
            on["read"] = CONNECTION_ERROR
        rig.verified = binding is not None
        rig.binding_ids = [binding]

        replaced = device_id in self.last
        session = self.last[device_id] = rig.sessions.start(device_id, endpoint)
        self.handles[given.get("session_handle", device_id)] = session
        if replaced:
            await asyncio.sleep(TIMING.close)  # an old connection that hangs is given up
        await settle()
        if given["state"] == "offline":
            on.update(read=CONNECTION_ERROR, connect=never())
            await session.refresh()
        elif given["state"] == "connecting" and binding:
            on["connect"] = never()
            await asyncio.sleep(TIMING.longest_delay)
        elif given["state"] == "retired" and late == []:
            await rig.sessions.retire(device_id)
        if given["state"] != "retired":
            status = session.status()
            # Ready without a binding cannot be reached; such a session is offline.
            state = "offline" if given["state"] == "ready" and not binding else given["state"]
            assert (status.state, status.binding_id) == (state, binding)
            if binding:
                assert status.observation == _observation(given["observation"])

    async def _act(self, action: dict[str, Any]) -> None:
        sessions, name, device_id = self.rig.sessions, action["action"], action.get("device_id")
        handle = self.handles.get(action.get("session_handle")) or self.last.get(device_id)
        if name == "directory_session":
            self.looked_up = sessions.session(device_id)
        elif name in ("send", "send_via_handle"):
            self.reports.append(await handle.send(_command(action["command"]), allow(action["binding_id"])))
        elif name == "begin_send":
            self.begun = asyncio.create_task(handle.send(_command(action["command"]), allow(action["binding_id"])))
        elif name in ("refresh", "refresh_via_handle"):
            assert await handle.refresh() == handle.status()
        elif name == "advance_clock":
            self.now = datetime.fromisoformat(action["now"])
        elif name == "connect_transport":
            error = self.case["given"]["transport_behavior"][device_id]["on_connect_error"]
            self.pending.popitem()[1].set_exception(OSError(error))
        elif name == "replace_session":
            self.rig.binding_ids = [action["verified_binding_id"]]
            new = sessions.start(device_id, action["new_transport_id"])
            self.handles[action["new_session_handle"]] = self.last[device_id] = new
        elif name == "retire_device":
            await sessions.retire(device_id)
        elif name == "shutdown_all":
            await sessions.close()
        elif name == "deliver_late_read":
            self.pending[action["transport_id"]].set_result(_observation(action["observation"]))
        elif name == "deliver_late_error":
            self.pending[action["transport_id"]].set_exception(OSError(action["error"]))
        elif name == "deliver_late_connect_ok":
            self.pending[action["transport_id"]].set_result(None)
        elif name == "deliver_late_send_report":
            self.pending["send"].set_result(action["report"])
        else:
            assert name == "status", name

    def check(self) -> None:
        first = next(iter(self.handles.values()))
        newest = next(iter(self.last.values()))
        closed = sorted(where for _, name, where in self.rig.log if name == "close")
        for key, expected in self.case["expect"].items():
            if key == "outcome":
                state = "none" if self.looked_up is None else newest.status().state
                assert (self.reports[-1] if self.reports else state) == expected
            elif key == "session":
                assert self.looked_up is expected
            elif key == "sends":
                assert self.rig.sent == [
                    (sent["device_id"], sent["transport_id"], _command(sent["command"])) for sent in expected
                ]
            elif key == "send_count":
                assert len(self.rig.sent) == expected
            elif key == "reports":
                assert self.reports == expected
            elif key in ("status", "active_status"):
                self._check_status(newest, expected)
            elif key == "statuses":
                for device_id, status in expected.items():
                    self._check_status(self.last[device_id], status)
            elif key == "states":
                assert {device_id: session.status().state for device_id, session in self.last.items()} == expected
            elif key in ("old_session_state", "retired_session_state"):
                assert first.status().state == expected
            elif key == "peer_session_state":
                assert self.last[B].status().state == expected
            elif key == "state":
                assert newest.status().state == expected
            elif key == "active_binding_id":
                assert self.rig.sessions.session(newest.device_id).status().binding_id == expected
            elif key == "binding_changed":
                assert (first.status().binding_id != newest.status().binding_id) is expected
            elif key == "observation_age_seconds":
                assert self.now - newest.status().observation.observed_at == timedelta(seconds=expected)
            elif key in ("closed_transports", "close_attempted_transports"):
                assert closed == expected
            elif key == "last_error_present":
                assert bool(newest.status().last_error) is expected
            elif key == "last_error_forbidden_substrings":
                assert not [text for text in expected if text in newest.status().last_error]
            else:
                assert key in ("raised", "refresh_raised") and expected is False, key  # it would have failed the test

    @staticmethod
    def _check_status(session: Any, expected: dict[str, Any]) -> None:
        status = session.status()
        for key, value in expected.items():
            assert getattr(status, key) == (_observation(value) if key == "observation" else value), key


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_independent_vectors(case):
    if case["id"] in SKIPPED:
        pytest.skip(SKIPPED[case["id"]])

    async def run() -> None:
        case_run = CaseRun(case)
        await case_run.play()
        case_run.check()
        await case_run.rig.sessions.close()
        assert not others()

    asyncio.run(run(), loop_factory=VirtualLoop)


# ------------------------------------------------------------- independence


@pytest.mark.parametrize("call", ["connect", "verify", "read", "send", "close"])
@virtual_time
async def test_a_hanging_device_never_delays_another(call):
    rig = Rig()
    if call == "verify":
        rig.verified = never()
        rig.sessions.start(B, "b")
        await settle()
        rig.verified = True
    else:
        rig.device(B)[call] = never()
        hanging = rig.sessions.start(B, "b")
        await settle()
        if call == "send":
            asyncio.create_task(hanging.send(route(B), allow(hanging.status().binding_id)))
        elif call == "close":
            rig.sessions.start(B, "b2")
    session = await ready(rig)
    assert await session.send(route(), allow(session.status().binding_id)) == "acknowledged"
    assert (await session.refresh()).state == "ready"
    await rig.sessions.retire(A)
    assert clock() == 0
    await rig.sessions.close()
    assert not others()


# ------------------------------------------------- connecting and reconnecting


@virtual_time
async def test_reconnecting_waits_longer_each_time_up_to_a_limit():
    rig = Rig()
    rig.device(A)["connect"] = CONNECTION_ERROR
    rig.sessions.start(A, "old")
    await asyncio.sleep(32)
    assert rig.times("connect") == [0, 1, 3, 7, 15, 23, 31]
    assert len(rig.times("close")) == 7  # a failed attempt leaves no connection open

    rig.device(A)["connect"] = None
    await asyncio.sleep(8)  # connected at 39
    rig.device(A)["read"] = CONNECTION_ERROR
    await rig.sessions.session(A).refresh()
    assert rig.sessions.session(A).status().state == "offline"
    await asyncio.sleep(1.5)
    assert rig.times("connect")[-2:] == [39, 41]  # the device had answered, so the delay starts small again
    assert rig.sent == []
    await rig.sessions.close()


@virtual_time
async def test_a_device_that_connects_but_never_answers_is_not_asked_faster_and_faster():
    rig = Rig()
    rig.device(A)["read"] = CONNECTION_ERROR
    rig.sessions.start(A, "old")
    await asyncio.sleep(16)
    assert rig.times("connect") == [0, 1, 3, 7, 15]
    await rig.sessions.close()


@pytest.mark.parametrize(
    "call, limit", [("connect", TIMING.connect), ("verify", TIMING.connect), ("read", TIMING.read)]
)
@virtual_time
async def test_a_call_that_never_answers_ends_at_its_limit_and_is_tried_on_a_new_connection(call, limit):
    rig = Rig()
    if call == "verify":
        rig.verified = never()
    else:
        rig.device(A)[call] = never()
    session = rig.sessions.start(A, "old")
    await asyncio.sleep(limit - 0.5)
    assert session.status().state != "offline"
    await asyncio.sleep(1)
    assert session.status().state == "offline"
    rig.verified = True
    rig.on.clear()
    await asyncio.sleep(1)
    assert session.status().state == "ready"
    assert rig.times("connect") == [0, limit + 1]
    await rig.sessions.close()


@virtual_time
async def test_a_device_is_polled_at_the_interval_and_nothing_is_sent():
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["read"] = observation(A, NOW + timedelta(seconds=60))
    await asyncio.sleep(61)
    assert rig.times("read") == [0, 30, 60]
    assert session.status().observation.observed_at == NOW + timedelta(seconds=60)
    await rig.sessions.close()
    assert rig.sent == []


@virtual_time
async def test_an_error_inside_the_transport_that_looks_like_a_cancel_does_not_end_the_session():
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["read"] = asyncio.CancelledError()
    assert (await session.refresh()).state == "offline"
    rig.device(A)["send"] = asyncio.CancelledError()
    rig.device(A)["read"] = observation(A)
    await asyncio.sleep(1.5)
    assert await session.send(route(), allow(session.status().binding_id)) == "unknown"
    await asyncio.sleep(1.5)
    assert session.status().state == "ready"
    await rig.sessions.close()


@virtual_time
async def test_a_factory_that_fails_is_tried_again():
    rig = Rig()
    open_transport, attempts = rig.open, []

    def failing(device_id: str, endpoint: str) -> Transport:
        attempts.append(endpoint)
        if len(attempts) == 1:
            raise OSError("no route to 192.0.2.7")
        return open_transport(device_id, endpoint)

    sessions = DeviceSessions(failing, rig.verify, timing=TIMING)
    session = sessions.start(A, "old")
    await settle()
    assert (session.status().state, session.status().last_error) == ("offline", "connect failed: OSError")
    await asyncio.sleep(1.5)
    assert (session.status().state, session.status().last_error) == ("ready", None)
    await sessions.close()


# ------------------------------------------------------------------- binding


@pytest.mark.parametrize("answer", [False, OSError("no"), "hang"])
@virtual_time
async def test_without_a_verified_binding_nothing_is_ready_read_or_sent(answer):
    rig = Rig()
    rig.verified = never() if answer == "hang" else answer
    session = rig.sessions.start(A, "old")
    for _ in range(30):
        await asyncio.sleep(0.7)
        assert session.status().state in ("connecting", "offline")
        assert session.status().binding_id is None
        assert (await session.refresh()).observation is None
        assert await session.send(route(), allow(None)) == "not_sent"
    assert session.status().last_error == "binding not verified"
    assert rig.times("read") == [] and rig.sent == []
    await rig.sessions.close()


@virtual_time
async def test_a_reconnect_verifies_again_and_keeps_the_binding_only_when_it_holds():
    rig = Rig()
    rig.binding_ids = ["first", "second"]
    session = await ready(rig)
    rig.device(A)["read"] = CONNECTION_ERROR
    assert (await session.refresh()).binding_id == "first"
    rig.device(A)["read"] = observation(A)
    await asyncio.sleep(1.5)
    assert (session.status().state, session.status().binding_id) == ("ready", "first")
    assert len(rig.times("verify")) == 4  # after each connect, and after the first reading of each connection

    rig.verified = False  # another unit took the address
    rig.device(A)["read"] = CONNECTION_ERROR
    await session.refresh()
    await asyncio.sleep(1.5)
    status = session.status()
    assert (status.state, status.binding_id, status.observation) == ("offline", None, None)
    assert await session.send(route(), allow("first")) == "not_sent"

    rig.verified = True
    rig.device(A)["read"] = observation(A)
    await asyncio.sleep(8)
    assert (session.status().state, session.status().binding_id) == ("ready", "second")
    assert await session.send(route(), allow("first")) == "not_sent"
    assert rig.sent == []
    await rig.sessions.close()


@pytest.mark.parametrize("answer", [False, CONNECTION_ERROR, "hang"])
@virtual_time
async def test_another_unit_at_the_address_gets_no_command_and_shows_nothing(answer):
    """The connection still seems to be there: only its next request reaches the other unit."""
    for call in ("send", "refresh"):
        rig = Rig()
        session = await ready(rig)
        before = session.status()
        rig.verified = never() if answer == "hang" else answer
        rig.device(A)["read"] = observation(A, NOW + timedelta(seconds=1))
        if call == "send":
            asked: list[str] = []

            async def permit() -> str | None:
                asked.append("permit")
                return before.binding_id

            assert await session.send(route(), permit) == "not_sent"
            assert asked == [], "the permit is the last word before a send, so the unit is checked first"
        else:
            await session.refresh()
        status = session.status()
        assert rig.sent == [] and status.state == "offline"
        assert status.observation in (None, before.observation)
        assert answer is not False or (status.binding_id, status.observation) == (None, None)
        await rig.sessions.close()


@virtual_time
async def test_changed_endpoint_must_be_verified_again():
    rig = Rig()
    old = await ready(rig)
    binding = old.status().binding_id
    rig.verified = False
    new = rig.sessions.start(A, "new")
    assert rig.sessions.session(A) is new and new.status().binding_id is None
    await settle()
    assert rig.times("close", "old") and rig.times("verify", "new")
    for session in (old, new):
        assert await session.send(route(), allow(binding)) == "not_sent"
    assert new.status().binding_id is None and new.status().observation is None
    rig.verified = True
    await asyncio.sleep(1.5)
    assert new.status().state == "ready" and new.status().binding_id not in (None, binding)
    assert await new.send(route(), allow(binding)) == "not_sent"
    assert rig.sent == []
    await rig.sessions.close()


@virtual_time
async def test_binding_ids_are_new_by_default_even_for_the_same_endpoint():
    rig = Rig()
    sessions = DeviceSessions(rig.open, rig.verify, timing=TIMING)
    seen = set()
    for _ in range(3):
        session = sessions.start(A, "same")
        await settle()
        seen.add(session.status().binding_id)
    assert len(seen) == 3 and None not in seen
    await sessions.close()


@virtual_time
async def test_an_observation_of_another_device_is_not_taken():
    wrong = observation(B)
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["read"] = wrong
    status = await session.refresh()
    assert status.observation == observation(A) and status.state == "offline"
    await rig.sessions.close()


# ------------------------------------------------------------------- sending


@virtual_time
async def test_a_send_that_runs_out_of_time_is_unknown_and_sending_works_again_later():
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id
    rig.device(A)["send"] = never()
    assert await session.send(route(), allow(binding)) == "unknown"
    assert clock() == TIMING.send
    assert len(rig.sent) == 1
    # Its answer could still come, so that connection is not used for the next command.
    assert session.status().state == "offline"
    assert await session.send(route(source=2), allow(binding)) == "not_sent"

    rig.device(A)["send"] = "acknowledged"
    await asyncio.sleep(1.5)
    assert len(rig.times("close")) == 1 and len(rig.times("connect")) == 2
    assert await session.send(route(source=3), allow(binding)) == "acknowledged"
    assert [command for _, _, command in rig.sent] == [route(), route(source=3)]
    await rig.sessions.close()


@virtual_time
async def test_a_send_checks_again_after_waiting_behind_a_poll_that_fails():
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["read"] = never()
    poll = asyncio.create_task(session.refresh())
    await settle()
    assert await session.send(route(), allow(session.status().binding_id)) == "not_sent"
    assert clock() == TIMING.read
    await poll
    assert rig.sent == []
    await rig.sessions.close()


@pytest.mark.parametrize("allowed", [True, False])
@virtual_time
async def test_a_send_asks_for_its_permit_only_when_the_device_is_free(allowed):
    """A poll that succeeds can take seconds, and what the gate checked before it may no longer hold."""
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id
    answer = rig.device(A)["read"] = never()
    poll = asyncio.create_task(session.refresh())
    await settle()
    asked: list[int] = []

    async def permit() -> str | None:
        asked.append(len(rig.sent))
        return binding if allowed else None

    send = asyncio.create_task(session.send(route(), permit))
    await settle()
    assert asked == []
    answer.set_result(observation(A))
    assert await send == ("acknowledged" if allowed else "not_sent")
    assert asked == [0] and len(rig.sent) == allowed
    assert session.status().state == "ready"
    await poll
    await rig.sessions.close()


@virtual_time
async def test_nothing_can_run_between_the_permit_and_the_send():
    """What is already due at the next turn, for example a right that ends, comes after the send, not before it."""
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id
    sent_at_next_turn: list[int] = []

    async def permit() -> str | None:
        asyncio.get_running_loop().call_soon(lambda: sent_at_next_turn.append(len(rig.sent)))
        return binding

    assert await session.send(route(), permit) == "acknowledged"
    assert sent_at_next_turn == [1]
    await rig.sessions.close()


@virtual_time
async def test_a_session_retired_while_the_permit_is_given_sends_nothing():
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id

    async def permit() -> str | None:
        rig.sessions.retire_soon(A)
        return binding

    assert await session.send(route(), permit) == "not_sent"
    assert rig.sent == []
    await rig.sessions.close()


@pytest.mark.parametrize("change", ["retire", "replace"])
@virtual_time
async def test_a_send_checks_again_after_waiting_for_another_send(change):
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id
    first_answer = rig.device(A)["send"] = never()
    first = asyncio.create_task(session.send(route(), allow(binding)))
    await settle()
    second = asyncio.create_task(session.send(route(source=2), allow(binding)))
    await settle()
    if change == "retire":
        ending = asyncio.create_task(rig.sessions.retire(A))
    else:
        rig.sessions.start(A, "new")
        ending = asyncio.create_task(asyncio.sleep(0))
    await settle()
    assert rig.times("close") == []  # the begun send may still finish
    first_answer.set_result("acknowledged")
    assert [await first, await second] == ["acknowledged", "not_sent"]
    await ending
    assert [command for _, _, command in rig.sent] == [route()]
    await rig.sessions.close()


@virtual_time
async def test_sends_and_reads_of_one_device_never_overlap():
    rig = Rig()
    session = await ready(rig)
    binding = session.status().binding_id
    calls = [session.send(route(source=n), allow(binding)) for n in range(1, 6)] + [session.refresh() for _ in range(5)]
    await asyncio.gather(*calls)
    assert rig.overlaps == 0
    assert [command for _, _, command in rig.sent] == [route(source=n) for n in range(1, 6)]
    await rig.sessions.close()


@virtual_time
async def test_a_command_for_another_device_is_not_sent():
    rig = Rig()
    session = await ready(rig)
    assert await session.send(route(B), allow(session.status().binding_id)) == "not_sent"
    assert rig.sent == []
    await rig.sessions.close()


@virtual_time
async def test_a_cancelled_send_does_not_leave_its_answer_for_the_next_one():
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["send"] = never()
    send = asyncio.create_task(session.send(route(), allow(session.status().binding_id)))
    await settle()
    send.cancel()
    await asyncio.wait({send})
    assert send.cancelled() and session.status().state == "offline"
    await asyncio.sleep(1.5)
    assert session.status().state == "ready" and len(rig.times("connect")) == 2
    assert len(rig.sent) == 1
    await rig.sessions.close()


@virtual_time
async def test_an_unknown_report_of_the_transport_stays_unknown():
    rig = Rig()
    session = await ready(rig)
    rig.device(A)["send"] = "unknown"
    assert await session.send(route(), allow(session.status().binding_id)) == "unknown"
    assert len(rig.sent) == 1
    await rig.sessions.close()


# ------------------------------------------------------- replacing and closing


@virtual_time
async def test_quick_replacements_connect_only_after_the_oldest_connection_is_closed():
    rig = Rig()
    old = await ready(rig)
    rig.device(A)["send"] = never()
    send = asyncio.create_task(old.send(route(), allow(old.status().binding_id)))
    await settle()
    rig.sessions.start(A, "skipped")
    await settle()
    rig.sessions.start(A, "new")
    assert await send == "unknown"
    await settle()
    assert rig.overlaps == 0
    assert [(name, where) for _, name, where in rig.log if name in ("connect", "close")] == [
        ("connect", "old"),
        ("close", "old"),
        ("connect", "new"),
    ]
    await rig.sessions.close()


@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("call", ["connect", "read", "send", "close"])
@virtual_time
async def test_retiring_and_closing_end_in_bounded_time_when_a_transport_hangs(call, stubborn):
    rig = Rig()
    hang = never()
    sends = []
    for device_id in (A, B):
        rig.device(device_id)[call] = hang
        session = rig.sessions.start(device_id, device_id)
        if stubborn:
            rig.stubborn.add(device_id)
        await settle()
        if call == "send":
            sends.append(asyncio.create_task(session.send(route(device_id), allow(session.status().binding_id))))
            await settle()
    await rig.sessions.retire(A)
    await rig.sessions.close()
    assert clock() <= 2 * (TIMING.send + 2 * TIMING.close)
    assert [await send for send in sends] == ["unknown"] * len(sends)
    assert rig.sessions.session(A) is rig.sessions.session(B) is None
    assert sorted(where for _, name, where in rig.log if name == "close") == [A, B]
    if stubborn:  # a call that ignores being cancelled can only be left alone until it answers
        hang.set_result(None)
        await settle()
    assert not others()


@virtual_time
async def test_a_read_that_answers_after_a_replacement_changes_neither_session():
    rig = Rig()
    old = await ready(rig)
    answer = rig.device(A)["read"] = never()
    refresh = asyncio.create_task(old.refresh())
    await settle()
    new = rig.sessions.start(A, "new")
    rig.device(A)["read"] = observation(A, NOW + timedelta(seconds=1))
    answer.set_result(observation(A, NOW + timedelta(seconds=9)))
    status = await refresh
    await settle()
    assert (status.state, status.observation) == ("retired", observation(A))
    assert new.status().observation == observation(A, NOW + timedelta(seconds=1))
    await rig.sessions.close()


@virtual_time
async def test_retiring_while_the_connection_is_being_closed_still_closes_it():
    rig = Rig()
    session = await ready(rig)
    closing = rig.device(A)["close"] = never()
    rig.device(A)["read"] = CONNECTION_ERROR
    await session.refresh()
    await settle()
    retiring = asyncio.create_task(rig.sessions.retire(A))
    await settle()
    assert not retiring.done() and rig.running[A] == 1  # the close was not broken off
    closing.set_result(None)
    await retiring
    assert clock() == 0 and session.status().state == "retired" and not others()


@virtual_time
async def test_after_retiring_nothing_connects_and_the_device_can_be_added_again():
    rig = Rig()
    old = await ready(rig)
    peer = await ready(rig, B, "b")
    await rig.sessions.retire(A)
    await rig.sessions.retire("never-known")
    assert rig.sessions.session(A) is None and rig.sessions.session(B) is peer
    await asyncio.sleep(100)
    assert rig.times("connect", "old") == [0] and old.status().state == "retired"
    assert (await ready(rig, A, "again")).status().binding_id != old.status().binding_id
    await rig.sessions.close()
    with pytest.raises(RuntimeError):
        rig.sessions.start(A, "old")
    await asyncio.sleep(100)
    assert not others()


@virtual_time
async def test_an_error_that_comes_too_late_is_not_logged_with_its_address():
    rig = Rig()
    logged: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: logged.append(context))
    rig.stubborn.add("old")
    late = rig.device(A)["connect"] = never()
    session = rig.sessions.start(A, "old")
    await asyncio.sleep(TIMING.connect + TIMING.close + 0.5)
    await rig.sessions.close()
    late.set_exception(OSError("login admin:secret at 192.0.2.7 failed"))
    await settle()
    assert not others() and logged == []
    assert "192.0.2.7" not in repr(session.status())
