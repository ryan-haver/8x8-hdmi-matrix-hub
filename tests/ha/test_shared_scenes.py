"""Shared scenes in Home Assistant: a button for each, and the connection of each matrix."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
import pytest
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hdmi_matrix import api

from .helpers import MAC, MockHub, entity_id, refresh

API = "/api/multi-matrix"
STEP = {"step_id": "step-1", "state": "confirmed", "outcome": "applied", "detail": None}


def answer(data: Any) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None}


def refusal(code: str, error: str) -> dict[str, Any]:
    return {"success": False, "data": None, "error": error, "code": code}


def run(*steps: dict[str, Any], finished: bool = True) -> dict[str, Any]:
    return answer({"run_id": "r1", "scene_id": "2", "finished": finished, "cancel_requested": False,
                   "steps": list(steps)})


def serve(hub: MockHub, scenes: dict[str, str], **states: str) -> None:
    """The hub has these shared scenes, and a matrix in each of these states."""
    hub.multi_matrix = {
        "": (200, answer({"enabled": True, "running": True, "installation_id": "i", "models": []})),
        "/scenes": (200, answer([{"revision": "r", "scene": {"scene_id": key, "name": name}}
                                 for key, name in scenes.items()])),
        "/devices": (200, answer([{"device_id": key, "state": state, "problem": None, "observed_at": None,
                                   "routes": {}, "fences": []} for key, state in states.items()])),
        "/setup": (200, answer({"revision": "r", "logins": [], "setup": {"devices": [
            {"device_id": key, "name": f"{key.title()} matrix"} for key in states]}})),
    }
    hub.register()


def asked(hub: MockHub) -> list[str]:
    return [url.path for method, url, *_ in hub.mock.mock_calls if method.lower() == "get" and url.path.startswith(API)]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "SHARED_SCENE_INTERVAL", 0.01)


@pytest.fixture
def shared_hub(hub: MockHub) -> MockHub:
    serve(hub, {"2": "Movie evening", "work": "Work"}, office="ready", rooms="offline")
    return hub


async def press(hass: HomeAssistant, unique_suffix: str) -> None:
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: entity_id(hass, "button", unique_suffix)},
                                   blocking=True)


async def test_scenes_and_matrices_appear_next_to_the_presets(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    """The shared scene ``2`` and preset 2 are two buttons."""
    scene = hass.states.get(entity_id(hass, "button", "shared_scene_2"))
    preset = hass.states.get(entity_id(hass, "button", "preset_2"))
    assert scene.name == "HDMI Matrix Movie evening" and preset.name == "HDMI Matrix Recall preset 2 (Gaming)"
    assert scene.entity_id != preset.entity_id
    office = hass.states.get(entity_id(hass, "binary_sensor", "shared_matrix_office"))
    assert office.name == "HDMI Matrix Office matrix connection" and office.state == "on"
    assert hass.states.get(entity_id(hass, "binary_sensor", "shared_matrix_rooms")).state == "off"

    shared_hub.set_post(f"{API}/scenes/2/run", run(STEP), status=202)
    await press(hass, "shared_scene_2")
    assert len(shared_hub.posts(f"{API}/scenes/2/run")) == 1 and shared_hub.posts("/api/preset/2") == []


@pytest.mark.parametrize("state", [(404, None), (200, answer({"enabled": False, "running": False}))])
async def test_a_hub_without_them_is_asked_once(
    hass: HomeAssistant, hub: MockHub, config_entry: MockConfigEntry, state: tuple[int, Any], caplog
) -> None:
    hub.multi_matrix = {"": state}
    hub.register()
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, config_entry)
    await refresh(hass, config_entry)
    assert asked(hub) == [API]
    assert not [one for one in er.async_get(hass).entities.values() if "shared" in one.unique_id]
    assert "shared scenes" not in caplog.text


async def test_the_list_follows_the_hub(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    before = entity_id(hass, "button", "shared_scene_2")
    serve(shared_hub, {"2": "Cinema", "new": "New one"}, office="connecting", hall="ready")
    await refresh(hass, setup_integration)
    assert hass.states.get(before).name == "HDMI Matrix Cinema"  # renamed, and still the same entity
    assert hass.states.get(entity_id(hass, "button", "shared_scene_new")).name == "HDMI Matrix New one"
    assert hass.states.get(entity_id(hass, "binary_sensor", "shared_matrix_office")).state == "off"
    known = {one.unique_id for one in er.async_get(hass).entities.values()}
    assert f"{MAC}_shared_scene_work" not in known and f"{MAC}_shared_matrix_rooms" not in known
    assert f"{MAC}_shared_matrix_hall" in known and f"{MAC}_preset_2" in known


async def test_shared_controls_outlive_the_single_matrix_but_not_the_hub(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    scene = entity_id(hass, "button", "shared_scene_2")
    matrix = entity_id(hass, "binary_sensor", "shared_matrix_office")
    preset = entity_id(hass, "button", "preset_2")
    original = shared_hub.responses["/api/status"]
    shared_hub.set_response("/api/status", refusal("offline", "Matrix not connected"), 503)
    await refresh(hass, setup_integration)
    assert hass.states.get(preset).state == "unavailable"
    assert hass.states.get(scene).state != "unavailable"
    assert hass.states.get(matrix).state == "on"
    shared_hub.set_post(f"{API}/scenes/2/run", run(STEP), status=202)
    await press(hass, "shared_scene_2")
    assert len(shared_hub.posts(f"{API}/scenes/2/run")) == 1
    shared_hub.multi_matrix["/devices"] = (503, refusal("storage", "Unavailable"))
    shared_hub.register()
    await refresh(hass, setup_integration)
    assert hass.states.get(scene).state == hass.states.get(matrix).state == "unavailable"
    shared_hub.set_response("/api/status", original)
    await refresh(hass, setup_integration)
    assert hass.states.get(preset).state != "unavailable"


@pytest.mark.parametrize(("method", "error"), [("outputs", RuntimeError), ("inputs", asyncio.CancelledError)])
async def test_shared_availability_does_not_swallow_unexpected_errors(
    shared_hub: MockHub, setup_integration: MockConfigEntry, monkeypatch, method, error,
) -> None:
    shared_hub.set_response("/api/status", refusal("offline", "Matrix not connected"), 503)
    coordinator = setup_integration.runtime_data.coordinator

    async def fail():
        raise error()

    monkeypatch.setattr(coordinator.client, method, fail)
    with pytest.raises(error):
        await coordinator._async_update_data()


async def test_a_failed_read_keeps_the_scenes_and_forgets_the_connection(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    shared_hub.multi_matrix["/devices"] = (503, refusal("storage", "The hub could not read its records"))
    shared_hub.register()
    await refresh(hass, setup_integration)
    assert hass.states.get(entity_id(hass, "button", "shared_scene_2")).state != "unavailable"
    assert hass.states.get(entity_id(hass, "binary_sensor", "shared_matrix_office")).state == "unknown"
    assert hass.states.get(entity_id(hass, "button", "preset_2")).state != "unavailable"


async def test_a_press_waits_for_the_end(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    shared_hub.multi_matrix["/runs/r1"] = (200, run({**STEP, "state": "failed", "outcome": "refused"}))
    shared_hub.set_post(f"{API}/scenes/2/run", run({**STEP, "state": "attempting"}, finished=False), status=202)
    with pytest.raises(HomeAssistantError, match="not done completely.*step-1 failed"):
        await press(hass, "shared_scene_2")
    assert f"{API}/runs/r1" in asked(shared_hub)


@pytest.mark.parametrize(("status", "body", "text", "sent"), [
    (409, refusal("policy_rejected", "this client may not use bk-pc"), "did not start the scene: this client may not", 1),
    (404, refusal("not_found", "there is no such scene"), "did not start the scene: there is no such scene", 1),
    (401, {}, "did not start the scene: the hub wants an API key", 1),
    (202, run(STEP, {**STEP, "state": "unknown"}), "Nobody can tell whether the scene is done", 1),
    (502, None, "Nobody can tell whether the scene is done: the hub did not answer", 3),
])
async def test_each_end_has_its_own_words(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry, status: int, body: Any, text: str,
    sent: int,
) -> None:
    shared_hub.set_post(f"{API}/scenes/2/run", body, status=status)
    with pytest.raises(HomeAssistantError, match=text):
        await press(hass, "shared_scene_2")
    keys = [post["idempotency_key"] for post in shared_hub.posts(f"{API}/scenes/2/run")]
    assert len(keys) == sent and len(set(keys)) == 1


async def test_a_lost_answer_repeats_the_key(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    shared_hub.set_post(f"{API}/scenes/2/run", exc=aiohttp.ServerDisconnectedError())
    pressed = hass.async_create_task(press(hass, "shared_scene_2"))
    async with asyncio.timeout(5):
        while not (lost := shared_hub.posts(f"{API}/scenes/2/run")):
            await asyncio.sleep(0)
    shared_hub.set_post(f"{API}/scenes/2/run", run(STEP), status=202)
    await pressed
    assert shared_hub.posts(f"{API}/scenes/2/run") == lost[:1]
    await press(hass, "shared_scene_2")
    assert shared_hub.posts(f"{API}/scenes/2/run")[1] != lost[0]


async def test_a_slow_scene_does_not_hold_up_a_preset(
    hass: HomeAssistant, shared_hub: MockHub, setup_integration: MockConfigEntry
) -> None:
    shared_hub.multi_matrix["/runs/r1"] = (200, run({**STEP, "state": "attempting"}, finished=False))
    shared_hub.set_post(f"{API}/scenes/2/run", run({**STEP, "state": "attempting"}, finished=False), status=202)
    slow = hass.async_create_task(press(hass, "shared_scene_2"))
    async with asyncio.timeout(5):
        while f"{API}/runs/r1" not in asked(shared_hub):
            await asyncio.sleep(0.01)
        await press(hass, "preset_2")
    assert len(shared_hub.posts("/api/preset/2")) == 1 and not slow.done()
    shared_hub.multi_matrix["/runs/r1"] = (200, run(STEP))
    shared_hub.register()
    await slow
