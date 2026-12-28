"""The multi-matrix REST API with three simulated matrices behind it: set up, save, preview, run, restart."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hub.runtime.device_sessions import SessionTiming
from hub.runtime.multi_matrix import MultiMatrix
from rest_api.app import create_rest_app
from tools.simulator import Simulator

from .conftest import make_simulator

pytestmark = pytest.mark.mock

API = "/api/multi-matrix"
UNITS = {"bk-console": "02:00:00:00:00:0A", "bk-pc": "02:00:00:00:00:0B", "bk-rooms": "02:00:00:00:00:0D"}
FAST = SessionTiming(connect=5, read=2, send=2, close=1, poll=0.05, first_delay=0.05, longest_delay=0.1)
CABLES = (
    ("pc/out", "bk-pc/in1"), ("bk-console/out8", "bk-pc/in8"), ("bk-pc/out1", "monitor/in"),
    ("bk-pc/out2", "capture/in"),
    *((f"console-{n}/out", f"bk-console/in{n}") for n in (1, 2, 3, 4)),
    *((f"bk-console/out{n}", f"bk-rooms/in{n}") for n in (1, 2, 3, 4)),
    *((f"bk-rooms/out{n}", f"room-{n}/in") for n in (1, 2, 3, 4)),
)


def port(name: str) -> dict[str, str]:
    device_id, port_id = name.split("/")
    return {"device_id": device_id, "port_id": port_id}


def device(device_id: str, ports: list[dict[str, Any]], model: str = "hdmi-device", connection: Any = None) -> dict:
    return {"device_id": device_id, "name": device_id.upper(), "model_id": model, "ports": ports,
            "connection": connection}


def one_port(port_id: str, direction: str) -> list[dict[str, Any]]:
    return [{"port_id": port_id, "name": "HDMI", "direction": direction, "number": 1}]


def setup(matrices: dict[str, Simulator]) -> dict[str, Any]:
    ports = [{"port_id": f"{short}{n}", "name": f"{direction} {n}", "direction": direction, "number": n}
             for short, direction in (("in", "input"), ("out", "output")) for n in range(1, 9)]
    return {
        "time_zone": "America/New_York",
        "devices": [
            *(device(name, one_port("out", "output")) for name in ("pc", *(f"console-{n}" for n in range(1, 5)))),
            *(device(name, one_port("in", "input")) for name in ("monitor", "capture", *(f"room-{n}" for n in range(1, 5)))),
            *(device(name, ports, "bk-808", {"host": "127.0.0.1", "port": simulator.https_port,
                                             "hardware_address": UNITS[name]})
              for name, simulator in matrices.items()),
        ],
        "connections": [{"connection_id": f"cable-{n}", "from": port(start), "to": port(end)}
                        for n, (start, end) in enumerate(CABLES)],
        "policy": {"private_sources": [port("pc/out")], "capture_inputs": [port("capture/in")], "protected_inputs": []},
        "clients": [{"client_id": "tablet", "device_ids": ["bk-rooms"]}],
    }


def scene(scene_id: str, *shows: tuple[str, str]) -> dict[str, Any]:
    return {"scene_id": scene_id, "name": f"Scene {scene_id}", "scope": "global", "device_ids": sorted(UNITS),
            "steps": [{"kind": "show_source", "source": port(start), "destination": port(end), "via": []}
                      for start, end in shows]}


def four_consoles() -> dict[str, Any]:
    made = scene("consoles", *((f"console-{n}/out", f"room-{n}/in") for n in range(1, 5)))
    for number, step in enumerate(made["steps"], 1):
        step["via"] = [f"cable-{CABLES.index((f'bk-console/out{number}', f'bk-rooms/in{number}'))}"]
    return made


class Api:
    def __init__(self, client: TestClient, service: MultiMatrix) -> None:
        self.client = client
        self.service = service

    async def __call__(self, method: str, path: str, body: Any = None, status: int = 200) -> Any:
        response = await self.client.request(method, API + path, json=body)
        answer = await response.json()
        assert response.status == status, answer
        return answer["data"] if response.status < 300 else answer

    async def ready(self) -> None:
        async with asyncio.timeout(10):
            while {item["state"] for item in await self("GET", "/devices")} != {"ready"}:
                await asyncio.sleep(0.02)

    async def finished(self, run_id: str) -> dict[str, Any]:
        async with asyncio.timeout(10):
            while not (run := await self("GET", f"/runs/{run_id}"))["finished"]:
                await asyncio.sleep(0.02)
        return run

    async def run(self, scene_id: str, key: str, **more: Any) -> list[str]:
        started = await self("POST", f"/scenes/{scene_id}/run", {"idempotency_key": key, **more}, 202)
        return [step["outcome"] for step in (await self.finished(started["run_id"]))["steps"]]


async def test_control_listener_failure_releases_device_and_registration(monkeypatch):
    simulator = make_simulator()
    original = web.TCPSite.start

    async def fail_control(site):
        if simulator._registered_loopback_ports:
            raise OSError("control bind failed")
        await original(site)

    with monkeypatch.context() as patch:
        patch.setattr("aiohttp.web.TCPSite.start", fail_control)
        with pytest.raises(OSError, match="control bind failed"):
            await simulator.start()
    assert not simulator._registered_loopback_ports
    assert simulator._telnet_server is simulator._control_runner is simulator._device_runner is None
    async with simulator:  # rebind the same device ports
        assert simulator.control_port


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


@asynccontextmanager
async def hub(path: Path, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> AsyncIterator[Api]:
    service = MultiMatrix(path / "multi_matrix", timing=FAST, clock=clock)
    await service.start()
    app = create_rest_app(data_dir=path)
    app["hub_runtime"] = SimpleNamespace(multi_matrix=service)
    try:
        async with TestClient(TestServer(app)) as client:
            yield Api(client, service)
    finally:
        await service.stop()


async def set_up(api: Api, matrices: dict[str, Simulator], *scenes: dict[str, Any]) -> None:
    before = await api("GET", "/setup")
    await api("PUT", "/setup", {"revision": before["revision"], "setup": setup(matrices)})
    for item in scenes:
        await api("PUT", f"/scenes/{item['scene_id']}", {"revision": None, "scene": item})
    await api.ready()


def routes(simulator: Simulator) -> list[int]:
    return [output.source for output in simulator.state.outputs]


async def test_from_an_empty_hub_to_two_scenes_that_leave_each_other_alone(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, four_consoles(), scene("pc", ("pc/out", "monitor/in")))
        preview = await api("POST", "/scenes/consoles/preview")
        assert len(preview["steps"]) == 8 and len(preview["changes"]) == 8
        assert all(routes(simulator) == [5] * 8 for simulator in matrices.values())
        ended = await asyncio.gather(
            api.run("consoles", "press-1", preview_digest=preview["digest"]), api.run("pc", "press-2")
        )
        assert ended == [["applied"] * 8, ["applied"]]
    assert {name: routes(simulator) for name, simulator in matrices.items()} == {
        "bk-console": [1, 2, 3, 4, 5, 5, 5, 5],
        "bk-pc": [1, 5, 5, 5, 5, 5, 5, 5],
        "bk-rooms": [1, 2, 3, 4, 5, 5, 5, 5],
    }


async def test_a_restart_keeps_everything_and_repeats_nothing(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        first = await api("POST", "/scenes/pc/run", {"idempotency_key": "once"}, 202)
        await api.finished(first["run_id"])
        saved = [await api("GET", "/setup"), await api("GET", "/scenes")]
    matrices["bk-pc"].state.outputs[0].source = 7
    async with hub(tmp_path) as api:
        assert [await api("GET", "/setup"), await api("GET", "/scenes")] == saved
        # Also before the matrices are connected again, when the scene could not be planned.
        again = await api("POST", "/scenes/pc/run", {"idempotency_key": "once"}, 202)
        assert again["run_id"] == first["run_id"] and again["finished"]
        await api.ready()
        assert (await api("POST", "/scenes/pc/run", {"idempotency_key": "once"}, 202))["run_id"] == first["run_id"]
    assert routes(matrices["bk-pc"])[0] == 7


async def test_the_private_pc_is_never_streamed(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("stream", ("pc/out", "capture/in")))
        for path in ("/scenes/stream/preview", "/scenes/stream/run"):
            body = {"idempotency_key": "k"} if path.endswith("run") else None
            assert (await api("POST", path, body, 409))["code"] == "policy_rejected"
    assert routes(matrices["bk-pc"]) == [5] * 8


async def test_later_recorder_input_is_protected_even_after_reload(matrices, tmp_path):
    doc = setup(matrices)
    card = next(d for d in doc["devices"] if d["device_id"] == "capture")
    card["model_id"] = "hdmi-capture"
    card["ports"].append({"port_id": "in2", "name": "HDMI 2", "direction": "input", "number": 2})
    doc["connections"].append({"connection_id": "new-port", "from": port("bk-pc/out3"), "to": port("capture/in2")})
    async with hub(tmp_path) as api:
        await api.service.save_setup(doc, api.service.setup()["revision"], {})
        await api.ready()
        await api.service.save_scene(scene("second", ("pc/out", "capture/in2")), None)
        direct = scene("direct")
        direct["steps"] = [{"kind": "route", "device_id": "bk-pc", "source_port_id": "in1",
                            "destination_port_id": "out3"}]
        await api.service.save_scene(direct, None)
    clock = [datetime(2026, 6, 15, 10, 59, 50, tzinfo=UTC)]
    async with hub(tmp_path, lambda: clock[0]) as api:
        await api.ready()
        for action in ("preview", "run"):
            body = {"idempotency_key": "k"} if action == "run" else None
            result = await api("POST", f"/scenes/second/{action}", body, 409)
            assert result["code"] == "policy_rejected"
        button = {"trigger_id": "b", "name": "B", "scene_id": "second", "enabled": True, "when": {"kind": "button"}}
        await api("PUT", "/triggers/b", {"revision": None, "trigger": button})
        event = await api("POST", "/triggers/b/press", {"event_id": "e1"})
        assert "policy_rejected" in str(event)
        refusal = await api("POST", "/scenes/direct/run", {"idempotency_key": "direct"}, 409)
        assert refusal["code"] == "policy_rejected"
        when = {"kind": "weekly", "days": [0], "time": "07:00"}
        timer = {**button, "trigger_id": "timed", "when": when}
        await api("PUT", "/triggers/timed", {"revision": None, "trigger": timer})
        clock[0] += timedelta(seconds=15)
        await api.service._scheduler.tick()
        await api.service._scheduler.wait_for_runs()
        [occurrence] = await api("GET", "/triggers/timed/history")
        assert "policy_rejected" in str(occurrence)
    assert routes(matrices["bk-pc"]) == [5] * 8


async def test_a_changed_cable_makes_the_preview_invalid(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        preview = await api("POST", "/scenes/pc/preview")
        changed = await api("GET", "/setup")
        cable = next(item for item in changed["setup"]["connections"] if item["to"] == port("monitor/in"))
        cable["from"] = port("bk-pc/out3")
        await api("PUT", "/setup", {"revision": changed["revision"], "setup": changed["setup"]})
        old = {"idempotency_key": "k", "preview_digest": preview["digest"]}
        assert "out of date" in (await api("POST", "/scenes/pc/run", old, 409))["error"]
        assert routes(matrices["bk-pc"]) == [5] * 8
        assert await api.run("pc", "k2") == ["applied"]
    assert routes(matrices["bk-pc"]) == [5, 5, 1, 5, 5, 5, 5, 5]


async def protect_the_screens(api: Api, status: int = 200) -> Any:
    saved = await api("GET", "/setup")
    saved["setup"]["policy"]["protected_inputs"] = [port("monitor/in"), port("room-1/in")]
    return await api("PUT", "/setup", {"revision": saved["revision"], "setup": saved["setup"]}, status)


async def test_a_new_rule_counts_only_after_the_last_old_command_has_landed(matrices, tmp_path):
    twice = scene("twice", ("pc/out", "monitor/in"))
    twice["steps"] += [{"kind": "wait", "milliseconds": 300}, *scene("x", ("console-1/out", "room-1/in"))["steps"]]
    twice["steps"][2]["via"] = [f"cable-{CABLES.index(('bk-console/out1', 'bk-rooms/in1'))}"]
    async with hub(tmp_path) as api:
        await set_up(api, matrices, twice)
        matrices["bk-pc"].faults.update({"latency_ms": 300})
        run = await api("POST", "/scenes/twice/run", {"idempotency_key": "k"}, 202)
        async with asyncio.timeout(10):
            while (await api("GET", f"/runs/{run['run_id']}"))["steps"][0]["state"] != "attempting":
                await asyncio.sleep(0.01)
        assert routes(matrices["bk-pc"])[0] == 5
        await protect_the_screens(api)
        assert (await api("GET", f"/runs/{run['run_id']}"))["steps"][0]["state"] == "confirmed"
        assert routes(matrices["bk-pc"])[0] == 1
        ended = await api.finished(run["run_id"])
        assert "confirmed" not in [step["state"] for step in ended["steps"][2:]]
    assert routes(matrices["bk-pc"])[0] == 1 and routes(matrices["bk-rooms"]) == [5] * 8


async def test_no_new_rule_while_an_old_command_may_still_arrive(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        matrices["bk-pc"].faults.update({"hang_http": True, "comheads": ["video switch"]})
        assert await api.run("pc", "k") == ["delivery_unknown"]
        matrices["bk-pc"].faults.update({"hang_http": False, "comheads": None})
        assert (await protect_the_screens(api, 409))["details"] == {"reason": "blocked", **port("bk-pc/out1")}
        renamed = await api("GET", "/setup")
        renamed["setup"]["devices"][0]["name"] = "Office PC"
        await api("PUT", "/setup", {"revision": renamed["revision"], "setup": renamed["setup"]})
        [fence] = next(item for item in await api("GET", "/devices") if item["device_id"] == "bk-pc")["fences"]
        await api("POST", "/devices/bk-pc/release", {**fence, "reason": "power cycled", "command_cannot_arrive": True})
        await protect_the_screens(api)


async def test_a_button_runs_a_scene_once_and_keeps_its_history(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        button = {"trigger_id": "desk", "name": "Desk", "scene_id": "pc", "enabled": True, "when": {"kind": "button"}}
        saved = await api("PUT", "/triggers/desk", {"revision": None, "trigger": button})
        assert saved["trigger"] == button and saved["next_run_at"] is None
        ended = await api("POST", "/triggers/desk/press", {"event_id": "e1"})
        assert ended["state"] == "finished" and ended["run"]["steps"][0]["outcome"] == "applied"
        matrices["bk-pc"].state.outputs[0].source = 7
        assert await api("POST", "/triggers/desk/press", {"event_id": "e1"}) == ended
        assert routes(matrices["bk-pc"])[0] == 7
        assert await api("GET", "/triggers/desk/history") == [ended]
        assert "desk starts it" in (await api("DELETE", f"/scenes/pc?revision={(await api('GET', '/scenes/pc'))['revision']}", None, 409))["error"]


@pytest.mark.parametrize("waits_for", ["its turn", "its second step"])
async def test_a_limit_that_is_saved_while_a_pressed_scene_waits_still_counts(matrices, tmp_path, waits_for):
    def rooms(scene_id: str, *steps: tuple[int, int] | int) -> dict[str, Any]:
        """A scene of routes (input, output) and of waits in milliseconds, on the one matrix that the tablet may use."""
        made = [{"kind": "wait", "milliseconds": step} if isinstance(step, int) else
                {"kind": "route", "device_id": "bk-rooms", "source_port_id": f"in{step[0]}",
                 "destination_port_id": f"out{step[1]}"} for step in steps]
        return {**scene(scene_id), "scope": "local", "device_ids": ["bk-rooms"], "steps": made}

    async def step_ends(run_id: str) -> None:
        async with asyncio.timeout(10):
            while (await api("GET", f"/runs/{run_id}"))["steps"][0]["state"] != "confirmed":
                await asyncio.sleep(0.01)

    first_waits = waits_for == "its turn"
    async with hub(tmp_path) as api:
        await set_up(api, matrices, rooms("before", (3, 2), 60_000, (4, 1)), rooms("own", (1, 1)),
                     rooms("two", (1, 3), 1_000, (2, 4)))
        button = {"trigger_id": "b", "name": "B", "scene_id": "own" if first_waits else "two", "enabled": True,
                  "when": {"kind": "button"}}
        await api("PUT", "/triggers/b", {"revision": None, "trigger": button})
        accepted: list[str] = []
        accept = api.service._journal.accept

        async def note(*request: Any) -> Any:
            receipt, new = await accept(*request)
            accepted.append(receipt.run_id)
            return receipt, new

        api.service._journal.accept = note
        if first_waits:
            before = await api("POST", "/scenes/before/run", {"idempotency_key": "k"}, 202)
            await step_ends(before["run_id"])
        pressed = asyncio.create_task(api.service.press("b", "e", "tablet"))
        async with asyncio.timeout(10):
            while len(accepted) < 1 + first_waits:
                await asyncio.sleep(0.01)
        if not first_waits:
            await step_ends(accepted[0])
        saved = await api("GET", "/setup")
        saved["setup"]["clients"][0]["device_ids"] = []
        await api("PUT", "/setup", {"revision": saved["revision"], "setup": saved["setup"]})
        if first_waits:
            await api("POST", f"/runs/{before['run_id']}/cancel")
        ended = await pressed
        assert ended["run"]["steps"][-1]["outcome"] == "policy_rejected"
    assert routes(matrices["bk-rooms"]) == ([5, 3, 5, 5] if first_waits else [5, 5, 1, 5]) + [5] * 4


async def test_a_pressed_scene_is_refused_whole_when_one_of_its_matrices_is_not_allowed_any_more(matrices, tmp_path):
    def route(device_id: str) -> dict[str, Any]:
        return {"kind": "route", "device_id": device_id, "source_port_id": "in1", "destination_port_id": "out4"}

    async with hub(tmp_path) as api:
        await set_up(api, matrices, {**scene("both"), "device_ids": ["bk-pc", "bk-rooms"],
                                     "steps": [route("bk-rooms"), route("bk-pc")]})
        button = {"trigger_id": "b", "name": "B", "scene_id": "both", "enabled": True, "when": {"kind": "button"}}
        await api("PUT", "/triggers/b", {"revision": None, "trigger": button})

        async def limit(*device_ids: str) -> None:
            saved = await api("GET", "/setup")
            saved["setup"]["clients"][0]["device_ids"] = list(device_ids)
            await api("PUT", "/setup", {"revision": saved["revision"], "setup": saved["setup"]})

        await limit("bk-pc", "bk-rooms")
        accept = api.service._journal.accept

        async def then_limit(*request: Any) -> Any:
            accepted = await accept(*request)
            await limit("bk-rooms")
            return accepted

        api.service._journal.accept = then_limit
        ended = await api.service.press("b", "e", "tablet")
        assert [step["outcome"] for step in ended["run"]["steps"]] == ["policy_rejected"] * 2
    assert routes(matrices["bk-rooms"]) == routes(matrices["bk-pc"]) == [5] * 8


async def test_a_new_address_connects_again_without_touching_the_others(matrices, tmp_path):
    async with hub(tmp_path) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        saved = await api("GET", "/setup")
        pc = next(item for item in saved["setup"]["devices"] if item["device_id"] == "bk-pc")
        pc["connection"]["port"] = matrices["bk-rooms"].https_port  # another matrix answers there
        await api("PUT", "/setup", {"revision": saved["revision"], "setup": saved["setup"]})
        states = {item["device_id"]: item["state"] for item in await api("GET", "/devices")}
        assert states["bk-console"] == states["bk-rooms"] == "ready" and states["bk-pc"] != "ready"
        await asyncio.sleep(0.5)
        assert await api.run("pc", "k") == ["unreachable_before_send"]
    assert all(routes(simulator) == [5] * 8 for simulator in matrices.values())


async def test_identify_says_which_matrix_answers(matrices, tmp_path):
    async with hub(tmp_path) as api:
        address = {"host": "127.0.0.1", "port": matrices["bk-pc"].https_port}
        found = await api("POST", "/devices/identify", address)
        assert found["found"] and found["hardware_address"] == UNITS["bk-pc"] and found["model_id"] == "bk-808"
        wrong = await api("POST", "/devices/identify", {**address, "user": "Admin", "password": "wrong"})
        assert wrong == {"found": False, "problem": "auth"}
        assert (await api("GET", "/setup"))["setup"]["devices"] == []


async def test_the_end_of_the_hub_waits_for_a_begun_step_and_leaves_no_block(matrices, tmp_path):
    slow = scene("slow", ("pc/out", "monitor/in"))
    slow["steps"] += [{"kind": "wait", "milliseconds": 60_000}, *scene("x", ("console-1/out", "room-1/in"))["steps"]]
    slow["steps"][2]["via"] = [f"cable-{CABLES.index(('bk-console/out1', 'bk-rooms/in1'))}"]
    async with hub(tmp_path) as api:
        await set_up(api, matrices, slow)
        run = await api("POST", "/scenes/slow/run", {"idempotency_key": "k"}, 202)
        while routes(matrices["bk-pc"])[0] != 1:
            await asyncio.sleep(0.01)
    async with hub(tmp_path) as api:
        ended = await api("GET", f"/runs/{run['run_id']}")
        assert ended["finished"] and ended["cancel_requested"]
        assert [step["state"] for step in ended["steps"]] == ["confirmed", "cancelled", "cancelled", "cancelled"]
        assert [item["fences"] for item in await api("GET", "/devices")] == [[], [], []]


async def test_a_schedule_runs_at_its_time_once_and_not_after_a_long_break(matrices, tmp_path):
    clock = [datetime(2026, 6, 15, 10, 59, 50, tzinfo=UTC)]  # a Monday, 06:59:50 in New York
    async with hub(tmp_path, lambda: clock[0]) as api:
        await set_up(api, matrices, scene("pc", ("pc/out", "monitor/in")))
        weekly = {"kind": "weekly", "days": [0, 1], "time": "07:00"}
        trigger = {"trigger_id": "morning", "name": "Morning", "scene_id": "pc", "enabled": True, "when": weekly}
        saved = await api("PUT", "/triggers/morning", {"revision": None, "trigger": trigger})
        assert saved["next_run_at"] == "2026-06-15T11:00:00+00:00"
        clock[0] += timedelta(seconds=15)
        for _ in range(2):
            await api.service._scheduler.tick()
            await api.service._scheduler.wait_for_runs()
        ended = await api("GET", "/triggers/morning/history")
        assert [item["state"] for item in ended] == ["finished"] and routes(matrices["bk-pc"])[0] == 1
    matrices["bk-pc"].state.outputs[0].source = 7
    clock[0] += timedelta(days=1, minutes=10)
    async with hub(tmp_path, lambda: clock[0]) as api:
        await api.ready()
        await api.service._scheduler.tick()
        await api.service._scheduler.wait_for_runs()
        assert [item["state"] for item in await api("GET", "/triggers/morning/history")] == ["missed", "finished"]
    assert routes(matrices["bk-pc"])[0] == 7
