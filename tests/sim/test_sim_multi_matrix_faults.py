"""What a hub with three simulated matrices does when something breaks: a matrix, the disk or the hub itself.

Everything is judged from the commands the matrices received and what they show, and then compared with the
receipts. ``Rig`` looks for a private picture on the capture input after every single command.

The desk matrix has the private PC and feeds the hall matrix through two cables; that one feeds the live matrix,
which has the capture input. So a private picture is always two switches away from the capture input.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hub.domain.scene_types import PortRef, Route, SceneRefusedError
from hub.persistence.occurrences import OccurrenceStoreError
from hub.persistence.scene_journal import SceneJournalError
from hub.runtime import multi_matrix
from hub.runtime.bk808_transport import Bk808Transport
from hub.runtime.device_sessions import SessionTiming
from hub.runtime.multi_matrix import MultiMatrix
from telnet_client import register_simulator_loopback_port, unregister_simulator_loopback_port
from tools.simulator import DeviceState, Simulator

from .test_sim_multi_matrix_api import device, one_port, port

pytestmark = pytest.mark.mock

DESK, HALL, LIVE = "bk-desk", "bk-hall", "bk-live"
UNITS = {DESK: "02:00:00:00:00:1A", HALL: "02:00:00:00:00:1B", LIVE: "02:00:00:00:00:1C"}
QUICK = SessionTiming(connect=3, read=1, send=1, close=0.5, poll=0.05, first_delay=0.05, longest_delay=0.1)
CABLES = {
    "pc": ("pc/out", "bk-desk/in1"),
    **{f"console-{n}": (f"console-{n}/out", f"bk-desk/in{n + 1}") for n in (1, 2, 3)},
    "camera": ("camera/out", "bk-live/in1"),
    "hall-7": ("bk-desk/out7", "bk-hall/in7"),
    "hall-8": ("bk-desk/out8", "bk-hall/in8"),
    "live-8": ("bk-hall/out8", "bk-live/in8"),
    "desk-monitor": ("bk-desk/out1", "desk-monitor/in"),
    "hall-tv": ("bk-hall/out1", "hall-tv/in"),
    "live-monitor": ("bk-live/out2", "live-monitor/in"),
    "capture": ("bk-live/out1", "capture/in"),
}
#: Per scene: the source, the sink and the cable that decides between two paths.
SHOWS = {
    "desk-pc": ("pc", "desk-monitor", []),
    "desk-game": ("console-1", "desk-monitor", []),
    "hall-pc": ("pc", "hall-tv", ["hall-8"]),
    "hall-game": ("console-1", "hall-tv", ["hall-8"]),
    "hall-other": ("console-2", "hall-tv", ["hall-7"]),
    "stream": ("console-1", "capture", ["hall-8"]),
    "stream-other": ("console-3", "capture", ["hall-7"]),
    "stream-camera": ("camera", "capture", []),
    "live": ("camera", "live-monitor", []),
}
#: The outputs those scenes set. No other output may ever change.
NAMED = {(DESK, 1), (DESK, 7), (DESK, 8), (HALL, 1), (HALL, 8), (LIVE, 1), (LIVE, 2)}
START = 5  # an input without a cable, shown everywhere at the start

SWITCH, READ = "video switch", "get video status"


def show(scene_id: str, source: str, sink: str, via: list[str]) -> dict[str, Any]:
    return {"scene_id": scene_id, "name": scene_id, "scope": "global", "device_ids": sorted(UNITS), "steps": [
        {"kind": "show_source", "source": port(f"{source}/out"), "destination": port(f"{sink}/in"), "via": via}]}


SCENES = {scene_id: show(scene_id, *how) for scene_id, how in SHOWS.items()}


# ------------------------------------------------------------------- the matrices


@dataclass(frozen=True)
class Switch:
    """One switch command that reached a matrix, and whether the matrix carried it out."""

    device_id: str
    output: int
    input: int
    landed: bool

    @property
    def command(self) -> tuple[str, int, int]:
        return self.device_id, self.output, self.input


class Matrix(Simulator):
    """A simulated matrix that reports each switch at once and can be made to wait before it takes a command."""

    def __init__(self, device_id: str, report: Callable[[Switch], None]) -> None:
        super().__init__(DeviceState.default(), https_port=0, telnet_port=0, control_port=0, reboot_seconds=0.2)
        self.device_id = device_id
        self._report = report
        #: While it is set, requests with this ``comhead`` wait. ``waiting`` tells that one does.
        self.hold: str | None = None
        self.waiting = asyncio.Event()
        self._go = asyncio.Event()
        self._hung: Any = None
        #: Switch commands it has received and not finished yet. They can still land.
        self.switching = 0

    def let_go(self) -> None:
        self.hold = None
        self._go.set()
        self.waiting, self._go = asyncio.Event(), asyncio.Event()

    async def _handle_instr(self, request: Any) -> Any:
        comhead = json.loads(await request.text()).get("comhead")
        self.switching += comhead == SWITCH
        try:
            if comhead == self.hold:
                go = self._go
                self.waiting.set()
                await go.wait()
            return await super()._handle_instr(request)
        finally:
            self.switching -= comhead == SWITCH

    def _record(self, channel: str, command: Any, **extra: Any) -> dict[str, Any]:
        entry = super()._record(channel, command, **extra)
        if command == SWITCH and extra["payload"] is not self._hung:
            if extra.get("fault") == "hang_http":  # the simulator records this request again when it lets go
                self._hung = extra["payload"]
            output, shown = extra["payload"]["source"]
            self._report(Switch(self.device_id, output, shown, (extra.get("response") or {}).get("result") == 1))
        return entry


class Rig:
    """Three matrices, everything that was sent to them, and the promises that hold after every command."""

    def __init__(self) -> None:
        self.matrices = {device_id: Matrix(device_id, self._sent) for device_id in UNITS}
        self.switches: list[Switch] = []
        #: Commands that put a private picture on the capture input. Always empty.
        self.leaks: list[Switch] = []
        self.after_switch: Callable[[Switch], None] = lambda switch: None
        #: Per scene and step: the command that it means.
        self.commands: dict[str, dict[str, tuple[str, int, int]]] = {}
        self._was_private = False

    def __getitem__(self, device_id: str) -> Matrix:
        return self.matrices[device_id]

    def shown(self, device_id: str, output: int) -> int:
        return self.matrices[device_id].state.outputs[output - 1].source

    def by_hand(self, device_id: str, output: int, shown: int) -> None:
        """Somebody at the front panel."""
        self.matrices[device_id].state.outputs[output - 1].source = shown
        self._was_private = self.private_is_captured()

    def private_is_captured(self) -> bool:
        if self.shown(LIVE, 1) != 8 or (cable := self.shown(HALL, 8)) not in (7, 8):
            return False
        return self.shown(DESK, cable) == 1

    def _sent(self, switch: Switch) -> None:
        self.switches.append(switch)
        private = self.private_is_captured()
        if private and not self._was_private:
            self.leaks.append(switch)
        self._was_private = private
        self.after_switch(switch)

    def sent(self, device_id: str | None = None) -> list[tuple[int, int]]:
        return [(item.output, item.input) for item in self.switches if device_id in (None, item.device_id)]

    def agrees_with(self, *runs: dict[str, Any]) -> None:
        """Compare all commands so far with the receipts of all runs so far. Raises where they differ."""
        assert self.leaks == []
        surely: Counter[tuple[str, int, int]] = Counter()
        perhaps: Counter[tuple[str, int, int]] = Counter()
        done: Counter[tuple[str, int, int]] = Counter()
        for run in {run["run_id"]: run for run in runs}.values():
            for step in run["steps"]:
                command = self.commands[run["scene_id"]].get(step["step_id"])
                if command is None:  # a wait
                    continue
                was_sent = step["outcome"] in ("applied", "converged_unattributed") or "device refused" in step["detail"]
                surely[command] += was_sent
                perhaps[command] += was_sent or step["state"] in ("unknown", "attempting")
                done[command] += step["state"] == "confirmed"
        got = Counter(switch.command for switch in self.switches)
        landed = Counter(switch.command for switch in self.switches if switch.landed)
        for command in got | perhaps:
            assert surely[command] <= got[command] <= perhaps[command], (command, self.switches, runs)
            assert done[command] <= landed[command], (command, self.switches, runs)
        for device_id, matrix in self.matrices.items():
            for number, output in enumerate(matrix.state.outputs, 1):
                assert (device_id, number) in NAMED or output.source == START, (device_id, number)


def setup(rig: Rig) -> dict[str, Any]:
    ports = [{"port_id": f"{short}{n}", "name": f"{direction} {n}", "direction": direction, "number": n}
             for short, direction in (("in", "input"), ("out", "output")) for n in range(1, 9)]
    sources = ("pc", "console-1", "console-2", "console-3", "camera")
    sinks = ("desk-monitor", "hall-tv", "live-monitor", "capture")
    return {
        "time_zone": "America/New_York",
        "devices": [
            *(device(name, one_port("out", "output")) for name in sources),
            *(device(name, one_port("in", "input")) for name in sinks),
            *(device(name, ports, "bk-808", {"host": "127.0.0.1", "port": matrix.https_port,
                                             "hardware_address": UNITS[name]}) for name, matrix in rig.matrices.items()),
        ],
        "connections": [{"connection_id": name, "from": port(start), "to": port(end)}
                        for name, (start, end) in CABLES.items()],
        "policy": {"private_sources": [port("pc/out")], "capture_inputs": [port("capture/in")], "protected_inputs": []},
        "clients": [{"client_id": "phone", "device_ids": sorted(UNITS)}, {"client_id": "tablet", "device_ids": [DESK]}],
    }


@asynccontextmanager
async def three_matrices() -> AsyncIterator[Rig]:
    made = Rig()
    for name, matrix in made.matrices.items():
        matrix.state.device["mac_address"] = UNITS[name]
        for output in matrix.state.outputs:
            output.source = START
        await matrix.start()
    try:
        yield made
    finally:
        for matrix in made.matrices.values():
            matrix.let_go()
        await asyncio.gather(*(matrix.stop() for matrix in made.matrices.values()))


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    async with three_matrices() as made:
        yield made


# ------------------------------------------------------------------------ the hub


@asynccontextmanager
async def hub(
    folder: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC), timing: SessionTiming = QUICK
) -> AsyncIterator[MultiMatrix]:
    service = MultiMatrix(folder, clock=clock, timing=timing)
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


async def until(holds: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not holds():
            await asyncio.sleep(0.01)


def state(service: MultiMatrix, device_id: str) -> str:
    session = service._sessions.session(device_id)
    return session.status().state if session else "not_connected"


def problem(service: MultiMatrix, device_id: str) -> str | None:
    session = service._sessions.session(device_id)
    return session.status().last_error if session else None


async def ready(service: MultiMatrix, *device_ids: str) -> None:
    await until(lambda: all(state(service, device_id) == "ready" for device_id in device_ids or UNITS))


def wanted(scene: dict[str, Any]) -> list[tuple[str, int, int]]:
    """The commands that the scene means, worked out from the cables alone and without the hub."""

    def ways(start: str, sink: str) -> list[list[str]]:
        """Every way over the cables from one output, as the names of the cables."""
        found = []
        for name, (output, end) in CABLES.items():
            if output == start:
                found += [[name]] if end == sink else [
                    [name, *rest] for nearby, _ in CABLES.values() if nearby.split("/")[0] == end.split("/")[0]
                    for rest in ways(nearby, sink)]
        return found

    commands = set()
    for step in scene["steps"]:
        if step["kind"] == "route":
            commands.add((step["device_id"], int(step["destination_port_id"][3:]), int(step["source_port_id"][2:])))
        elif step["kind"] == "show_source":
            start, sink = (f"{step[end]['device_id']}/{step[end]['port_id']}" for end in ("source", "destination"))
            [way] = [way for way in ways(start, sink) if set(step["via"]) <= set(way)]
            for before, after in pairwise(way):
                (device_id, input_), (_, output) = CABLES[before][1].split("/"), CABLES[after][0].split("/")
                commands.add((device_id, int(output[3:]), int(input_[2:])))
        else:
            assert step["kind"] == "wait", "teach this function what the step means"
    return sorted(commands)


async def save_scenes(service: MultiMatrix, rig: Rig, scenes: Iterable[dict[str, Any]]) -> None:
    """Also notes which command each step means, for the comparison with what the matrices get."""
    for item in scenes:
        await service.save_scene(item, None)
        steps = (await service.preview(item["scene_id"], "operator"))["steps"]
        rig.commands[item["scene_id"]] = {
            step["step_id"]: (command["device_id"], int(command["destination_port_id"][3:]), int(command["source_port_id"][2:]))
            for step in steps if (command := step["command"])
        }
        assert sorted(rig.commands[item["scene_id"]].values()) == wanted(item), "the hub plans something else"


async def set_up(service: MultiMatrix, rig: Rig, *scene_ids: str) -> None:
    await service.save_setup(setup(rig), service.setup()["revision"], {})
    await ready(service)
    await save_scenes(service, rig, (SCENES[scene_id] for scene_id in scene_ids or SCENES))


async def finished(service: MultiMatrix, run_id: str) -> dict[str, Any]:
    async with asyncio.timeout(15):
        while not (run := await service.run_state(run_id, "operator"))["finished"]:
            await asyncio.sleep(0.01)
    return run


async def run(service: MultiMatrix, scene_id: str, key: str, caller: str = "operator") -> dict[str, Any]:
    return await finished(service, (await service.run(scene_id, caller, key, None))["run_id"])


async def press(service: MultiMatrix, trigger_id: str, event_id: str) -> dict[str, Any]:
    return await service.press(trigger_id, event_id, "operator")


async def history(service: MultiMatrix, trigger_id: str) -> list[dict[str, Any]]:
    return await service.history(trigger_id, "operator")


def outcomes(receipt: dict[str, Any]) -> list[str | None]:
    return [step["outcome"] for step in receipt["steps"]]


def states(receipt: dict[str, Any]) -> list[str]:
    return [step["state"] for step in receipt["steps"]]


async def fences(service: MultiMatrix) -> list[tuple[str, str]]:
    return [(item["device_id"], fence["port_id"]) for item in await service.devices() for fence in item["fences"]]


async def test_preview_pins_upstream_outputs_even_when_the_commands_stay_the_same(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "live")
        item = {**SCENES["live"], "scene_id": "relay", "steps": [{
            "kind": "route", "device_id": LIVE, "source_port_id": "in8", "destination_port_id": "out2",
        }]}
        await save_scenes(service, rig, [item])
        old = await service.preview("relay", "operator")
        assert old["depends_on"] == [port("bk-hall/out8")]
        rig.by_hand(HALL, 8, 7)
        current = await service.preview("relay", "operator")
        assert old["steps"] == current["steps"]
        assert current["depends_on"] == [port("bk-desk/out7"), port("bk-hall/out8")]
        with pytest.raises(SceneRefusedError, match="preview is out of date"):
            await service.run("relay", "operator", "k", old["digest"])
        assert rig.switches == []

        start = await service.run("relay", "operator", "k", current["digest"])
        done = await finished(service, start["run_id"])
        assert outcomes(done) == ["applied"]
        rig.by_hand(HALL, 8, START)
        assert await service.run("relay", "operator", "k", current["digest"]) == done
        with pytest.raises(SceneRefusedError, match="idempotency_conflict"):
            await service.run("relay", "operator", "k", old["digest"])
        assert rig.sent() == [(2, 8)]


async def test_deleting_a_self_reference_preserves_checks_for_other_scenes_and_triggers(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "live")
        loop = {**SCENES["live"], "scene_id": "loop", "steps": [{"kind": "run_scene", "scene_id": "loop"}]}
        saved = await service.save_scene(loop, None)
        other = await service.save_scene({**loop, "scene_id": "other"}, None)
        with pytest.raises(multi_matrix.ConflictError, match="scene other"):
            await service.delete_scene("loop", saved["revision"])
        await service.delete_scene("other", other["revision"])
        trigger = await service.save_trigger({
            "trigger_id": "button", "name": "Button", "scene_id": "loop", "enabled": True, "when": {"kind": "button"},
        }, None, "operator")
        with pytest.raises(multi_matrix.ConflictError, match="trigger button"):
            await service.delete_scene("loop", saved["revision"])
        await service.delete_trigger("button", trigger["revision"])
        await service.delete_scene("loop", saved["revision"])
        assert service.scenes() == [service.scene("live")]
        assert rig.switches == []


# ------------------------------------------------------- one matrix breaks at a send


def lose_login(matrix: Matrix, style: str) -> None:
    matrix.faults.session_expired_style = style
    matrix.expire_sessions()


#: Faults that meet the switch command itself: what the hub says about it, and whether the matrix carried it out.
AT_THE_SEND: dict[str, tuple[Callable[[Matrix], None], str, bool]] = {
    "it closes the connection": (lambda it: it.faults.update({"drop_http": True}), "delivery_unknown", False),
    "it never answers": (lambda it: it.faults.update({"hang_http": True}), "delivery_unknown", False),
    "it answers with an error page": (lambda it: it.faults.update({"http_status": 500}), "delivery_unknown", False),
    "it switches and answers nonsense": (
        lambda it: it.faults.update({"malformed_json": True}), "converged_unattributed", True),
    "it refuses": (lambda it: it.faults.update({"reject_writes": True}), "policy_rejected", False),
    "its login is lost": (lambda it: lose_login(it, "json"), "policy_rejected", False),
    "its login is lost and it shows a page": (lambda it: lose_login(it, "html"), "delivery_unknown", False),
    "its login is lost and it answers 401": (lambda it: lose_login(it, "http401"), "delivery_unknown", False),
}


@pytest.mark.parametrize("fault", AT_THE_SEND)
async def test_a_fault_at_the_send_is_reported_as_it_is_and_nothing_is_sent_again(rig, tmp_path, fault):
    break_it, outcome, landed = AT_THE_SEND[fault]
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other", "live", "desk-pc")
        # The fault begins with the switch, so that no regular reading meets it first.
        rig[DESK].hold = SWITCH
        started = await service.run("hall-other", "operator", "k", None)
        await rig[DESK].waiting.wait()
        rig[DESK].faults.comheads, rig[DESK].faults.http_fault_count = [SWITCH], 1
        break_it(rig[DESK])
        rig[DESK].let_go()
        first = await finished(service, started["run_id"])
        assert outcomes(first) == [outcome, None] and states(first)[1] == "skipped"
        assert rig.switches[0].landed == landed and len(rig.switches) == 1
        assert await fences(service) == ([] if outcome == "policy_rejected" else [(DESK, "out7")])

        rig[DESK].clear_faults()
        await ready(service)
        assert await run(service, "hall-other", "k") == first
        others = [await run(service, "live", "k2")]  # reads every matrix, so that a lost login is noticed at the latest now
        await ready(service)
        others.append(await run(service, "desk-pc", "k3"))
        assert [outcomes(item) for item in others] == [["applied"], ["applied"]]
        rig.agrees_with(first, *others)


@pytest.mark.parametrize("fault", ["drop_http", "hang_http", "malformed_json", "http_status", "login", "reboot", "another unit"])
async def test_a_fault_right_after_the_switch_leaves_it_unknown_and_blocked(rig, tmp_path, fault):
    desk = rig[DESK]

    def break_it(switch: Switch) -> None:
        if fault == "login":
            desk.expire_sessions()
        elif fault == "reboot":
            desk.schedule_reboot(delay=0)
        elif fault == "another unit":
            desk.state.device["mac_address"] = "02:00:00:00:00:99"
            desk.expire_sessions()
        else:
            desk.faults.update({fault: 500 if fault == "http_status" else True, "comheads": [READ]})

    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other", "live")
        rig.after_switch = break_it
        first = await run(service, "hall-other", "k")
        rig.after_switch = lambda switch: None
        # The matrix has switched, but the hub could not see it, so it may not call it done.
        assert rig.switches == [Switch(DESK, 7, 3, True)]
        assert outcomes(first) == ["delivery_unknown", None] and await fences(service) == [(DESK, "out7")]
        other = await run(service, "live", "k2")
        assert outcomes(other) == ["applied"]

        desk.clear_faults()
        desk.state.device["mac_address"] = UNITS[DESK]
        await ready(service)
        with pytest.raises(SceneRefusedError):  # blocked until a person releases it
            await service.run("hall-other", "operator", "k3", None)
        rig.agrees_with(first, other)
    async with hub(tmp_path) as service:
        assert await run(service, "hall-other", "k") == first
        assert await fences(service) == [(DESK, "out7")]
    rig.agrees_with(first, other)


@pytest.mark.parametrize("fault", ["drop_http", "hang_http", "malformed_json", "http_status", "wrong_password", "switched off", "another unit"])
async def test_a_matrix_that_is_already_broken_gets_nothing_and_heals_by_itself(rig, tmp_path, fault):
    desk = rig[DESK]
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc", "live")
        if fault == "switched off":
            await desk._stop_device_listeners()
        elif fault == "another unit":
            desk.state.device["mac_address"] = "02:00:00:00:00:99"
        else:
            desk.faults.update({fault: 500 if fault == "http_status" else True})
        desk.expire_sessions()
        await until(lambda: state(service, DESK) != "ready")
        broken = await run(service, "desk-pc", "k")
        other = await run(service, "live", "k2")
        assert (outcomes(broken), outcomes(other)) == (["unreachable_before_send"], ["applied"])
        assert rig.sent(DESK) == []

        desk.clear_faults()
        desk.state.device["mac_address"] = UNITS[DESK]
        if fault == "switched off":
            await desk._start_device_listeners()
        await ready(service)
        assert rig.sent(DESK) == [], "nothing is sent late"
        healed = await run(service, "desk-pc", "k3")
        assert outcomes(healed) == ["applied"]
        rig.agrees_with(broken, other, healed)


async def test_a_switch_that_lands_long_after_the_hub_gave_up_stays_blocked(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig)
        rig[DESK].hold = SWITCH
        late = await run(service, "hall-pc", "k")
        assert outcomes(late) == ["delivery_unknown", None] and rig.sent() == []
        # Everything that could show the private picture once it lands has to wait for a person.
        runs = [late]
        for number, scene_id in enumerate(("stream", "hall-game", "stream-other")):
            try:
                runs.append(await run(service, scene_id, f"k{number}"))
            except SceneRefusedError:
                pass
        assert rig.sent() == []
        rig[DESK].let_go()
        await until(lambda: rig.shown(DESK, 8) == 1)
        assert await fences(service) == [(DESK, "out8")]
        rig.agrees_with(*runs)


async def test_blocked_output_stays_with_its_physical_matrix(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc")
        rig[DESK].faults.comheads, rig[DESK].faults.http_fault_count = [SWITCH], 1
        rig[DESK].faults.update({"malformed_json": True})
        first = await run(service, "desk-pc", "blocked")
        assert states(first) == ["unknown"]
        assert await fences(service) == [(DESK, "out1")]
        revision = service.setup()["revision"]
        for change in ("swap", "disconnect", "replace"):
            config = setup(rig)
            devices = {row["device_id"]: row for row in config["devices"]}
            a, b = devices[DESK], devices[HALL]
            if change == "swap":
                a["connection"], b["connection"] = b["connection"], a["connection"]
            elif change == "disconnect":
                a["connection"] = None
            else:
                a["connection"]["hardware_address"] = "02:00:00:00:00:FF"
            with pytest.raises(multi_matrix.ConflictError) as blocked:
                await service.save_setup(config, revision, {})
            assert blocked.value.details == {"reason": "blocked", **port("bk-desk/out1")}
            assert service.setup()["revision"] == revision

        config = setup(rig)
        desk = next(row for row in config["devices"] if row["device_id"] == DESK)
        desk["connection"]["host"] = "localhost"
        await service.save_setup(config, revision, {DESK: ("Admin", "test")})
        assert await fences(service) == [(DESK, "out1")]
        assert len(rig.switches) == 1


@pytest.mark.parametrize("then", ["does nothing", "is switched back by somebody"])
async def test_a_yes_without_the_picture_is_not_a_success(rig, tmp_path, then):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other")
        rig.after_switch = lambda switch: rig.by_hand(DESK, 7, START if then == "does nothing" else 4)
        ended = await run(service, "hall-other", "k")
        assert outcomes(ended) == ["delivery_unknown", None]
        assert rig.sent() == [(7, 3)], "somebody else's choice is not overruled"


async def test_routes_that_make_no_sense_are_unknown_and_not_used(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "stream-camera", "stream", "live")
        for number, nonsense in enumerate((0, 9, -1, None, "8", True, 1.0, [1])):
            for output in (7, 8):
                rig[DESK].state.outputs[output - 1].source = nonsense
            with pytest.raises(SceneRefusedError, match="unknown"):  # it could be the private PC
                await service.run("stream-camera", "operator", f"s{number}", None)
            assert outcomes(await run(service, "live", f"k{number}")) == ["applied"]
    assert {switch.command for switch in rig.switches} == {(LIVE, 2, 1)}


# ----------------------------------------------------------- the others go on


@pytest.mark.parametrize("busy", ["answers slowly", "takes long to switch"])
async def test_a_slow_matrix_does_not_slow_down_a_scene_on_another_one(rig, tmp_path, busy):
    patient = SessionTiming(connect=3, read=3, send=3, close=0.5, poll=0.05, first_delay=0.05, longest_delay=0.1)
    async with hub(tmp_path, timing=patient) as service:
        await set_up(service, rig, "desk-pc", "live")
        rig[DESK].hold = READ if busy == "answers slowly" else SWITCH
        if busy == "takes long to switch":
            await service.run("desk-pc", "operator", "k", None)
        await rig[DESK].waiting.wait()
        try:
            async with asyncio.timeout(1.5):  # it takes a tenth of a second alone
                assert outcomes(await run(service, "live", "k2")) == ["applied"]
        finally:
            rig[DESK].let_go()


async def swap_addresses(one: Matrix, other: Matrix, meanwhile: Callable[[], bool] = lambda: True) -> None:
    """Each answers at the other's address, as after a swap of their network settings. Both still know the hub."""
    await one._stop_device_listeners()
    await other._stop_device_listeners()
    await until(meanwhile)
    one.https_port, other.https_port = other.https_port, one.https_port
    await one._start_device_listeners()
    await other._start_device_listeners()


async def test_two_matrices_that_swapped_their_addresses_get_nothing(rig, tmp_path):
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc", "live")
        # It takes long enough that the hub notices two lost connections.
        await swap_addresses(rig[DESK], rig[HALL], lambda: "ready" not in (state(service, DESK), state(service, HALL)))
        await until(lambda: problem(service, DESK) == problem(service, HALL) == "binding not verified")
        ended = [await run(service, "desk-pc", "k"), await run(service, "live", "k2")]
        assert [outcomes(item) for item in ended] == [["unreachable_before_send"], ["applied"]]
        assert rig.sent(DESK) == rig.sent(HALL) == []
        await swap_addresses(rig[DESK], rig[HALL])
        await ready(service)
        ended.append(await run(service, "desk-pc", "k3"))
        assert outcomes(ended[-1]) == ["applied"]
        rig.agrees_with(*ended)


async def test_a_swap_between_two_readings_is_noticed_before_the_next_command(rig, tmp_path):
    """A matrix knows the hub by its IP address, so the other unit takes its commands without a new login."""
    rarely = SessionTiming(connect=3, read=1, send=1, close=0.5, poll=60, first_delay=0.05, longest_delay=0.1)
    async with hub(tmp_path, timing=rarely) as service:
        await set_up(service, rig, "desk-pc")
        await swap_addresses(rig[DESK], rig[HALL])
        ended = await run(service, "desk-pc", "k")
    assert rig.sent(HALL) == [], "the hall matrix got the command for the desk matrix"
    assert outcomes(ended) != ["applied"]


class Relay:
    """Stands at the address of a matrix. Every new network connection goes to the matrix that it leads to then."""

    def __init__(self, target: int) -> None:
        self._target = target
        self._open: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> Relay:
        self._server = await asyncio.start_server(self._connection, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        register_simulator_loopback_port(self.port)
        return self

    async def __aexit__(self, *_: object) -> None:
        unregister_simulator_loopback_port(self.port)
        self._server.close()
        await self.lead_to(self._target)

    async def lead_to(self, target: int) -> None:
        """What a new owner of the address does: the old connections end, and the next one reaches it."""
        self._target = target
        for writer in self._open:
            writer.transport.abort()
        await asyncio.sleep(0.05)  # the hub has noticed that its connection is gone and could open another one

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there, back = await asyncio.open_connection("127.0.0.1", self._target)
        self._open |= {writer, back}

        async def pass_on(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
            sink.close()

        await asyncio.gather(pass_on(reader, back), pass_on(there, writer))


@pytest.mark.parametrize("moment", ["between the check and the command", "only for the reading"])
async def test_the_unit_that_was_checked_is_the_one_that_is_read_and_switched(rig, tmp_path, monkeypatch, moment):
    unit, read = Bk808Transport.unit, Bk808Transport.read
    armed = False
    for output in rig[HALL].state.outputs:
        output.source = 2
    desk, hall = rig[DESK].https_port, rig[HALL].https_port
    async with Relay(desk) as relay, hub(tmp_path) as service:
        with monkeypatch.context() as patch:
            patch.setattr(rig[DESK], "https_port", relay.port)
            await set_up(service, rig, "desk-pc")

        async def unit_then_swap(transport: Bk808Transport) -> str:
            answer = await unit(transport)
            if armed and transport._device_id == DESK:
                await relay.lead_to(hall)
            return answer

        async def swap_and_read(transport: Bk808Transport) -> Any:
            if not armed or transport._device_id != DESK:
                return await read(transport)
            await relay.lead_to(hall)
            try:
                return await read(transport)
            finally:
                await relay.lead_to(desk)

        session = service._sessions.session(DESK)
        before = session.status().observation.routes
        if moment == "only for the reading":
            monkeypatch.setattr(Bk808Transport, "read", swap_and_read)
            armed = True
            await until(lambda: session.status().state != "ready")
            assert session.status().observation.routes == before
        else:
            monkeypatch.setattr(Bk808Transport, "unit", unit_then_swap)

            async def permit() -> str | None:
                return session.status().binding_id

            command = Route(PortRef(DESK, "in1"), PortRef(DESK, "out1"))
            async with session._busy:  # so that no reading comes first
                sending = asyncio.create_task(session.send(command, permit))
                await asyncio.sleep(0)
                armed = True
            assert await sending == "unknown"
        assert rig.sent() == [], "the command went to the matrix that has the address now"


# --------------------------------------------------------------- private pictures


@pytest.mark.parametrize("fault", ["drop_http", "malformed_json", "reject_writes"])
@pytest.mark.parametrize("broken", [DESK, HALL, LIVE])
async def test_no_failure_in_a_scene_opens_a_way_from_the_private_pc_to_the_capture_input(rig, tmp_path, broken, fault):
    async with hub(tmp_path) as service:
        await set_up(service, rig)
        runs = [await run(service, "hall-pc", "k")]  # the private picture waits at the hall matrix
        assert outcomes(runs[0]) == ["applied", "applied"]
        rig[broken].faults.update({fault: True, "comheads": [SWITCH], "http_fault_count": 1})
        for number, scene_id in enumerate(("stream", "hall-pc", "stream-other", "hall-game", "hall-pc", "stream", "stream-camera", "hall-pc")):
            try:
                runs.append(await run(service, scene_id, f"k{number}"))
            except SceneRefusedError:
                pass
            await ready(service)
        assert len(rig.sent(broken)) >= 1
        rig.agrees_with(*runs)


# --------------------------------------------------------------- disk and files


class Records:
    """The hub's two SQLite files, which can become locked by another program or meet a full disk."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._connect = connect = sqlite3.connect
        self._lock: sqlite3.Connection | None = None
        records = self
        #: Used by the stress program, where several faults overlap.
        self.busy = False
        self.full = False

        class Connection(sqlite3.Connection):
            def execute(self, sql: str, *more: Any) -> sqlite3.Cursor:
                if records.full and sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE")):
                    raise sqlite3.OperationalError("database or disk is full")
                return super().execute(sql, *more)

        def connect_here(*args: Any, **more: Any) -> sqlite3.Connection:
            if records._lock:  # nobody gives this lock back, so there is no point in waiting ten seconds for it
                more["timeout"] = 0.05
            return connect(*args, **{**more, "factory": Connection})

        monkeypatch.setattr(sqlite3, "connect", connect_here)

    def lock(self, path: Path) -> None:
        lock = self._connect(path, isolation_level=None, check_same_thread=False)
        lock.execute("BEGIN EXCLUSIVE")
        self._lock = lock

    def heal(self) -> None:
        self.full = False
        if self._lock:
            self._lock.close()
            self._lock = None


@pytest.fixture
def records(monkeypatch):
    made = Records(monkeypatch)
    yield made
    made.heal()


async def test_stress_snapshot_waits_for_a_schedule_due_on_restart(rig, tmp_path, records, monkeypatch):
    from tools.multi_matrix_stress import Stress

    stress = Stress(random.Random(42), rig, tmp_path, records)
    await stress.prepare()
    now = datetime.now(UTC)
    tomorrow = (now + timedelta(days=1)).astimezone(ZoneInfo("America/New_York"))
    stress.offset = tomorrow.replace(hour=12, minute=0, second=1) - now
    # Pause the first automatic check just before it claims the noon scene.
    started, resume = asyncio.Event(), asyncio.Event()
    tick = multi_matrix.TriggerScheduler.tick

    async def paused(scheduler):
        started.set()
        await resume.wait()
        return await tick(scheduler)

    monkeypatch.setattr(multi_matrix.TriggerScheduler, "tick", paused)
    async with stress.monitored_hub() as service:
        await ready(service)
        await until(started.is_set)
        checking = asyncio.create_task(stress.compare(service, restarted=True))
        await asyncio.sleep(0)  # let the comparison try to read the empty journal
        resume.set()
        await checking
        assert rig.sent(DESK) == [(1, 2)]
        assert len(stress.settled) == 1
        await service._scheduler.tick()
        await stress.compare(service, restarted=False)
        assert rig.sent(DESK) == [(1, 2)]


#: The journal call at which the disk breaks: the commands sent by then, and what the restart makes of the steps.
JOURNAL_BREAKS: dict[str, tuple[int, list[str]]] = {
    "begin_attempt": (0, ["cancelled", "cancelled"]),
    "claim_send": (0, ["unknown", "cancelled"]),
    "finish_step": (1, ["unknown", "cancelled"]),
}


@pytest.mark.parametrize("how", ["locked", "full"])
@pytest.mark.parametrize("at", JOURNAL_BREAKS)
async def test_a_journal_that_breaks_during_a_run_stops_it_and_repeats_nothing(rig, tmp_path, records, at, how):
    sent, ended = JOURNAL_BREAKS[at]
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other", "live")
        call = getattr(service._journal, at)

        async def breaks(*args: Any) -> Any:
            if how == "full":
                records.full = True
            elif records._lock is None:
                records.lock(tmp_path / "scene_journal.sqlite3")
            return await call(*args)

        setattr(service._journal, at, breaks)
        started = await service.run("hall-other", "operator", "k", None)
        await until(lambda: started["run_id"] not in service._runner._executor._runs)
        with pytest.raises(SceneJournalError):
            await service.run("live", "operator", "k2", None)
        assert len(rig.switches) == sent

        records.heal()
        setattr(service._journal, at, call)
        still_open = await service.run("hall-other", "operator", "k", None)
        assert still_open["run_id"] == started["run_id"] and not still_open["finished"]
        desk = next(row for row in await service.devices() if row["device_id"] == DESK)
        runs = []
        if at == "begin_attempt":
            assert desk["fences"] == []
            runs.append(await run(service, "hall-other", "k3"))
            assert outcomes(runs[0]) == ["applied", "applied"]
        else:
            assert desk["fences"] == [{
                "port_id": "out7", "run_id": None, "step_id": None, "recovery_required": True,
            }]
            with pytest.raises(multi_matrix.NotFoundError):
                await service.release_fence(PortRef(DESK, "out7"), started["run_id"], "step-1", "operator", "checked")
            with pytest.raises(SceneRefusedError):  # that step may still have an effect
                await service.run("hall-other", "operator", "k3", None)
        sent = len(rig.switches)
    async with hub(tmp_path) as service:
        after = await service.run_state(started["run_id"], "operator")
        assert states(after) == ended
        assert await fences(service) == ([(DESK, "out7")] if "unknown" in ended else [])
        if "unknown" in ended:
            desk = next(row for row in await service.devices() if row["device_id"] == DESK)
            assert desk["fences"] == [{"port_id": "out7", "run_id": started["run_id"], "step_id": "step-1"}]
        await ready(service)
        assert (await run(service, "hall-other", "k"))["run_id"] == started["run_id"]
        assert len(rig.switches) == sent
        rig.agrees_with(after, *runs)


@pytest.mark.parametrize("how", ["locked", "full"])
async def test_a_button_without_a_record_runs_nothing_and_works_again_later(rig, tmp_path, records, how):
    button = {"trigger_id": "desk", "name": "Desk", "scene_id": "desk-pc", "enabled": True, "when": {"kind": "button"}}
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc")
        await service.save_trigger(button, None, "operator")
        if how == "full":
            records.full = True
        else:
            records.lock(tmp_path / "occurrences.sqlite3")
        with pytest.raises(OccurrenceStoreError):
            await press(service, "desk", "e1")
        assert rig.sent() == []
        records.heal()
        assert (await press(service, "desk", "e1"))["state"] == "finished"
        assert (await press(service, "desk", "e1"))["state"] == "finished"
        assert rig.sent() == [(1, 1)]


@pytest.mark.parametrize("what", ["setup", "scene", "trigger"])
async def test_a_change_that_does_not_fit_on_the_disk_changes_nothing(rig, tmp_path, monkeypatch, what):
    button = {"trigger_id": "desk", "name": "Desk", "scene_id": "desk-pc", "enabled": True, "when": {"kind": "button"}}
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc")
        saved = service.setup(), service.scenes(), service._saved.document["triggers"]
        monkeypatch.setattr(multi_matrix, "atomic_write_json", no_space)
        with pytest.raises(OSError, match="No space"):
            if what == "setup":
                await service.save_setup({**saved[0]["setup"], "time_zone": "UTC"}, saved[0]["revision"], {})
            elif what == "scene":
                await service.save_scene({**SCENES["desk-pc"], "name": "New"}, saved[1][0]["revision"])
            else:
                await service.save_trigger(button, None, "operator")
        monkeypatch.undo()
        assert (service.setup(), service.scenes(), service._saved.document["triggers"]) == saved
        assert outcomes(await run(service, "desk-pc", "k")) == ["applied"]
    async with hub(tmp_path) as service:
        assert (service.setup(), service.scenes(), service._saved.document["triggers"]) == saved


def no_space(*args: Any, **more: Any) -> None:
    raise OSError(28, "No space left on device")


async def test_a_new_address_that_could_not_be_saved_keeps_the_login_of_the_old_one(rig, tmp_path, monkeypatch):
    async with hub(tmp_path) as service:
        await service.save_setup(setup(rig), service.setup()["revision"], {DESK: ("Admin", "admin")})
        before = service.setup()
        moved = json.loads(json.dumps(before["setup"]))
        next(item for item in moved["devices"] if item["device_id"] == DESK)["connection"]["port"] = 1
        write = multi_matrix.atomic_write_json
        monkeypatch.setattr(multi_matrix, "atomic_write_json", lambda path, data: (
            no_space() if path.name == "installation.json" else write(path, data)))
        with pytest.raises(OSError, match="No space"):
            await service.save_setup(moved, before["revision"], {DESK: ("Admin", "admin")})
        assert before["logins"] == [DESK] and service.setup() == before


# ------------------------------------------------------------ the hub is killed

#: Where the hub's process is killed, as ``multi_matrix_stress.py --hub`` names it: the commands sent by then and
#: what the two steps have become after the restart. None: the run was never accepted.
KILLED: dict[str, tuple[int, list[str] | None]] = {
    "before accept 1": (0, None),
    "after accept 1": (0, ["cancelled", "cancelled"]),
    "after begin_attempt 1": (0, ["unknown", "cancelled"]),
    "after claim_send 1": (0, ["unknown", "cancelled"]),
    "after send 1": (1, ["unknown", "cancelled"]),
    "within finish_step 1": (1, ["unknown", "cancelled"]),
    "after finish_step 1": (1, ["confirmed", "cancelled"]),
    "after send 2": (2, ["confirmed", "unknown"]),
    "after finish_step 2": (2, ["confirmed", "confirmed"]),
}


def hub_process(folder: Path, scene_id: str, key: str, point: str = "") -> subprocess.Popen[str]:
    """A hub in a process of its own that runs the scene, and stops at that point if there is one."""
    program = Path(__file__).parents[2] / "tools" / "multi_matrix_stress.py"
    # In a virtual environment on Windows, python.exe only starts the real one. Killing it could leave the hub alive.
    python = getattr(sys, "_base_executable", sys.executable) if sys.platform == "win32" else sys.executable
    return subprocess.Popen(
        [python, "-B", str(program), "--hub", str(folder), "--scene", scene_id, "--key", key, "--stop", point],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        env={**os.environ, "__PYVENV_LAUNCHER__": sys.executable} if sys.platform == "win32" else None,
    )


def run_and_kill(folder: Path, scene_id: str, key: str, point: str) -> None:
    with hub_process(folder, scene_id, key, point) as process:
        assert process.stdout is not None
        try:
            assert process.stdout.readline().strip() == point
        finally:
            process.kill()


@pytest.mark.parametrize("point", KILLED)
async def test_a_killed_hub_starts_again_and_repeats_nothing(rig, tmp_path, point):
    sent, ended = KILLED[point]
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other", "live")
    await asyncio.to_thread(run_and_kill, tmp_path, "hall-other", "k", point)
    assert len(rig.switches) == sent
    async with hub(tmp_path) as service:
        blocked = await fences(service)
        await ready(service)
        again = await run(service, "hall-other", "k")
        if ended is None:
            assert outcomes(again) == ["applied", "applied"]
        else:
            assert states(again) == ended and len(rig.switches) == sent
        assert blocked == [(device_id, f"out{output}") for (device_id, output, _), step in zip(
            rig.commands["hall-other"].values(), ended or [], strict=False) if step == "unknown"]
        other = await run(service, "live", "k2")
        assert outcomes(other) == ["applied"]
        rig.agrees_with(again, other)
