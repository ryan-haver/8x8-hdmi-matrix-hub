"""The scene engine's real parts together: runner, planner, journal, gate and executor.

Only the devices are doubles. The bench has a console matrix that feeds a PC matrix,
and the PC matrix feeds a capture input and a monitor.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest

from hub.domain.scene_permissions import Authority, Principal
from hub.domain.scene_runner import Installation, Runner
from hub.domain.scene_triggers import Once, Trigger, TriggerScheduler
from hub.domain.scene_types import (
    Command,
    Connection,
    DeviceObservation,
    Policy,
    Port,
    PortRef,
    Receipt,
    ReceiptKey,
    Route,
    Scene,
    SceneAction,
    SceneRefusedError,
    SendPermit,
    SendReport,
    SessionStatus,
    ShowSource,
    Topology,
    TopologyDevice,
    Wait,
)
from hub.persistence.occurrences import OccurrenceStore
from hub.persistence.scene_journal import FileSceneJournal, SceneJournalError

pytestmark = pytest.mark.mock


def port(name: str) -> PortRef:
    return PortRef(*name.split("/"))


def route(shown: str, output: str) -> Route:
    return Route(port(shown), port(output))


PRIVATE = Policy(private_sources=frozenset({port("console/out")}), capture_inputs=frozenset({port("capture/in")}))


def topology(policy: Policy) -> Topology:
    def device(name: str, inputs: int, outputs: int, *capabilities: str) -> TopologyDevice:
        numbered = inputs + outputs > 1
        return TopologyDevice(name, "model", frozenset(capabilities), (
            *(Port(f"in{n}" if numbered else "in", "input", n) for n in range(1, inputs + 1)),
            *(Port(f"out{n}" if numbered else "out", "output", n) for n in range(1, outputs + 1)),
        ))

    cables = (
        ("console/out", "bk-console/in1"), ("arcade/out", "bk-console/in2"), ("pc/out", "bk-pc/in1"),
        ("bk-console/out1", "bk-pc/in2"), ("bk-pc/out1", "capture/in"), ("bk-pc/out2", "monitor/in"),
        ("bk-console/out2", "tv/in"),
    )
    return Topology("home", policy.revision, (
        device("console", 0, 1), device("arcade", 0, 1), device("pc", 0, 1), device("capture", 1, 0),
        device("monitor", 1, 0), device("tv", 1, 0), device("bk-console", 2, 2, "route"),
        device("bk-pc", 2, 2, "route"),
    ), tuple(Connection(f"cable-{n}", port(a), port(b)) for n, (a, b) in enumerate(cables)))


class Matrix:
    """One matrix and its session in one."""

    def __init__(self, bench: Bench, device_id: str) -> None:
        self.bench, self.device_id = bench, device_id
        self.routes = {port(f"{device_id}/out{n}"): port(f"{device_id}/in2") for n in (1, 2)}
        self.sent: list[Command] = []
        self.state: Literal["ready", "offline"] = "ready"
        self.answer: SendReport = "acknowledged"
        #: False: the command is still on its way.
        self.lands = True
        #: What a read meets: an answer, no answer, or a connection that breaks.
        self.reading: Literal["works", "fails", "breaks", "hangs"] = "works"
        self.reads = 0
        #: Set to hold a send after it has reached the device.
        self.hold: asyncio.Event | None = None
        self.reached = asyncio.Event()
        self.seen: DeviceObservation | None = None

    def status(self) -> SessionStatus:
        return SessionStatus(self.device_id, self.state, "binding", self.seen)

    async def refresh(self) -> SessionStatus:
        await asyncio.sleep(0)
        self.reads += 1
        if self.reading == "hangs":
            await asyncio.Event().wait()
        if self.reading == "breaks":
            self.state = "offline"
        if self.state == "ready" and self.reading == "works":
            self.seen = DeviceObservation(self.device_id, self.bench.now(), dict(self.routes))
        return self.status()

    async def send(self, command: Command, permit: SendPermit) -> SendReport:
        assert isinstance(command, Route)
        if await permit() != "binding":
            return "not_sent"
        self.sent.append(command)
        if self.lands:
            self.routes[command.destination] = command.source
        self.bench.look()
        self.reached.set()
        if self.hold:
            await self.hold.wait()
        return self.answer


class Bench:
    def __init__(self, path: Path, policy: Policy | None = None) -> None:
        self.path, self.policy = path / "journal.db", policy or Policy()
        self.time = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        self.matrices = {name: Matrix(self, name) for name in ("bk-console", "bk-pc")}
        self.scenes: dict[str, Scene] = {}
        self.captured: list[str] = []

    def now(self) -> datetime:
        self.time += timedelta(milliseconds=1)
        return self.time

    def session(self, device_id: str) -> Matrix | None:
        return self.matrices.get(device_id)

    def look(self) -> None:
        """Note which source the capture input shows."""
        shown = self.matrices["bk-pc"].routes[port("bk-pc/out1")].port_id
        if shown == "in2":
            console = self.matrices["bk-console"].routes[port("bk-console/out1")].port_id
            shown = {"in1": "console", "in2": "arcade"}[console]
        self.captured.append(shown)

    def save(self, name: str, *steps: SceneAction) -> None:
        self.scenes[name] = Scene(name, "home", name, "global", frozenset(self.matrices), frozenset(), steps)

    def installation(self) -> Installation:
        me = Principal("home", "me", frozenset(self.matrices))
        return Installation(
            topology(self.policy), self.policy, Authority("standalone", 1), self.scenes, {"me": me}
        )

    async def start(self) -> Runner:
        """The hub starts, also after a crash."""
        self.journal = await FileSceneJournal.open(self.path, self.now)
        self.recovered = await self.journal.recover()
        return Runner(self.installation, self, self.journal, self.now)

    @property
    def sent(self) -> list[Command]:
        return [command for matrix in self.matrices.values() for command in matrix.sent]


def press(name: str) -> ReceiptKey:
    return ReceiptKey("home", "me", name)


def outcomes(receipt: Receipt) -> list[str | None]:
    assert receipt.finished
    return [step.outcome for step in receipt.steps]


async def test_scenes_of_both_matrices_run_together_and_a_repeated_press_sends_nothing(tmp_path):
    bench = Bench(tmp_path)
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    bench.save("console", route("bk-console/in1", "bk-console/out2"))
    hub = await bench.start()
    first, second = await asyncio.gather(hub.run("pc", press("1")), hub.run("console", press("2")))
    assert outcomes(first) == outcomes(second) == ["applied"]
    assert await hub.run("pc", press("1")) == first
    assert await (await bench.start()).run("pc", press("1")) == first
    assert len(bench.sent) == 2


@pytest.mark.parametrize(("age", "shown", "planned"), [(8, "in2", True), (8, "in1", False), (12, "in2", False)])
async def test_a_recent_cached_read_can_plan_but_never_authorize_capture(tmp_path, age, shown, planned):
    """The capture input gets its picture through the console matrix, where input 1 is private."""
    bench = Bench(tmp_path, PRIVATE)
    bench.save("stream", route("bk-pc/in2", "bk-pc/out1"))  # names both matrices and switches one
    bench.matrices["bk-pc"].routes[port("bk-pc/out1")] = port("bk-pc/in1")
    console = bench.matrices["bk-console"]
    console.routes[port("bk-console/out1")] = port(f"bk-console/{shown}")
    await console.refresh()
    bench.time += timedelta(seconds=age)
    console.reading = "hangs"
    hub = await bench.start()
    async with asyncio.timeout(5):
        if planned:
            assert outcomes(await hub.run("stream", press("1"))) == ["policy_rejected"]
        else:
            with pytest.raises(SceneRefusedError):
                await hub.run("stream", press("1"))
    assert not bench.sent and console.reads == 2, "one waiting reading is enough for all scenes"


@pytest.mark.parametrize("change", ["protected", "stale", "missing", "replaced"])
async def test_watched_path_must_still_be_safe_when_the_session_grants_the_send(tmp_path, monkeypatch, change):
    bench = Bench(tmp_path, Policy(protected_inputs=frozenset({port("monitor/in")})))
    pc, console = bench.matrices["bk-pc"], bench.matrices["bk-console"]
    pc.routes[port("bk-pc/out2")] = port("bk-pc/in1")
    bench.save("play", route("bk-console/in1", "bk-console/out1"))
    hub = await bench.start()
    send = console.send

    async def while_waiting(command, permit):
        if change == "stale":
            bench.time += timedelta(seconds=11)
        elif change == "replaced":
            bench.matrices["bk-pc"] = Matrix(bench, "bk-pc")
        else:
            if change == "missing":
                del pc.routes[port("bk-pc/out2")]
            else:
                pc.routes[port("bk-pc/out2")] = port("bk-pc/in2")
            await pc.refresh()
        return await send(command, permit)

    monkeypatch.setattr(console, "send", while_waiting)
    assert outcomes(await hub.run("play", press("1"))) == ["policy_rejected"]
    assert not bench.sent and not await hub.fenced_outputs()


async def test_a_picture_comes_through_both_matrices_in_one_scene(tmp_path):
    bench = Bench(tmp_path)
    bench.save("play", ShowSource(port("console/out"), port("monitor/in")), Wait(0))
    receipt = await (await bench.start()).run("play", press("1"))
    assert outcomes(receipt) == ["applied", "applied", None]
    assert bench.sent == [route("bk-console/in1", "bk-console/out1"), route("bk-pc/in2", "bk-pc/out2")]


@pytest.mark.parametrize("order", [("play", "stream"), ("stream", "play")])
async def test_two_scenes_that_are_safe_alone_never_show_the_private_picture_together(tmp_path, order):
    bench = Bench(tmp_path, PRIVATE)
    bench.matrices["bk-pc"].routes[port("bk-pc/out1")] = port("bk-pc/in1")
    bench.save("play", route("bk-console/in1", "bk-console/out1"))
    bench.save("stream", route("bk-pc/in2", "bk-pc/out1"))
    hub = await bench.start()
    receipts = await asyncio.gather(*(hub.run(name, press(name)) for name in order), return_exceptions=True)
    refused = [r for r in receipts if isinstance(r, SceneRefusedError) or outcomes(r) == ["policy_rejected"]]
    assert len(refused) == 1
    assert len(bench.sent) == 1
    assert "console" not in bench.captured


async def test_a_lost_answer_blocks_what_builds_on_it_until_someone_releases_it(tmp_path):
    bench = Bench(tmp_path)
    bench.save("play", route("bk-console/in1", "bk-console/out1"))
    bench.save("watch", route("bk-pc/in2", "bk-pc/out2"))
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    hub = await bench.start()
    bench.matrices["bk-console"].answer = "unknown"
    assert outcomes(await hub.run("play", press("1"))) == ["converged_unattributed"]
    bench.matrices["bk-console"].answer = "acknowledged"
    for attempt in ("before", "after a restart"):
        assert outcomes(await hub.run("play", press(f"play {attempt}"))) == ["policy_rejected"]
        assert outcomes(await hub.run("watch", press(f"watch {attempt}"))) == ["policy_rejected"]
        assert outcomes(await hub.run("pc", press(f"pc {attempt}"))) == ["applied"]
        hub = await bench.start()
    (fence,) = await bench.journal.fences()
    await bench.journal.release_fence(fence, "me", "looked at the screen")
    assert outcomes(await hub.run("watch", press("released"))) == ["applied"]


async def private_bench(path: Path) -> tuple[Bench, Runner]:
    """The capture input shows the PC, and ``play`` brings the private console one step closer to it."""
    bench = Bench(path, PRIVATE)
    bench.matrices["bk-pc"].routes[port("bk-pc/out1")] = port("bk-pc/in1")
    bench.save("play", route("bk-console/in1", "bk-console/out1"))
    bench.save("stream", route("bk-pc/in2", "bk-pc/out1"))
    return bench, await bench.start()


async def test_a_late_command_could_still_turn_the_capture_input_so_the_private_picture_stays_away(tmp_path):
    bench, hub = await private_bench(tmp_path)
    pc = bench.matrices["bk-pc"]
    pc.answer, pc.lands = "unknown", False
    assert outcomes(await hub.run("stream", press("1"))) == ["delivery_unknown"]
    with pytest.raises(SceneRefusedError):  # although the matrix still reports the PC on the capture input
        await hub.run("play", press("2"))
    assert bench.matrices["bk-console"].sent == []


async def test_the_same_holds_while_the_end_of_that_command_cannot_be_recorded(tmp_path, monkeypatch):
    bench, hub = await private_bench(tmp_path)
    pc = bench.matrices["bk-pc"]
    pc.answer, pc.lands = "unknown", False

    async def full(*_: Any) -> None:
        raise SceneJournalError("the disk is full")

    with monkeypatch.context() as broken:
        broken.setattr(bench.journal, "finish_step", full)
        with pytest.raises(SceneJournalError):
            await hub.run("stream", press("1"))
    assert await bench.journal.fences() == frozenset()
    for look in (hub.preview("play", "me"), hub.run("play", press("2"))):
        with pytest.raises(SceneRefusedError):
            await look
    assert bench.matrices["bk-console"].sent == []


async def test_a_command_that_is_under_way_does_not_stop_a_scene_it_cannot_harm(tmp_path):
    """Only the monitor is protected. The other matrix feeds an input that the monitor does not show."""
    bench = Bench(tmp_path, Policy(protected_inputs=frozenset({port("monitor/in")})))
    pc = bench.matrices["bk-pc"]
    pc.routes[port("bk-pc/out2")] = port("bk-pc/in1")
    bench.save("same", route("bk-pc/in1", "bk-pc/out2"))
    bench.save("play", route("bk-console/in1", "bk-console/out1"))
    hub = await bench.start()
    pc.hold = asyncio.Event()
    await hub.start("same", press("1"))
    await pc.reached.wait()
    assert outcomes(await hub.run("play", press("2"))) == ["applied"]
    pc.hold.set()
    assert outcomes(await hub.run("same", press("1"))) == ["applied"]


async def test_a_picture_that_is_exposed_blocks_others_until_the_command_that_hides_it_has_arrived(tmp_path):
    bench = Bench(tmp_path, PRIVATE)
    bench.matrices["bk-console"].routes[port("bk-console/out1")] = port("bk-console/in1")
    bench.save("hide", route("bk-pc/in1", "bk-pc/out1"))
    bench.save("tv", route("bk-console/in2", "bk-console/out2"))
    hub = await bench.start()
    pc = bench.matrices["bk-pc"]
    pc.lands, pc.hold = False, asyncio.Event()
    await hub.start("hide", press("1"))
    await pc.reached.wait()
    with pytest.raises(SceneRefusedError):
        await hub.run("tv", press("2"))
    pc.routes[port("bk-pc/out1")] = port("bk-pc/in1")
    pc.hold.set()
    assert outcomes(await hub.run("hide", press("1"))) == ["applied"]
    assert outcomes(await hub.run("tv", press("3"))) == ["applied"]


async def test_a_command_that_ends_while_the_devices_are_read_is_not_missed(tmp_path, monkeypatch):
    """The read shows the PC on the capture input, the command arrives after it, and then nothing is under way."""
    bench, hub = await private_bench(tmp_path)
    pc, console = bench.matrices["bk-pc"], bench.matrices["bk-console"]
    read_once, pc.hold = pc.refresh, asyncio.Event()
    pc.lands = False
    begun = await hub.start("stream", press("1"))
    await pc.reached.wait()
    old = replace((await read_once()).observation)

    async def late() -> SessionStatus:
        if not pc.hold.is_set():
            pc.routes[port("bk-pc/out1")] = port("bk-pc/in2")
            pc.hold.set()
            while not (await bench.journal.receipt(begun.run_id)).finished:
                await asyncio.sleep(0)
            return replace(pc.status(), observation=old)
        return await read_once()

    monkeypatch.setattr(pc, "refresh", late)
    with pytest.raises(SceneRefusedError):
        await hub.preview("play", "me")
    assert console.sent == []


async def test_a_command_that_begins_and_ends_while_the_devices_are_read_is_not_missed(tmp_path, monkeypatch):
    bench, hub = await private_bench(tmp_path)
    pc = bench.matrices["bk-pc"]
    read_once, first = pc.refresh, True

    async def late() -> SessionStatus:
        nonlocal first
        if not first:
            return await read_once()
        first = False
        old = replace(await read_once())
        assert outcomes(await hub.run("stream", press("1"))) == ["applied"]
        return old

    monkeypatch.setattr(pc, "refresh", late)
    with pytest.raises(SceneRefusedError):
        await hub.preview("play", "me")


@pytest.mark.parametrize("change", ["edited", "deleted"])
async def test_a_used_key_never_answers_for_a_scene_that_is_another_one_now(tmp_path, change):
    bench = Bench(tmp_path)
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    hub = await bench.start()
    assert outcomes(await hub.run("pc", press("1"))) == ["applied"]
    if change == "edited":  # to something that cannot be planned
        bench.save("pc", route("bk-pc/in1", "bk-pc/out2"), route("bk-pc/in2", "bk-pc/out2"))
    else:
        del bench.scenes["pc"]
    for call in (hub.run, hub.start):
        with pytest.raises(SceneRefusedError, match="idempotency_conflict"):
            await call("pc", press("1"))
        with pytest.raises(SceneRefusedError, match="policy_rejected"):
            await call("pc", press("new"))
    assert len(bench.sent) == 1


async def test_a_send_that_is_under_way_counts_for_other_plans(tmp_path):
    bench, hub = await private_bench(tmp_path)
    pc = bench.matrices["bk-pc"]
    pc.lands, pc.hold = False, asyncio.Event()
    await hub.start("stream", press("1"))
    await pc.reached.wait()
    with pytest.raises(SceneRefusedError):
        await hub.preview("play", "me")
    pc.hold.set()
    await hub.stop()


@pytest.mark.parametrize("restarted", [False, True])
async def test_an_uncertain_run_is_found_again_although_it_blocks_its_own_scene(tmp_path, restarted):
    bench, hub = await private_bench(tmp_path)
    pc = bench.matrices["bk-pc"]
    pc.answer, pc.lands = "unknown", False
    first = await hub.run("stream", press("1"))
    assert outcomes(first) == ["delivery_unknown"]
    if restarted:
        hub = await bench.start()
    assert await hub.run("stream", press("1")) == first
    assert await hub.start("stream", press("1")) == first
    with pytest.raises(SceneRefusedError, match="idempotency_conflict"):
        await hub.run("play", press("1"))
    assert len(bench.sent) == 1


@pytest.mark.parametrize("trouble", ["offline", "breaks", "fails"])
async def test_a_private_picture_stays_away_from_a_matrix_that_cannot_be_read_now(tmp_path, trouble):
    bench, hub = await private_bench(tmp_path)
    await hub.preview("play", "me")  # everything could be read a moment ago
    pc = bench.matrices["bk-pc"]
    if trouble == "offline":
        pc.state = "offline"
    else:
        pc.reading = trouble
    if trouble == "fails":
        bench.time += timedelta(minutes=1)
    reads = pc.reads
    with pytest.raises(SceneRefusedError):
        await hub.run("play", press("1"))
    assert bench.sent == []
    assert (pc.reads == reads) is (trouble == "offline"), "an offline matrix is not asked, which would take time"


async def test_a_crash_during_a_send_repeats_nothing_and_claims_nothing(tmp_path):
    bench = Bench(tmp_path)
    bench.save("play", route("bk-console/in1", "bk-console/out1"), Wait(0), route("bk-pc/in2", "bk-pc/out2"))
    console = bench.matrices["bk-console"]
    console.hold = asyncio.Event()
    begun = await (await bench.start()).start("play", press("1"))
    await console.reached.wait()
    hub = await bench.start()  # the old process never gets to write its result
    (recovered,) = bench.recovered
    assert recovered.run_id == begun.run_id
    assert [step.state for step in recovered.steps] == ["unknown", "cancelled", "cancelled"]
    assert (await hub.run("play", press("1"))).run_id == begun.run_id
    assert bench.sent == [route("bk-console/in1", "bk-console/out1")]
    console.hold.set()
    await asyncio.sleep(0.2)
    assert await bench.journal.receipt(begun.run_id) == recovered


async def test_an_offline_matrix_stops_only_its_own_scenes(tmp_path):
    bench = Bench(tmp_path)
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    bench.save("console", route("bk-console/in1", "bk-console/out2"))
    bench.matrices["bk-console"].state = "offline"
    hub = await bench.start()
    assert outcomes(await hub.run("pc", press("1"))) == ["applied"]
    assert outcomes(await hub.run("console", press("2"))) == ["unreachable_before_send"]
    assert bench.matrices["bk-console"].sent == []


async def test_a_running_scene_can_be_cancelled_by_the_id_it_returned(tmp_path):
    bench = Bench(tmp_path)
    bench.save("slow", route("bk-pc/in1", "bk-pc/out2"), Wait(3_600_000), route("bk-pc/in2", "bk-pc/out2"))
    bench.save("steps", route("bk-pc/in1", "bk-pc/out2"), Wait(3_600_000), route("bk-pc/in1", "bk-pc/out1"))
    hub = await bench.start()
    with pytest.raises(SceneRefusedError):  # one output cannot show two things in one scene
        await hub.start("slow", press("0"))
    begun = await hub.start("steps", press("1"))
    await bench.matrices["bk-pc"].reached.wait()
    await hub.cancel(begun.run_id)
    ended = await hub.run("steps", press("1"))
    assert [step.state for step in ended.steps] == ["confirmed", "cancelled", "cancelled"]


async def test_a_change_saved_after_the_preview_or_an_unknown_caller_sends_nothing(tmp_path):
    bench = Bench(tmp_path)
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    hub = await bench.start()
    before = await hub.preview("pc", "me")
    bench.save("pc", route("bk-pc/in2", "bk-pc/out2"))
    assert (await hub.preview("pc", "me")).request_digest != before.request_digest
    with pytest.raises(SceneRefusedError):
        await hub.run("pc", replace(press("1"), principal_id="stranger"))
    with pytest.raises(SceneRefusedError) as refused:
        await hub.preview("pc", "hunter2 at 192.0.2.7")
    assert "hunter2" not in f"{refused.value} {refused.value.subject}"
    assert bench.sent == []


async def test_a_button_and_a_schedule_run_the_real_engine_once_each(tmp_path):
    bench = Bench(tmp_path)
    bench.save("pc", route("bk-pc/in1", "bk-pc/out2"))
    bench.save("console", route("bk-console/in1", "bk-console/out2"))
    saved_at = bench.now()
    triggers = [
        Trigger("desk-button", "pc", "me", "button", saved_at),
        Trigger("evening", "console", "me", Once(date(2026, 12, 1), time(20, 0)), saved_at),
        Trigger("foreign", "pc", "stranger", "button", saved_at),
    ]

    async def start() -> TriggerScheduler:
        store = OccurrenceStore(tmp_path / "occurrences.db")
        store.recover()
        return TriggerScheduler("home", lambda: UTC, lambda: triggers, await bench.start(), store, bench.now, asyncio.sleep)

    scheduler = await start()
    pressed = await asyncio.gather(*(scheduler.deliver("desk-button", "press-1") for _ in range(3)))
    assert [each.state for each in pressed] == ["finished"] * 3
    assert pressed[0].receipt is not None
    assert outcomes(pressed[0].receipt) == ["applied"]
    assert (await scheduler.deliver("foreign", "press-1")).state == "refused"
    assert await scheduler.tick() == ()
    assert len(bench.sent) == 1

    bench.time = datetime(2026, 12, 1, 20, 0, 1, tzinfo=UTC)
    assert [each.trigger_id for each in await scheduler.tick()] == ["evening"]
    await scheduler.wait_for_runs()
    assert bench.matrices["bk-console"].sent == [route("bk-console/in1", "bk-console/out2")]

    scheduler = await start()  # neither the press nor the evening comes again after a restart
    assert (await scheduler.deliver("desk-button", "press-1")).receipt == pressed[0].receipt
    assert await scheduler.tick() == ()
    assert len(bench.sent) == 2
