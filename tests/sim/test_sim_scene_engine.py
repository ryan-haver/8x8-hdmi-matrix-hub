"""The whole scene engine against three simulated BK-808 matrices, over their real HTTPS interface.

Four consoles are on the console matrix, which feeds the PC matrix through one cable. A
third matrix serves the rooms. The PC picture is private and one output of the PC matrix
feeds a capture input. Each hub start opens its own connections and the same journal file.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hub.domain.scene_permissions import Authority, Principal
from hub.domain.scene_runner import Installation, Runner
from hub.domain.scene_types import (
    Connection,
    Policy,
    Port,
    PortRef,
    Receipt,
    ReceiptKey,
    Route,
    Scene,
    SceneAction,
    SceneRefusedError,
    SetLayout,
    ShowSource,
    Topology,
    TopologyDevice,
)
from hub.persistence.scene_journal import FileSceneJournal
from hub.runtime.bk808_transport import Bk808Transport, bound_to
from hub.runtime.device_sessions import DeviceSessions, SessionTiming
from orei_matrix import OreiMatrix, write_verdict
from tools.simulator import Simulator

from .conftest import make_simulator

pytestmark = pytest.mark.mock

UNITS = {"bk-console": "02:00:00:00:00:0A", "bk-pc": "02:00:00:00:00:0B", "bk-rooms": "02:00:00:00:00:0D"}
FAST = SessionTiming(connect=5, read=2, send=2, close=1, poll=0.05, first_delay=0.05, longest_delay=0.1)
CABLES = (
    ("console/out", "bk-console/in1"), ("pc/out", "bk-pc/in1"), ("bk-console/out8", "bk-pc/in8"),
    ("bk-console/out1", "tv/in"), ("bk-pc/out1", "monitor/in"), ("bk-pc/out2", "capture/in"),
    *((f"console-{n}/out", f"bk-console/in{n}") for n in (2, 3, 4)),
    *((f"bk-console/out{n + 2}", f"bk-rooms/in{n}") for n in (1, 2, 3, 4)),
    *((f"bk-rooms/out{n}", f"room-{n}/in") for n in (1, 2, 3, 4)),
)
POLICY = Policy(private_sources=frozenset({PortRef("pc", "out")}), capture_inputs=frozenset({PortRef("capture", "in")}))


def port(name: str) -> PortRef:
    return PortRef(*name.split("/"))


def end(name: str, port_id: str, direction: str) -> TopologyDevice:
    return TopologyDevice(name, "model", frozenset(), (Port(port_id, direction, 1),))  # type: ignore[arg-type]


BK = {
    name: TopologyDevice(name, "bk-808", frozenset({"route"}), (
        *(Port(f"in{n}", "input", n) for n in range(1, 9)), *(Port(f"out{n}", "output", n) for n in range(1, 9)),
    ))
    for name in UNITS
}
TOPOLOGY = Topology(
    "home", POLICY.revision,
    (*(end(name, "out", "output") for name in ("console", "console-2", "console-3", "console-4", "pc")),
     *(end(name, "in", "input") for name in ("tv", "monitor", "capture", "room-1", "room-2", "room-3", "room-4")),
     *BK.values()),
    tuple(Connection(f"cable-{n}", port(start), port(stop)) for n, (start, stop) in enumerate(CABLES)),
)


def cable(start: str) -> str:
    """The ID of the cable that begins there."""
    return next(item.connection_id for item in TOPOLOGY.connections if item.source == port(start))


def scene(name: str, *steps: SceneAction) -> Scene:
    return Scene(name, "home", name, "global", frozenset(BK), frozenset(), steps)


SCENES = {item.scene_id: item for item in (
    scene("pc", ShowSource(port("pc/out"), port("monitor/in"))),
    scene("console", ShowSource(port("console/out"), port("tv/in"))),
    scene("console on the monitor", ShowSource(port("console/out"), port("monitor/in"))),
    # Four cables join these two matrices, so each picture has to name its own.
    scene("four consoles", *(
        ShowSource(port(f"{name}/out"), port(f"room-{n}/in"), (cable(f"bk-console/out{n + 2}"),))
        for n, name in enumerate(("console", "console-2", "console-3", "console-4"), 1)
    )),
    scene("no cable named", ShowSource(port("console/out"), port("room-1/in"))),
    scene("stream a console", ShowSource(port("console-2/out"), port("capture/in"))),
    scene("stream the pc", ShowSource(port("pc/out"), port("capture/in"))),
)}


def now() -> datetime:
    return datetime.now(UTC)


async def until(holds: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not holds():
            await asyncio.sleep(0.01)


@pytest.fixture
async def matrices() -> AsyncIterator[dict[str, Simulator]]:
    made = {name: make_simulator() for name in UNITS}
    try:
        for name, simulator in made.items():
            simulator.state.device["mac_address"] = UNITS[name]
            for output in simulator.state.outputs:
                output.source = 5
            await simulator.start()
        yield made
    finally:
        await asyncio.gather(*(simulator.stop() for simulator in made.values()))


def connect(device_id: str, endpoint: str) -> Bk808Transport:
    driver = OreiMatrix("127.0.0.1", port=int(endpoint), use_https=True)
    driver._connect_telnet = AsyncMock(return_value=False)  # type: ignore[method-assign]
    return Bk808Transport(BK[device_id], driver, now, write_verdict)


@asynccontextmanager
async def hub(matrices: dict[str, Simulator], path: Path, *, ready: bool = True):
    installation = Installation(
        TOPOLOGY, POLICY, Authority("standalone", 1), SCENES, {"me": Principal("home", "me", frozenset(BK))}
    )
    sessions = DeviceSessions(connect, bound_to(UNITS), timing=FAST)
    try:
        for name, simulator in matrices.items():
            sessions.start(name, str(simulator.https_port))
        if ready:
            await until(lambda: all(is_ready(sessions, name) for name in matrices))
        journal = await FileSceneJournal.open(path / "journal.db", now)
        await journal.recover()
        yield Runner(lambda: installation, sessions, journal, now), sessions, journal
    finally:
        await sessions.close()


def is_ready(sessions: DeviceSessions, name: str) -> bool:
    session = sessions.session(name)
    return session is not None and session.status().state == "ready"


def switches(simulator: Simulator) -> list[list[int]]:
    return [entry["payload"]["source"] for entry in simulator.log if entry["command"] == "video switch"]


def shown(simulator: Simulator, output: int) -> int:
    return simulator.state.outputs[output - 1].source


def press(name: str) -> ReceiptKey:
    return ReceiptKey("home", "me", name)


def outcomes(receipt: Receipt) -> list[str | None]:
    assert receipt.finished
    return [step.outcome for step in receipt.steps]


@pytest.mark.parametrize("order", [("pc", "four consoles"), ("four consoles", "pc"), "together"])
async def test_pc_and_four_console_scenes_do_not_disturb_each_other(matrices, tmp_path, order):
    async with hub(matrices, tmp_path) as (runner, _, _):
        if order == "together":
            receipts = await asyncio.gather(*(runner.run(name, press(name)) for name in ("pc", "four consoles")))
        else:
            receipts = [await runner.run(name, press(name)) for name in order]
    assert sorted(len(receipt.steps) for receipt in receipts) == [1, 8]
    assert all(set(outcomes(receipt)) == {"applied"} for receipt in receipts)
    routes = {name: [shown(simulator, output) for output in range(1, 9)] for name, simulator in matrices.items()}
    assert routes == {
        "bk-pc": [1, 5, 5, 5, 5, 5, 5, 5],
        "bk-console": [5, 5, 1, 2, 3, 4, 5, 5],
        "bk-rooms": [1, 2, 3, 4, 5, 5, 5, 5],
    }
    assert {name: len(switches(simulator)) for name, simulator in matrices.items()} == {
        "bk-pc": 1, "bk-console": 4, "bk-rooms": 4,
    }


async def test_a_scene_must_choose_when_several_cables_would_do(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, _, _):
        with pytest.raises(SceneRefusedError, match="more than one path"):
            await runner.run("no cable named", press("1"))
    assert [switches(simulator) for simulator in matrices.values()] == [[], [], []]


async def test_a_private_pc_is_never_streamed_but_a_console_is(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, _, _):
        assert outcomes(await runner.run("stream a console", press("1"))) == ["applied", "applied"]
        sent = len(switches(matrices["bk-pc"]))
        with pytest.raises(SceneRefusedError):
            await runner.run("stream the pc", press("2"))
        assert outcomes(await runner.run("pc", press("3"))) == ["applied"]
    assert len(switches(matrices["bk-pc"])) == sent + 1
    assert shown(matrices["bk-pc"], 2) == 8


async def test_a_console_reaches_the_monitor_through_both_matrices(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, _, _):
        assert outcomes(await runner.run("console on the monitor", press("1"))) == ["applied", "applied"]
    assert switches(matrices["bk-console"]) == [[8, 1]]
    assert switches(matrices["bk-pc"]) == [[1, 8]]


async def test_a_lost_connection_stops_one_matrix_and_heals_by_itself(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, sessions, _):
        matrices["bk-console"].faults.drop_http = True
        await until(lambda: not is_ready(sessions, "bk-console"))
        assert outcomes(await runner.run("pc", press("1"))) == ["applied"]
        assert outcomes(await runner.run("console", press("2"))) == ["unreachable_before_send"]
        assert switches(matrices["bk-console"]) == []
        matrices["bk-console"].faults.drop_http = False
        await until(lambda: is_ready(sessions, "bk-console"))
        assert switches(matrices["bk-console"]) == [], "nothing is sent late"
        assert outcomes(await runner.run("console", press("3"))) == ["applied"]


async def test_a_lost_answer_is_not_repeated_and_stays_blocked_after_a_restart(matrices, tmp_path):
    console = matrices["bk-console"]
    async with hub(matrices, tmp_path) as (runner, sessions, _):
        console.faults.comheads, console.faults.http_fault_count = ["video switch"], 1
        console.faults.drop_http = True
        first = await runner.run("console", press("1"))
        assert outcomes(first)[0] in ("delivery_unknown", "converged_unattributed")
        await until(lambda: is_ready(sessions, "bk-console"))
    assert len(switches(console)) == 1
    async with hub(matrices, tmp_path) as (runner, _, journal):
        assert await runner.run("console", press("1")) == first
        assert outcomes(await runner.run("console", press("2"))) == ["policy_rejected"]
        assert outcomes(await runner.run("pc", press("3"))) == ["applied"]
        assert len(switches(console)) == 1
        (fence,) = await journal.fences()
        await journal.release_fence(fence, "me", "looked at the TV")
        assert outcomes(await runner.run("console", press("4"))) == ["applied"]
    assert len(switches(console)) == 2


async def test_a_refusing_matrix_is_reported_and_leaves_nothing_blocked(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, _, journal):
        matrices["bk-console"].faults.reject_writes = True
        assert outcomes(await runner.run("console on the monitor", press("1"))) == ["policy_rejected", None]
        assert switches(matrices["bk-pc"]) == []
        assert await journal.fences() == frozenset()


async def test_another_matrix_at_the_saved_address_gets_no_command(matrices, tmp_path):
    matrices["bk-console"].state.device["mac_address"] = "02:00:00:00:00:0C"
    async with hub(matrices, tmp_path, ready=False) as (runner, sessions, _):
        await until(lambda: is_ready(sessions, "bk-pc"))
        await until(lambda: sessions.session("bk-console").status().last_error == "binding not verified")
        assert outcomes(await runner.run("console", press("1"))) == ["unreachable_before_send"]
        assert outcomes(await runner.run("pc", press("2"))) == ["applied"]
    assert switches(matrices["bk-console"]) == []


async def test_a_matrix_replaced_while_connected_gets_no_command(matrices, tmp_path):
    """The new unit does not know the old login. Logging in again there would make it pass for the old one."""
    console = matrices["bk-console"]
    async with hub(matrices, tmp_path) as (runner, sessions, _):
        session = sessions.session("bk-console")
        before = session.status().binding_id
        console.state.device["mac_address"] = "02:00:00:00:00:0C"
        console.expire_sessions()
        await until(lambda: session.status().last_error == "binding not verified")
        assert outcomes(await runner.run("console", press("1"))) == ["unreachable_before_send"]
        assert switches(console) == []

        console.state.device["mac_address"] = UNITS["bk-console"]
        await until(lambda: is_ready(sessions, "bk-console"))
        assert session.status().binding_id != before
        assert outcomes(await runner.run("console", press("2"))) == ["applied"]


async def test_a_login_that_expired_comes_back_by_itself(matrices, tmp_path):
    async with hub(matrices, tmp_path) as (runner, sessions, _):
        session = sessions.session("bk-pc")
        before = session.status().binding_id
        logins = [entry["command"] for entry in matrices["bk-pc"].log].count("login")
        matrices["bk-pc"].expire_sessions()
        await until(lambda: [entry["command"] for entry in matrices["bk-pc"].log].count("login") > logins)
        await until(lambda: is_ready(sessions, "bk-pc"))
        assert session.status().binding_id == before  # the same unit was verified again
        assert outcomes(await runner.run("pc", press("1"))) == ["applied"]


@pytest.mark.parametrize(
    ("result", "report"),
    [(1, "acknowledged"), ("success", "acknowledged"), (0, "refused"), ("failed", "refused"), (None, "unknown"),
     (2, "unknown"), ("busy", "unknown"), ([], "unknown")],
)
async def test_only_a_result_that_is_known_says_anything_about_a_send(result, report):
    transport = connect("bk-pc", "1")
    transport._driver = Mock(connected=True, _send_command=AsyncMock(
        return_value=(True, {"comhead": "video switch", "result": result})))
    assert await transport.send(Route(port("bk-pc/in1"), port("bk-pc/out1"))) == report


async def test_the_driver_neither_repeats_a_command_nor_reconnects_by_itself(matrices):
    """After a login that expired, the driver would normally log in and send again."""
    pc = matrices["bk-pc"]
    transport = connect("bk-pc", str(pc.https_port))
    await transport.connect()
    try:
        pc.expire_sessions()
        command = Route(port("bk-pc/in1"), port("bk-pc/out1"))
        assert await transport.send(command) == "refused"
        assert switches(pc) == [[1, 1]]
        assert shown(pc, 1) == 5

        with pytest.raises(ConnectionError):  # another unit may answer here now, so only the session logs in
            await transport.read()
        assert [entry["command"] for entry in pc.log].count("login") == 1

        await transport.connect()
        await transport.read()
        pc.faults.drop_http = True
        with pytest.raises(ConnectionError):
            await transport.read()
        pc.faults.drop_http = False
        requests = len(pc.log)
        await asyncio.sleep(1.5)  # the driver's own first attempt would come after one second at most
        assert len(pc.log) == requests
        assert await transport.send(command) == "not_sent"
    finally:
        await transport.close()


async def test_a_command_the_matrix_does_not_have_is_not_sent(matrices):
    pc = matrices["bk-pc"]
    transport = connect("bk-pc", str(pc.https_port))
    await transport.connect()
    try:
        for command in (
            Route(port("bk-pc/in9"), port("bk-pc/out1")),
            Route(port("bk-pc/in1"), port("bk-pc/out9")),
            Route(port("bk-pc/out1"), port("bk-pc/out2")),
            Route(port("bk-pc/in1"), port("bk-pc/in2")),
            SetLayout(port("bk-pc/out1"), "quad"),
        ):
            assert await transport.send(command) == "not_sent"
        assert switches(pc) == []
    finally:
        await transport.close()
