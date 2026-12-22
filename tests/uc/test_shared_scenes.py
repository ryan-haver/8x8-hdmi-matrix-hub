"""Shared scenes on the Remote: the real hub with multi-matrix control, and three more simulated matrices."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import aiohttp

from tests.sim.test_sim_multi_matrix_api import CABLES, matrices, routes, scene, setup  # noqa: F401  (matrices is a fixture)

from ._helpers import wait_for

API = "/api/multi-matrix"
#: The list is read every five seconds.
REFRESH = 9


def switched_on(*simulators: Any) -> dict[str, str]:
    """The harness lets a hub under test talk to these local simulators only."""
    ports = [str(port) for simulator in simulators for port in (simulator.https_port, simulator.telnet_port) if port]
    return {"MULTI_MATRIX_ENABLED": "true", "OREI_SIMULATOR_LOOPBACK_PORTS": ",".join(ports)}


@asynccontextmanager
async def api_of(hub: Any):
    async with aiohttp.ClientSession(hub.base_url) as session:
        async def ask(method: str, path: str, body: Any = None) -> Any:
            async with session.request(method, API + path, json=body) as response:
                answer = await response.json()
                assert answer["success"], answer
                return answer["data"]

        yield ask


async def prepare(ask: Any, simulators: Any, *scenes: Any) -> None:
    await ask("PUT", "/setup", {"revision": (await ask("GET", "/setup"))["revision"], "setup": setup(simulators)})
    for item in scenes:
        await ask("PUT", f"/scenes/{item['scene_id']}", {"revision": None, "scene": item})

    async def ready() -> bool:
        return {device["state"] for device in await ask("GET", "/devices")} == {"ready"}

    assert await wait_for(ready, timeout=15), await ask("GET", "/devices")


async def shared(remote: Any) -> dict[str, str]:
    return {entity["entity_id"]: entity["name"]["en"] for entity in await remote.get_available_entities()
            if "shared_" in entity["entity_id"]}


async def test_the_list_follows_the_hub_and_a_press_runs_the_scene(matrices, uc_hub_factory, uc_remote_factory, uc_simulator):  # noqa: F811
    hub = await uc_hub_factory(extra_env=switched_on(uc_simulator, *matrices.values()))
    async with api_of(hub) as ask:
        await prepare(ask, matrices, scene("1", ("pc/out", "monitor/in")), scene("stream", ("pc/out", "capture/in")))
        remote = await uc_remote_factory(url=hub.uc_url)
        assert await shared(remote) == {
            "button.shared_scene_1": "Scene 1", "button.shared_scene_stream": "Scene stream",
            "sensor.shared_matrix_bk-console": "BK-CONSOLE connection", "sensor.shared_matrix_bk-pc": "BK-PC connection",
            "sensor.shared_matrix_bk-rooms": "BK-ROOMS connection"}
        assert (await remote.entity_state("sensor.shared_matrix_bk-pc"))["value"] == "Connected"

        assert (await remote.button_push("button.shared_scene_1"))["code"] == 200
        assert routes(matrices["bk-pc"])[0] == 1
        assert (await remote.button_push("button.shared_scene_stream"))["code"] == 409
        faults = matrices["bk-pc"].faults
        matrices["bk-pc"].state.outputs[0].source = 7
        faults.reject_writes = True

        async def failed() -> bool:  # until the hub has read what somebody did at the matrix
            return (await remote.button_push("button.shared_scene_1"))["code"] == 500

        assert await wait_for(failed, timeout=15)
        faults.reject_writes = False

        # Renamed, deleted and new.
        saved = await ask("GET", "/scenes/1")
        await ask("PUT", "/scenes/1", {"revision": saved["revision"], "scene": {**saved["scene"], "name": "Work"}})
        saved = await ask("GET", "/scenes/stream")
        await ask("DELETE", f"/scenes/stream?revision={saved['revision']}")
        await ask("PUT", "/scenes/new", {"revision": None, "scene": scene("new", ("pc/out", "monitor/in"))})
        assert (await remote.button_push("button.shared_scene_stream"))["code"] == 404

        async def followed() -> bool:
            names = await shared(remote)
            return {key: name for key, name in names.items() if key.startswith("button")} == {
                "button.shared_scene_1": "Work", "button.shared_scene_new": "Scene new"}

        assert await wait_for(followed, timeout=REFRESH)
        assert (await remote.entity_state("button.shared_scene_stream"))["state"] == "UNAVAILABLE"

        since = remote.mark()
        await matrices["bk-pc"].stop()
        await remote.wait_event("entity_change", lambda data: data["entity_id"] == "sensor.shared_matrix_bk-pc"
                                and data["attributes"].get("value") in ("Offline", "Connecting", "Not connected"),
                                since=since, timeout=40)


async def test_shared_scenes_run_while_the_single_matrix_is_away(
    matrices, uc_hub_factory, uc_remote_factory, uc_simulator, sim  # noqa: F811
):
    hub = await uc_hub_factory(extra_env=switched_on(uc_simulator, *matrices.values()))
    async with api_of(hub) as ask:
        wii = scene("wii", ("console-1/out", "room-1/in"))
        wii["steps"][0]["via"] = [f"cable-{CABLES.index(('bk-console/out1', 'bk-rooms/in1'))}"]
        await prepare(ask, matrices, scene("pc", ("pc/out", "monitor/in")), wii)
        remote = await uc_remote_factory(url=hub.uc_url)
        await sim.set_faults({"drop_http": True, "telnet_refuse": True})

        async def away() -> bool:
            return (await remote.entity_state("button.preset_1"))["state"] == "UNAVAILABLE"

        assert await wait_for(away, timeout=20)
        assert (await remote.entity_state("button.shared_scene_pc"))["state"] == "AVAILABLE"
        assert (await remote.button_push("button.shared_scene_pc"))["code"] == 200
        assert routes(matrices["bk-pc"])[0] == 1
        # Also from a page or an activity of the big remote, but nothing that needs the single matrix.
        matrices["bk-pc"].state.outputs[0].source = 7
        both = ["SHARED_SCENE_wii", "SHARED_SCENE_pc"]
        assert (await remote.remote_send_cmd_sequence("remote.orei_matrix", [*both, "PRESET_1"]))["code"] == 503
        assert routes(matrices["bk-pc"])[0] == 7
        assert (await remote.remote_send_cmd_sequence("remote.orei_matrix", both))["code"] == 200
        assert (await remote.remote_send_cmd("remote.orei_matrix", "SHARED_SCENE_pc"))["code"] == 200
        assert routes(matrices["bk-pc"])[0] == 1


async def test_nothing_is_new_while_it_is_off(uc_remote):
    assert len(await uc_remote.get_available_entities()) == 74
    assert await shared(uc_remote) == {}
