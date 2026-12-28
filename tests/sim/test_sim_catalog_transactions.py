"""Exercise storage faults through REST and verify the live and restarted catalogs."""

import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from cec_macros import MacroManager
from config import ProfileManager
from dashboard_layout import DashboardLayoutManager
from hub.persistence import migrations
from rest_api import device_settings, utils
from system_shortcuts import SystemShortcutManager

from .conftest import sim_commands, sim_writes

pytestmark = pytest.mark.asyncio


def _reject_write(*args, **kwargs):
    raise OSError("simulated write failure")


async def _request(client, method, path, data=None, status=200):
    response = await client.request(method, path, json=data)
    assert response.status == status, await response.text()
    result = await response.json()
    assert result["success"] is (status < 400)
    return result["data"] if status < 400 else result["error"]


async def test_invalid_then_valid_profile_survives_restart(data_hub, simulator):
    path = data_hub.data_dir / "profiles.json"
    before = path.read_bytes()
    for invalid in ({"input": "3"}, {"input": 3.2}, {"input": True}, {"enabled": "false"}, {"audio_mute": "false"}):
        outputs = {"1": {"input": 2, **invalid}}
        await _request(data_hub, "POST", "/api/profile", {"id": "bad", "name": "Bad", "outputs": outputs}, 400)
        await _request(data_hub, "PUT", "/api/profile/movie_night", {"outputs": outputs}, 400)
    assert path.read_bytes() == before
    assert utils.get_profile_manager().get_profile("bad") is None
    assert sim_writes(simulator) == []

    outputs = {"1": {"input": 2, "enabled": False, "audio_mute": False}}
    await _request(data_hub, "POST", "/api/profile", {"id": "new", "name": "New", "outputs": outputs})
    error = await _request(data_hub, "PUT", "/api/profile/new", {"description": "Unsupported"}, 400)
    assert "description" in error
    restarted = ProfileManager(data_hub.data_dir)
    assert restarted.get_profile("new").to_dict()["outputs"] == outputs
    assert restarted.get_profile("bad") is None
    await _request(data_hub, "POST", "/api/profile/new/recall")
    assert [p["out"] for p in sim_commands(simulator, "tx stream")] == [[1, 0]]
    assert [p["mute"] for p in sim_commands(simulator, "set output audio mute")] == [[1, 0]]


async def test_invalid_later_output_blocks_macro_and_all_sends(data_hub, simulator):
    profile = utils.get_profile_manager().get_profile("movie_night")
    assert profile.power_on_macro
    profile.outputs[2].enabled = "false"
    await _request(data_hub, "POST", "/api/profile/movie_night/recall", status=400)
    assert sim_commands(simulator, "cec command") == []
    assert sim_writes(simulator) == []


def _snapshot(kind, directory=None):
    if kind == "profiles":
        profiles = ProfileManager(directory) if directory else utils.get_profile_manager()
        return [p.to_dict() for p in profiles.get_profiles_map().values()]
    if kind == "cec_macros":
        macros = MacroManager(directory) if directory else utils.get_macro_manager()
        return [macros.get_macro(m["id"]).to_dict() for m in macros.list_macros()]
    if kind == "system_shortcuts":
        shortcuts = SystemShortcutManager(directory) if directory else utils.get_system_shortcut_manager()
        return [s.to_dict() for s in shortcuts.list_shortcuts()]
    dashboard = DashboardLayoutManager(directory) if directory else utils.get_dashboard_layout_manager()
    return dashboard.get_layout().to_dict()


@pytest.mark.parametrize("kind,method,path,data,status", [
    ("profiles", "POST", "/api/profile", {"id": "new", "name": "New", "outputs": {"1": {"input": 4}}}, 200),
    ("profiles", "PUT", "/api/profile/movie_night", {"name": "Updated"}, 200),
    ("profiles", "DELETE", "/api/profile/movie_night", None, 200),
    ("profiles", "POST", "/api/profiles/reorder", {"profiles": [
        {"id": "movie_night", "pin_order": 1}, {"id": "game_day", "pin_order": 0},
    ]}, 200),
    ("cec_macros", "POST", "/api/cec/macro", {"id": "new", "name": "New", "steps": [
        {"command": "POWER_ON", "targets": ["output_1"]},
    ]}, 200),
    ("cec_macros", "PUT", "/api/cec/macro/macro_tv_on", {"name": "Updated"}, 200),
    ("cec_macros", "DELETE", "/api/cec/macro/macro_tv_on", None, 200),
    ("dashboard_layout", "POST", "/api/dashboard/cards", {"type": "preset", "id": "4"}, 201),
    ("dashboard_layout", "DELETE", "/api/dashboard/cards?type=preset&id=2", None, 200),
    ("dashboard_layout", "PUT", "/api/dashboard/layout", {"cards": []}, 200),
    ("system_shortcuts", "POST", "/api/shortcuts", {"name": "New", "type": "power_off_all"}, 201),
    ("system_shortcuts", "DELETE", "/api/shortcuts/user.0f9e8d7c6b5a", None, 200),
    ("system_shortcuts", "PUT", "/api/shortcuts/beep_on", {"label": "Custom"}, 200),
    ("system_shortcuts", "POST", "/api/shortcuts/beep_on/favorite", None, 200),
    ("system_shortcuts", "POST", "/api/shortcuts/user.0f9e8d7c6b5a/dashboard", None, 200),
    ("system_shortcuts", "PUT", "/api/shortcuts/reorder", {"ordered_ids": ["beep_off", "beep_on"]}, 200),
])
async def test_rejected_catalog_edit_then_retry(data_hub, monkeypatch, kind, method, path, data, status):
    file = data_hub.data_dir / f"{kind}.json"
    original = file.read_bytes()
    before = deepcopy(_snapshot(kind))
    runtime = Mock()
    monkeypatch.setattr(utils, "get_runtime", lambda: runtime)
    with monkeypatch.context() as fault:
        fault.setattr(migrations, "atomic_write_json", _reject_write)
        await _request(data_hub, method, path, data, 500)
    assert _snapshot(kind) == before
    assert file.read_bytes() == original
    runtime.notify_catalog_changed.assert_not_called()
    await _request(data_hub, method, path, data, status)
    runtime.notify_catalog_changed.assert_called_once_with()
    assert _snapshot(kind) != before
    assert _snapshot(kind, data_hub.data_dir) == _snapshot(kind)


@pytest.mark.parametrize("kind,other", [("favorite", "dashboard"), ("dashboard", "favorite")])
async def test_rejected_preset_edit_never_reappears(data_hub, monkeypatch, kind, other):
    file = data_hub.data_dir / "device_settings.json"
    original = file.read_bytes()
    path = f"/api/device-settings/{kind}-presets"
    key = f"{kind}_presets"
    before = await _request(data_hub, "GET", path)
    listener = Mock()
    monkeypatch.setattr(device_settings, "_change_listeners", [listener])
    with monkeypatch.context() as fault:
        fault.setattr(migrations, "atomic_write_json", _reject_write)
        await _request(data_hub, "POST", f"{path}/3/toggle", status=500)
        await _request(data_hub, "POST", f"{path}/2/toggle", status=500)
        await _request(data_hub, "PUT", path, {key: [4]}, 500)
    listener.assert_not_called()
    assert await _request(data_hub, "GET", path) == before
    assert file.read_bytes() == original
    await _request(data_hub, "PUT", f"/api/device-settings/{other}-presets", {f"{other}_presets": [8]})
    listener.assert_called_once_with()
    assert json.loads(file.read_bytes())[key] == before[key]
    result = await _request(data_hub, "POST", f"{path}/2/toggle")
    assert 2 not in result[key]
    assert result["favorite" if kind == "favorite" else "dashboard_visible"] is False


@pytest.mark.parametrize("keys", [[], ["missing"], ["beep_on", "missing"], ["builtin.one_to_one", "route_one_to_one"]])
async def test_invalid_shortcut_reorder_is_atomic(data_hub, monkeypatch, keys):
    source = data_hub.data_dir / "system_shortcuts.json"
    original = source.read_bytes()
    before = _snapshot("system_shortcuts")
    runtime = Mock()
    monkeypatch.setattr(utils, "get_runtime", lambda: runtime)
    await _request(data_hub, "PUT", "/api/shortcuts/reorder", {"ordered_ids": keys}, 400)
    assert source.read_bytes() == original
    assert _snapshot("system_shortcuts") == before
    runtime.notify_catalog_changed.assert_not_called()


async def test_numeric_string_pin_order_round_trips_as_integer(data_hub):
    record = {"id": "new", "name": "New", "outputs": {"1": {"input": 2}}, "pin_order": "6"}
    created = await _request(data_hub, "POST", "/api/profile", record)
    assert created["pin_order"] == 6
    edited = await _request(data_hub, "PUT", "/api/profile/movie_night", {"pin_order": "4"})
    assert edited["pin_order"] == 4
    await _request(data_hub, "POST", "/api/profiles/reorder", {"profiles": [{"id": "game_day", "pin_order": "3"}]})
    favorites = (await _request(data_hub, "GET", "/api/profiles/favorites"))["profiles"]
    orders = {p["id"]: p["pin_order"] for p in favorites}
    assert orders["game_day"] == 3 and orders["movie_night"] == 4
    assert all(type(order) is int for order in orders.values())
    source = data_hub.data_dir / "profiles.json"
    saved = json.loads(source.read_bytes())["profiles"]
    assert all(type(p["pin_order"]) is int for p in saved)
    assert ProfileManager(data_hub.data_dir).get_profile("game_day").pin_order == 3


async def test_repeat_import_merges_favorites_without_toggling_existing_entries(data_hub):
    path = "/api/device-settings/favorite-presets"
    assert (await data_hub.put(path, json={"favorite_presets": [2, 3]})).status == 200
    for _ in range(2):
        result = await data_hub.put(path, json={"favorite_presets": [2, 5], "merge": True})
        assert (await result.json())["data"]["favorite_presets"] == [2, 3, 5]
