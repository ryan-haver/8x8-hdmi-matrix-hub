"""Read contracts through registered routes, real OreiMatrix and disposable data.

These reads must expose saved values or device observations, preserve the JSON
envelope, and reject unavailable/invalid data without changing the matrix.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from .conftest import FIXTURE_DATA, sim_writes

pytestmark = pytest.mark.asyncio


async def _get(client, path, status=200):
    response = await client.get(path)
    assert response.status == status, await response.text()
    assert response.content_type == "application/json"
    envelope = await response.json()
    assert set(envelope) == {"success", "data", "error"}
    assert envelope["success"] is (status == 200)
    if status == 200:
        assert envelope["error"] is None
    else:
        assert envelope["data"] is None
        assert isinstance(envelope["error"], str) and envelope["error"]
    return envelope


async def test_profile_cec_preview_leaves_saved_targets_unchanged(data_hub, simulator):
    path = "/api/profile/game_day/cec"
    before = await _get(data_hub, path)
    response = await data_hub.post("/api/scene/game_day/cec/auto-resolve?preview=1")
    assert response.status == 200
    assert (await response.json())["data"]["nav_targets"] == ["input_5"]
    assert await _get(data_hub, path) == before
    assert not sim_writes(simulator)


@pytest.mark.parametrize(("path", "body"), [("admin", {}), ("pair", {}), ("pair", {"action": "features"}), ("session", {}),
                                          ("session", {"action": "poll"})])
async def test_computer_endpoints_fail_closed_without_shared_control(data_hub, simulator, path, body):
    response = await data_hub.post(f"/api/multi-matrix/computers/{path}", json=body)
    assert response.status == 503
    assert (await response.json())["data"] is None
    assert response.headers["Cache-Control"] == "no-store"
    assert not response.cookies
    assert sim_writes(simulator) == []


async def test_setup_lists_retired_ids_after_restart_without_exposing_imported_settings(tmp_path, simulator, aiohttp_client):
    from types import SimpleNamespace

    from hub.persistence.startup import PersistencePaths
    from hub.runtime.multi_matrix import EMPTY_SETUP, MultiMatrix
    from rest_api.app import create_rest_app

    paths = PersistencePaths(tmp_path, tmp_path)
    (tmp_path / "profiles.json").write_text('{"profiles":[{"id":"original-profile"}]}', encoding="utf-8")
    service = MultiMatrix(tmp_path / "multi_matrix", legacy=paths)
    await service.start()
    try:
        device = dict(device_id="desk", name="Desk", model_id="bk-808", ports=[], connection=None)
        saved = await service.save_setup({**EMPTY_SETUP, "devices": [device]}, service.setup()["revision"], {})
        await service.save_setup(EMPTY_SETUP, saved["revision"], {})
    finally:
        await service.stop()
    service = MultiMatrix(tmp_path / "multi_matrix", legacy=paths)
    await service.start()
    try:
        app = create_rest_app(data_dir=tmp_path)
        app["hub_runtime"] = SimpleNamespace(multi_matrix=service)
        client = await aiohttp_client(app)
        data = (await _get(client, "/api/multi-matrix/setup"))["data"]
        assert data["retired_device_ids"] == ["desk"]
        assert "original-profile" not in json.dumps(data)
        assert sim_writes(simulator) == []
    finally:
        await service.stop()


async def test_device_status_identifies_blocks_pending_journal_recovery(tmp_path, monkeypatch):
    from hub.domain.scene_types import PortRef
    from hub.runtime.multi_matrix import EMPTY_SETUP

    from .test_sim_multi_matrix_api import device, hub, one_port

    async with hub(tmp_path) as api:
        unit = device("desk", one_port("out1", "output"), "bk-808")
        await api.service.save_setup({**EMPTY_SETUP, "devices": [unit]}, api.service.setup()["revision"], {})
        monkeypatch.setattr(api.service._runner, "unrecorded_outputs", lambda: frozenset({PortRef("desk", "out1")}))
        [status] = await api("GET", "/devices")
        assert status["fences"] == [
            {"port_id": "out1", "run_id": None, "step_id": None, "recovery_required": True}
        ]


async def test_device_settings_returns_saved_customizations(data_hub, simulator):
    expected = json.loads((FIXTURE_DATA / "device_settings.json").read_text(encoding="utf-8"))
    assert (await _get(data_hub, "/api/device-settings"))["data"] == expected
    assert sim_writes(simulator) == []


async def test_shared_runtime_preset_catalog_after_explicit_ws_refresh(
    matrix_with_telnet, simulator, tmp_path, monkeypatch, aiohttp_client,
):
    """A forced client read expires slots; ordinary reads retain their normal TTL."""
    from types import SimpleNamespace

    import orei_matrix
    import persistence
    import rest_api.utils as utils
    import run
    from hub.runtime.composition import build_runtime
    from rest_api.app import create_rest_app
    from tools.validate.runner import WsObserver

    monkeypatch.setattr(utils, "_runtime", None)
    monkeypatch.setattr(persistence, "get_legacy_data_paths", lambda: [])
    monkeypatch.setattr(orei_matrix, "time", SimpleNamespace(time=lambda: 1000.0))
    monkeypatch.setattr(matrix_with_telnet, "_status_cache_ttl", 3.0)
    env = {
        "DATA_DIR": str(tmp_path / "data"), "UC_CONFIG_HOME": str(tmp_path / "config"),
        "MATRIX_HOST": "127.0.0.1", "MATRIX_PORT": str(simulator.https_port),
        "UC_ENABLED": "false", "FLIC_ENABLED": "false", "HA_DISCOVERY_ENABLED": "false",
    }
    runtime = build_runtime(run.load_settings(env), environ=env,
                            matrix_factory=lambda *_args, **_kwargs: matrix_with_telnet)
    client = await aiohttp_client(create_rest_app(runtime=runtime))
    try:
        assert await runtime.connect()
        catalog = (await _get(client, "/api/presets"))["data"]
        assert catalog["restore_warning"] is None
        warm = catalog["presets"]
        simulator.state.presets[0].routing = [8] * 8
        simulator.state.presets[0].saved = True
        simulator.state.presets[7].saved = False
        # Keep the clock fixed: a slow test must never pass by expiring the TTL.
        assert (await _get(client, "/api/presets"))["data"]["presets"] == warm
        observer = WsObserver(str(client.make_url("/ws")), "127.0.0.1")
        await observer.start()
        try:
            assert not observer.error
            assert await observer.sync()
        finally:
            await observer.stop()
        simulator.log.clear()
        current = (await _get(client, "/api/presets"))["data"]["presets"]
        assert [slot["number"] for slot in current] == list(range(1, 9))
        assert all(slot["routing_source"] == "matrix" for slot in current)
        assert current[0]["routing"] == {str(i): 8 for i in range(1, 9)}
        assert current[0]["routing_source"] == "matrix"
        assert current[7]["routing"] == {}
        reads = [e["command"] for e in simulator.log if e["channel"] == "telnet"]
        assert reads == [f"r preset {i}" for i in range(1, 9)]
        assert (await _get(client, "/api/presets"))["data"]["presets"] == current
        assert [e["command"] for e in simulator.log if e["channel"] == "telnet"] == reads
        assert sim_writes(simulator) == []
    finally:
        await client.close()
        await runtime.stop()


@pytest.mark.parametrize("kind,port,field", [("input", 1, "inputs"), ("output", 8, "outputs")])
async def test_shared_runtime_cec_status_after_explicit_ws_refresh(
    matrix_with_telnet, simulator, tmp_path, monkeypatch, aiohttp_client, kind, port, field,
):
    """Registered status reflects a power command after an explicit WS synchronization."""
    import persistence
    import rest_api.utils as utils
    import run
    from hub.runtime.composition import build_runtime
    from rest_api.app import create_rest_app
    from tools.validate.runner import WsObserver

    monkeypatch.setattr(utils, "_runtime", None)
    monkeypatch.setattr(persistence, "get_legacy_data_paths", lambda: [])
    monkeypatch.delenv("ADMIN_PIN", raising=False)
    monkeypatch.delenv("CONTROL_PIN", raising=False)
    env = {
        "DATA_DIR": str(tmp_path / "data"), "UC_CONFIG_HOME": str(tmp_path / "config"),
        "MATRIX_HOST": "127.0.0.1", "MATRIX_PORT": str(simulator.https_port),
        "UC_ENABLED": "false", "FLIC_ENABLED": "false", "HA_DISCOVERY_ENABLED": "false",
    }
    runtime = build_runtime(run.load_settings(env), environ=env,
                            matrix_factory=lambda *_args, **_kwargs: matrix_with_telnet)
    client = await aiohttp_client(create_rest_app(runtime=runtime))
    try:
        assert await runtime.connect()
        response = await client.post(f"/api/cec/{kind}/{port}/enable", json={"enabled": True})
        assert response.status == 200, await response.text()
        assert (await response.json())["success"] is True
        warm = (await _get(client, "/api/status/cec"))["data"]["cec_config"]
        assert warm[field][port - 1]["cec_enabled"] is True

        # Model an external configuration change that does not send a Telnet push.
        getattr(simulator.state, field)[port - 1].cec_enabled = 0
        assert await matrix_with_telnet.is_cec_enabled(port, kind == "output") is True
        observer = WsObserver(str(client.make_url("/ws")), "127.0.0.1")
        await observer.start()
        try:
            assert not observer.error
            assert await observer.sync()
        finally:
            await observer.stop()
        simulator.log.clear()
        response = await client.post(f"/api/cec/{kind}/{port}/power_on")
        assert response.status == 200, await response.text()
        assert (await response.json())["success"] is True
        assert getattr(simulator.state, field)[port - 1].cec_enabled == 1
        current = (await _get(client, "/api/status/cec"))["data"]["cec_config"]
        assert current[field][port - 1]["cec_enabled"] is True
        simulator.log.clear()
        assert (await _get(client, "/api/status/cec"))["data"]["cec_config"] == current
        assert sim_writes(simulator) == []
    finally:
        await client.close()
        await runtime.stop()


@pytest.mark.parametrize("route,manager_method", [
    ("/api/profiles", "list_profiles"),
    ("/api/profile/movie_night", "get_profile"),
])
async def test_profile_read_exception_is_opaque_and_preserves_saved_data(
    data_hub, simulator, monkeypatch, caplog, route, manager_method,
):
    from rest_api.utils import get_profile_manager

    await _get(data_hub, "/api/profiles")
    before = {path.name: path.read_bytes() for path in data_hub.data_dir.glob("*.json")}
    private = r"synthetic-private-profile C:\private\catalog.json host 10.93.82.71"
    failure = Mock(side_effect=OSError(private))
    monkeypatch.setattr(get_profile_manager(), manager_method, failure)
    with caplog.at_level(logging.ERROR):
        result = await _get(data_hub, route, 500)
    match = re.fullmatch(r"Internal server error \(ref: ([0-9a-f]{8})\)", result["error"])
    assert match is not None
    assert private not in json.dumps(result)
    assert any(f"[{match[1]}]" in record.getMessage() and private in record.getMessage()
               and record.exc_info for record in caplog.records)
    failure.assert_called_once()
    assert {path.name: path.read_bytes() for path in data_hub.data_dir.glob("*.json")} == before
    assert sim_writes(simulator) == []


async def test_registered_preset_exception_keeps_private_diagnostic_and_no_device_write(
    data_hub, matrix, simulator, monkeypatch, caplog,
):
    before = (await _get(data_hub, "/api/status"))["data"]["routing"]
    private = r"synthetic-private-preset C:\private\matrix.cfg host 10.93.82.71"
    recall = AsyncMock(side_effect=RuntimeError(private))
    monkeypatch.setattr(matrix, "recall_preset", recall)
    with caplog.at_level(logging.ERROR):
        response = await data_hub.post("/api/preset/1")
    assert response.status == 500 and response.content_type == "application/json"
    result = await response.json()
    assert set(result) == {"success", "data", "error"}
    assert result["success"] is False and result["data"] is None
    match = re.fullmatch(r"Internal server error \(ref: ([0-9a-f]{8})\)", result["error"])
    assert match is not None
    assert private not in json.dumps(result)
    assert any(f"[{match[1]}]" in record.getMessage() and private in record.getMessage()
               and record.exc_info for record in caplog.records)
    recall.assert_awaited_once_with(1)
    assert (await _get(data_hub, "/api/status"))["data"]["routing"] == before
    assert sim_writes(simulator) == []


async def test_device_settings_private_extensions_survive_edits_without_public_exposure(data_hub, simulator):
    from rest_api import device_settings

    path = data_hub.data_dir / "device_settings.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    private = {"password": "synthetic-private-extension"}
    stored["credentials"] = private
    for kind in ("inputs", "outputs", "presets"):
        stored[kind]["1"]["credentials"] = private
    path.write_text(json.dumps(stored), encoding="utf-8")
    device_settings.init_device_settings(data_hub.data_dir)

    for route in ("/api/device-settings", "/api/device-settings/input/1", "/api/device-settings/output/1"):
        public = await _get(data_hub, route)
        assert "synthetic-private-extension" not in json.dumps(public)
        assert "credentials" not in json.dumps(public)
        assert "schema_version" not in json.dumps(public)
    response = await data_hub.post("/api/device-settings/input/1", json={"name": "Edited display name"})
    assert response.status == 200, await response.text()
    assert (await _get(data_hub, "/api/device-settings/input/1"))["data"]["name"] == "Edited display name"
    device_settings.init_device_settings(data_hub.data_dir)
    assert (await _get(data_hub, "/api/device-settings/input/1"))["data"]["name"] == "Edited display name"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 2 and saved["credentials"] == private
    assert all(saved[kind]["1"]["credentials"] == private for kind in ("inputs", "outputs", "presets"))
    assert sim_writes(simulator) == []


async def test_scene_override_private_extensions_survive_public_edit_and_reload(data_hub, simulator):
    from rest_api.scenes_v2 import set_phase8_scene_manager
    from scene_manager import SceneManager

    async def read_scene(route):
        response = await data_hub.get(route)
        assert response.status == 200 and response.content_type == "application/json"
        envelope = await response.json()
        assert set(envelope) == {"success", "data"} and envelope["success"] is True
        return envelope

    path = data_hub.data_dir / "scenes_v2.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    scene_id = "scene_movienight01"
    scene = next(row for row in stored["scenes"] if row["id"] == scene_id)
    private = {"password": "synthetic-private-scene-extension"}
    scene["credentials"] = private
    scene["overrides"]["movie_night"]["2"]["credentials"] = private
    path.write_text(json.dumps(stored), encoding="utf-8")
    set_phase8_scene_manager(SceneManager(data_dir=data_hub.data_dir))

    for route in ("/api/v2/scenes", f"/api/v2/scenes/{scene_id}"):
        public = await read_scene(route)
        assert "synthetic-private-scene-extension" not in json.dumps(public)
        assert "credentials" not in json.dumps(public)
        assert "passcode_hash" not in json.dumps(public)
    response = await data_hub.put(f"/api/v2/scenes/{scene_id}", json={"name": "Edited scene"})
    assert response.status == 200, await response.text()
    set_phase8_scene_manager(SceneManager(data_dir=data_hub.data_dir))
    public = (await read_scene(f"/api/v2/scenes/{scene_id}"))["data"]["scene"]
    assert public["name"] == "Edited scene"
    assert public["overrides"] == {"movie_night": {"2": {"audio_mute": True}}}
    saved = next(row for row in json.loads(path.read_text(encoding="utf-8"))["scenes"] if row["id"] == scene_id)
    assert saved["credentials"] == private
    assert saved["overrides"]["movie_night"]["2"]["credentials"] == private
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("direction,boundary,wrapped", [("next", 8, 1), ("previous", 1, 8)])
@pytest.mark.parametrize("explicit_true", [False, True])
async def test_cycle_clamp_and_wrap_read_back_exact_operation(
    data_hub, simulator, direction, boundary, wrapped, explicit_true,
):
    response = await data_hub.post("/api/switch", json={"input": boundary, "output": 1})
    assert response.status == 200, await response.text()
    response = await data_hub.post(f"/api/input/{direction}?output=1&cycle=false")
    assert response.status == 200, await response.text()
    result = (await response.json())["data"]
    assert (result["previous_input"], result["current_input"], result["output"]) == (boundary, boundary, 1)
    assert (await _get(data_hub, "/api/status"))["data"]["routing"]["1"] == boundary
    assert simulator.state.outputs[0].source == boundary
    suffix = "&cycle=true" if explicit_true else ""
    response = await data_hub.post(f"/api/input/{direction}?output=1{suffix}")
    assert response.status == 200, await response.text()
    result = (await response.json())["data"]
    assert (result["previous_input"], result["current_input"], result["output"]) == (boundary, wrapped, 1)
    assert (await _get(data_hub, "/api/status"))["data"]["routing"]["1"] == wrapped
    assert simulator.state.outputs[0].source == wrapped


async def test_save_current_reads_fresh_device_state_before_registered_profile_readback(
    data_hub, matrix, simulator,
):
    matrix._status_cache_ttl = 3600
    cached = await matrix.get_output_status()
    simulator.state.outputs[0].source = 8
    simulator.state.outputs[0].stream = 0
    simulator.state.outputs[0].audio_mute = 1
    assert await matrix.get_output_status() == cached
    simulator.log.clear()
    response = await data_hub.post("/api/scene/save-current", json={"id": "fresh_sim_capture"})
    assert response.status == 200, await response.text()
    captured = (await response.json())["data"]
    assert captured["outputs"]["1"]["input"] == 8
    assert captured["outputs"]["1"]["enabled"] is False
    assert captured["outputs"]["1"]["audio_mute"] is True
    public = (await _get(data_hub, "/api/profile/fresh_sim_capture"))["data"]
    assert public["outputs"] == captured["outputs"]
    saved = json.loads((data_hub.data_dir / "profiles.json").read_text(encoding="utf-8"))
    assert next(row for row in saved["profiles"] if row["id"] == "fresh_sim_capture")["outputs"] == public["outputs"]
    commands = {entry["command"] for entry in simulator.log if entry["channel"] == "http"}
    assert {"get output status", "get video status"} <= commands
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("direction", ["next", "previous"])
@pytest.mark.parametrize("spelling", ["yes", "TRUE", ""])
async def test_invalid_cycle_option_is_refused_before_any_write(data_hub, simulator, direction, spelling):
    before = (await _get(data_hub, "/api/status"))["data"]["routing"]
    response = await data_hub.post(f"/api/input/{direction}?output=1&cycle={spelling}")
    assert response.status == 400, await response.text()
    assert (await response.json())["success"] is False
    assert (await _get(data_hub, "/api/status"))["data"]["routing"] == before
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("kind,port", [(kind, port) for kind in ("input", "output") for port in (1, 8)])
async def test_individual_settings_match_saved_port(data_hub, simulator, kind, port):
    saved = json.loads((FIXTURE_DATA / "device_settings.json").read_text(encoding="utf-8"))
    data = (await _get(data_hub, f"/api/device-settings/{kind}/{port}"))["data"]
    assert data == {kind: port, **saved[f"{kind}s"][str(port)]}
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("kind,port", [(kind, port) for kind in ("input", "output") for port in (0, 9, "oops")])
async def test_invalid_settings_ports_are_json_400(data_hub, simulator, kind, port):
    await _get(data_hub, f"/api/device-settings/{kind}/{port}", 400)
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("suffix", ["", "/favorites", "/dashboard", "/builtin.one_to_one", "/route_one_to_one", "/nope"])
async def test_shortcut_read_aliases_have_identical_contracts(data_hub, simulator, suffix):
    status = 404 if suffix == "/nope" else 200
    legacy = await _get(data_hub, f"/api/shortcuts{suffix}", status)
    canonical = await _get(data_hub, f"/api/system-shortcuts{suffix}", status)
    assert legacy == canonical
    if suffix in ("", "/favorites", "/dashboard"):
        shortcuts = legacy["data"]["shortcuts"]
        assert legacy["data"]["count"] == len(shortcuts)
        assert shortcuts  # seeded favorites and dashboard lists are nonempty
        if suffix:
            field = "favorite" if suffix == "/favorites" else "dashboard_visible"
            assert all(sc[field] is True for sc in shortcuts)
    elif status == 200:
        assert legacy["data"]["key"] == "route_one_to_one"
        assert legacy["data"]["id"] == "builtin.one_to_one"
    assert sim_writes(simulator) == []


async def test_enabled_shortcut_filter_excludes_disabled_reboot(data_hub):
    all_items = (await _get(data_hub, "/api/shortcuts"))["data"]["shortcuts"]
    filtered = (await _get(data_hub, "/api/shortcuts?enabled_only=true"))["data"]
    assert any(sc["key"] == "system_reboot" and sc["enabled"] is False for sc in all_items)
    assert filtered["shortcuts"] == [sc for sc in all_items if sc["enabled"]]
    assert filtered["count"] == len(filtered["shortcuts"])


@pytest.mark.parametrize("path,filename,value", [
    ("/api/themes", "themes.json", {
        "presets": [{"id": f"preset-{i}", "name": f"Saved {i}", "primaryH": i * 20, "secondaryH": i * 30}
                    for i in range(1, 5)],
        "activePresetIndex": 2, "cardOpacity": 0.6, "hoverPreference": "secondary",
    }),
    ("/api/ui/preferences", "ui_preferences.json", {
        "pinnedTabs": ["profiles", "matrix"], "tabOrder": ["profiles", "matrix", "dashboard", "inputs", "outputs"],
    }),
])
async def test_preferences_reads_return_saved_values(data_hub, simulator, path, filename, value):
    (data_hub.data_dir / filename).write_text(json.dumps(value))
    assert (await _get(data_hub, path))["data"] == value
    assert sim_writes(simulator) == []


async def test_flic_read_returns_registered_fixture_buttons(data_hub, simulator):
    saved = json.loads((FIXTURE_DATA / "flic_buttons.json").read_text(encoding="utf-8"))
    assert (await _get(data_hub, "/api/integrations/flic/buttons"))["data"] == {"buttons": list(saved.values())}
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("path", ["/api/system/info", "/api/system/storage"])
async def test_runtime_diagnostics_describe_the_actual_data_directory(data_hub, path):
    data = (await _get(data_hub, path))["data"]
    layout = data["storage"] if path.endswith("info") else data
    # SEC-11: the state of the data directory, never its path or its file names.
    assert layout["source"] == "MATRIX_DATA_DIR"
    assert layout["data_dir_exists"] is True
    assert layout["writable"] is True
    assert layout["file_count"] >= len(list(FIXTURE_DATA.glob("*.json")))
    assert not {"data_dir", "config_dir", "matrix_data_dir_env", "data_dir_files"} & set(layout)
    assert str(data_hub.data_dir) not in json.dumps(data)
    if path.endswith("info"):
        assert data["platform"] == os.name
        assert data["python_version"] == ".".join(str(n) for n in sys.version_info[:3])
        assert data["rest_api_version"] == "2.10.0"


async def test_settings_read_tracks_connection_state(data_hub, matrix):
    expected = {"matrix_host": matrix.host, "matrix_port": matrix.port, "connected": True}
    assert (await _get(data_hub, "/api/settings"))["data"] == expected
    await matrix.disconnect()
    assert (await _get(data_hub, "/api/settings"))["data"] == {**expected, "connected": False}


@pytest.mark.parametrize("kind", ["input", "output"])
async def test_cec_catalog_distinguishes_sources_from_displays(data_hub, simulator, kind):
    data = (await _get(data_hub, f"/api/cec/commands/{kind}"))["data"]
    assert data["device_type"] == kind
    assert data["total_commands"] == len(data["commands"])
    categorized = [entry["command"] for entries in data["by_category"].values() for entry in entries]
    assert set(categorized) == set(data["commands"])
    assert len(categorized) == len(set(categorized))
    if kind == "output":
        assert set(data["commands"]) == {"POWER_ON", "POWER_OFF", "MUTE", "VOLUME_UP", "VOLUME_DOWN", "ACTIVE"}
    else:
        assert {"POWER_ON", "POWER_OFF", "UP", "DOWN", "SELECT", "PLAY", "PAUSE"} <= set(data["commands"])
    assert sim_writes(simulator) == []


async def test_invalid_cec_catalog_type_is_json_400(data_hub, simulator):
    await _get(data_hub, "/api/cec/commands/nope", 400)
    assert sim_writes(simulator) == []


async def test_cec_status_matches_all_device_ports(data_hub, simulator):
    data = (await _get(data_hub, "/api/status/cec"))["data"]
    for kind in ("inputs", "outputs"):
        observed = data["cec_config"][kind]
        ports = getattr(simulator.state, kind)
        assert [p["number"] for p in observed] == list(range(1, 9))
        assert [p["cec_enabled"] for p in observed] == [bool(p.cec_enabled) for p in ports]
    assert sim_writes(simulator) == []


async def test_cables_without_telnet_are_unavailable(data_hub, simulator):
    result = await _get(data_hub, "/api/status/cables", 503)
    assert "Telnet" in result["error"]
    assert sim_writes(simulator) == []


async def test_cables_with_telnet_match_device_connections(aiohttp_client, matrix_with_telnet, simulator, tmp_path):
    from rest_api import set_matrix_device
    from rest_api.app import create_rest_app

    assert await matrix_with_telnet.connect()
    assert matrix_with_telnet.telnet_connected
    set_matrix_device(matrix_with_telnet, config_dir=str(tmp_path), data_dir=str(tmp_path))
    client = await aiohttp_client(create_rest_app(data_dir=tmp_path))
    data = (await _get(client, "/api/status/cables"))["data"]
    assert data["telnetAvailable"] is True
    for kind, field in (("inputs", "cable"), ("outputs", "connected")):
        assert [p["number"] for p in data[kind]] == list(range(1, 9))
        assert [p["name"] for p in data[kind]] == [p.name for p in getattr(simulator.state, kind)]
        assert [p["cableConnected"] for p in data[kind]] == [bool(getattr(p, field)) for p in getattr(simulator.state, kind)]
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("path", ["/api/status/cables", "/api/status/cec"])
async def test_device_status_reads_after_disconnect_are_json_503(data_hub, matrix, simulator, path):
    await matrix.disconnect()
    result = await _get(data_hub, path, 503)
    assert result["error"] == "Matrix not connected"
    assert sim_writes(simulator) == []


async def test_offline_route_refusal_reads_back_unchanged_routing(data_hub, matrix, simulator):
    """A refused route while disconnected leaves routing/status unchanged (SW-API-CLIENT-02-C1)."""
    before = (await _get(data_hub, "/api/status"))["data"]["routing"]
    await matrix.disconnect()
    response = await data_hub.post("/api/switch", json={"input": 3, "output": 1})
    assert response.status == 503
    # /api/status answers 503 with the link in ``data`` (VAL-04), unlike the plain 503 reads above.
    offline = await data_hub.get("/api/status")
    assert offline.status == 503
    envelope = await offline.json()
    assert envelope["success"] is False
    assert envelope["error"] == "Matrix not connected"
    assert envelope["data"]["connected"] is False
    assert sim_writes(simulator) == []
    await matrix.connect()
    assert (await _get(data_hub, "/api/status"))["data"]["routing"] == before


@pytest.mark.parametrize("path", ["/kiosk", "/kiosk/"])
async def test_kiosk_aliases_serve_the_shipped_html(data_hub, path):
    response = await data_hub.get(path)
    assert response.status == 200
    assert response.content_type == "text/html"
    expected = Path(__file__).resolve().parents[2] / "web" / "kiosk.html"
    assert await response.read() == expected.read_bytes()


async def test_health_includes_integration_lifecycle_mapping(data_hub, simulator, monkeypatch):
    assert (await _get(data_hub, "/api/health"))["data"]["integrations"] == {}
    states = {"flic": {"running": True, "button_count": 2}}
    monkeypatch.setitem(data_hub.server.app, "integration_health_provider", lambda: states)
    assert (await _get(data_hub, "/api/health"))["data"]["integrations"] == states
    states["flic"]["running"] = False
    assert (await _get(data_hub, "/api/health"))["data"]["integrations"]["flic"]["running"] is False
    assert sim_writes(simulator) == []


async def test_flic_registered_routes_preserve_private_storage_without_phantom_buttons(data_hub, simulator):
    from hub.persistence import CURRENT_SCHEMA_VERSION

    address = "80:e4:da:70:00:01"
    private = {"bdaddr": "metadata-only", "password": "synthetic-private-extension"}
    path = data_hub.data_dir / "flic_buttons.json"
    path.write_text(json.dumps({
        "schema_version": CURRENT_SCHEMA_VERSION, "extension_object": private,
        address: {"bdaddr": address, "name": "Before", "serial": "sim", "credentials": private},
    }), encoding="utf-8")
    public = (await _get(data_hub, "/api/integrations/flic/buttons"))["data"]
    assert public == {"buttons": [{"bdaddr": address, "name": "Before", "serial": "sim"}]}
    response = await data_hub.post("/api/integrations/flic/register", json={"buttons": [
        {"bdaddr": address, "name": "After", "serial": "updated"},
    ]})
    assert response.status == 200, await response.text()
    envelope = await response.json()
    assert envelope == {"success": True, "data": {"count": 1}, "error": None}
    assert (await _get(data_hub, "/api/integrations/flic/buttons"))["data"] == {
        "buttons": [{"bdaddr": address, "name": "After", "serial": "updated"}],
    }
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["extension_object"] == private and saved[address]["credentials"] == private
    assert saved["schema_version"] == CURRENT_SCHEMA_VERSION
    assert sim_writes(simulator) == []


async def test_disabled_flic_routes_leave_core_reads_available(
    data_hub, simulator, monkeypatch, aiohttp_client,
):
    from rest_api.app import create_rest_app

    monkeypatch.setenv("FLIC_ENABLED", "false")
    client = await aiohttp_client(create_rest_app(data_dir=data_hub.data_dir))
    assert (await client.get("/api/integrations/flic/buttons")).status == 404
    assert (await client.post("/api/integrations/flic/register", json={"buttons": []})).status == 404
    assert (await _get(client, "/api/health"))["data"]["status"] == "healthy"
    assert (await _get(client, "/api/status"))["data"]["connected"] is True
    assert sim_writes(simulator) == []


async def test_openapi_spec_and_swagger_docs_reads(data_hub, simulator):
    from hub.openapi import validate_openapi_spec

    spec_resp = await data_hub.get("/api/openapi.json")
    assert spec_resp.status == 200
    assert spec_resp.content_type == "application/json"
    spec = await spec_resp.json()
    assert spec["openapi"] == "3.1.0"
    assert validate_openapi_spec(spec) == []
    assert "/api/openapi.json" in spec["paths"]
    assert "/api/docs" in spec["paths"]
    assert spec["components"]["schemas"]["SceneV2ResponseEnvelope"]["required"] == ["success"]
    settings_data = spec["components"]["schemas"]["SettingsResponseData"]["properties"]
    assert settings_data["matrix_port"]["default"] == 443
    assert spec["paths"]["/api/settings"]["get"]["responses"]["200"]["x-data-schema"] == {
        "$ref": "#/components/schemas/SettingsResponseData"
    }
    matrix_host_data = spec["components"]["schemas"]["MatrixHostUpdateData"]["properties"]
    assert matrix_host_data["applied"]["type"] == "boolean"
    assert matrix_host_data["port"]["default"] == 443
    assert matrix_host_data["telnet_port"]["default"] == 23
    assert spec["paths"]["/api/settings/matrix-host"]["post"]["responses"]["200"]["x-data-schema"] == {
        "$ref": "#/components/schemas/MatrixHostUpdateData"
    }
    recall_data = spec["components"]["schemas"]["RecallResponseData"]["properties"]
    assert recall_data["applied"]["type"] == "array"
    assert recall_data["applied"]["items"] == {"type": "string"}
    for recall_path in ("/api/profile/{profile_id}/recall", "/api/scene/{scene_id}/recall"):
        assert spec["paths"][recall_path]["post"]["responses"]["200"]["x-data-schema"] == {
            "$ref": "#/components/schemas/RecallResponseData"
        }
    for method, scene_path in (
        ("post", "/api/v2/scenes/{scene_id}/execute"),
        ("put", "/api/v2/scenes/{scene_id}/override"),
        ("delete", "/api/v2/scenes/{scene_id}/override"),
        ("delete", "/api/v2/scenes/{scene_id}/steps/{index}"),
    ):
        assert "404" in spec["paths"][scene_path][method]["responses"]
    for direction in ("next", "previous"):
        parameters = spec["paths"][f"/api/input/{direction}"]["post"]["parameters"]
        cycle = next(parameter for parameter in parameters if parameter["name"] == "cycle")
        assert cycle["in"] == "query" and cycle["schema"] == {"type": "boolean", "default": True}

    docs_resp = await data_hub.get("/api/docs")
    assert docs_resp.status == 200
    assert docs_resp.content_type == "text/html"
    html = await docs_resp.text()
    assert "SwaggerUIBundle" in html
    assert "/api/openapi.json" in html
    assert 'id="swagger-ui"' in html
    assert sim_writes(simulator) == []


@pytest.mark.parametrize("corrupt", [False, True])
async def test_info_manifest_fallback_keeps_the_driver_identity(data_hub, simulator, tmp_path, monkeypatch, corrupt):
    import hub
    from rest_api import core

    manifest = tmp_path / "missing-driver.json"
    if corrupt:
        manifest.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(core, "DRIVER_JSON", manifest)
    info = (await _get(data_hub, "/api/info"))["data"]
    assert info["driver_id"] == "hdmi_matrix"
    assert info["driver_name"] == "HDMI Matrix"
    assert info["version"] == hub.__version__
    assert sim_writes(simulator) == []

