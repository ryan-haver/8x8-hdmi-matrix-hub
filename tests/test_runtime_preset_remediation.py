"""Faults below the shared runtime facade must not turn into successful REST writes."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from hub.runtime.config import MatrixAddress
from rest_api import device_settings
from rest_api.app import create_rest_app
from tests import test_runtime_composition_r1 as composition
from tests import test_runtime_preset_cache_r1e as shared
from tests.sim.conftest import sim_writes

preset_stack = shared.preset_stack
runtime_builder = composition.runtime_builder

_SAVE = "/api/preset/6/save"
_CUSTOM = {"routing": {"1": 8}}


@pytest.mark.parametrize("selectors", [None, [], [2] * 7, [True] * 8, [0] * 8, [9] * 8, ["2"] * 8])
async def test_failed_fresh_read_refuses_before_any_write(preset_stack, monkeypatch, selectors):
    stack = preset_stack
    assert (await stack.runtime.matrix.get_status())["routing"][0] == 2
    stack.sim.state.outputs[0].source = 5
    reply = None if selectors is None else {"allsource": selectors}
    monkeypatch.setattr(stack.runtime.service.client, "get_video_status", AsyncMock(return_value=reply))
    stack.sim.log.clear()
    response = await stack.client.post(_SAVE, json=_CUSTOM)
    assert response.status == 503
    assert sim_writes(stack.sim) == []
    assert stack.sim.state.outputs[0].source == 5


@pytest.mark.parametrize("video", [{"power": 1}, {"allsource": None}, {"allsource": "12345678"},
                                   {"allsource": [2] * 10}])
async def test_partial_video_reply_cannot_certify_cached_routes(preset_stack, monkeypatch, video):
    stack = preset_stack
    assert (await stack.runtime.matrix.get_status())["routing"][0] == 2
    stack.sim.state.outputs[0].source = 5
    monkeypatch.setattr(stack.runtime.service.client, "get_video_status", AsyncMock(return_value=video))
    stack.sim.log.clear()
    assert (await stack.client.post(_SAVE, json=_CUSTOM)).status == 503
    assert not sim_writes(stack.sim)
    assert stack.sim.state.outputs[0].source == 5


async def test_restore_hold_tracks_which_selectors_are_still_wrong(preset_stack, monkeypatch):
    stack = preset_stack
    matrix = stack.runtime.service.client
    switch = matrix.switch_input
    prior = stack.sim.state.outputs[1].source

    async def fail_first_restore(source, output):
        if output == 1 and source == 2:
            return False
        return await switch(source, output)

    monkeypatch.setattr(matrix, "switch_input", fail_first_restore)
    res = await stack.client.post(_SAVE, json={"routing": {"1": 8, "2": 7}})
    assert (await res.json())["data"]["failed_restore"] == [1]
    stack.sim.state.outputs[0].source = 2
    stack.sim.state.outputs[1].source = 1 if prior != 1 else 2
    stack.sim.log.clear()
    blocked = await stack.client.post(_SAVE, json={})
    assert blocked.status == 409
    assert (await blocked.json())["data"]["failed_restore"] == [2]
    catalog = await (await stack.client.get("/api/presets")).json()
    assert catalog["data"]["restore_warning"]["failed_restore"] == [2]
    assert not sim_writes(stack.sim)


@pytest.mark.parametrize("fault", ["rejected", "missing", "mismatch"])
async def test_restore_warning_and_verification_never_repeat_save(preset_stack, monkeypatch, fault):
    stack = preset_stack
    matrix = stack.runtime.service.client
    switch, video = matrix.switch_input, matrix.get_video_status
    restoring = False

    async def switch_fault(source, output):
        nonlocal restoring
        if output == 1 and source == 2:
            restoring = True
            if fault == "rejected":
                return False
            if fault == "mismatch":
                return True  # Acknowledged but the output did not change.
        return await switch(source, output)

    async def read_fault():
        if restoring and fault == "missing":
            return None
        return await video()

    monkeypatch.setattr(matrix, "switch_input", switch_fault)
    monkeypatch.setattr(matrix, "get_video_status", read_fault)
    response = await stack.client.post(_SAVE, json=_CUSTOM)
    result = await response.json()
    assert response.status == 500 and result["success"] is False
    data = result["data"]
    assert data["saved"] is True and data["restored"] is False
    assert data["failed_restore"] == [1] and data["expected"] == {"1": 2}
    assert data["reconciliation_required"] is True
    assert stack.sim.state.presets[5].routing[0] == 8

    # A new REST app with the same data directory must retain the hold.
    create_rest_app(runtime=stack.runtime)
    catalog = await (await stack.client.get("/api/presets")).json()
    assert catalog["data"]["restore_warning"]["failed_restore"] == [1]
    for body in (_CUSTOM, {}):
        blocked = await stack.client.post(_SAVE, json=body)
        assert blocked.status == 409
        assert (await blocked.json())["data"]["reconciliation_required"] is True

    monkeypatch.setattr(matrix, "get_video_status", video)
    stack.sim.state.outputs[0].source = 2
    verified = await stack.client.post(_SAVE, json=_CUSTOM)
    assert verified.status == 409
    assert (await verified.json())["data"]["reconciliation_required"] is False
    assert len(sim_writes(stack.sim, "preset save")) == 1
    assert (await (await stack.client.get("/api/presets")).json())["data"]["restore_warning"] is None


@pytest.mark.parametrize("readable", [True, False])
async def test_current_save_fallback_only_uses_the_saved_slot(preset_stack, monkeypatch, readable):
    stack = preset_stack
    matrix = stack.runtime.service.client
    assert (await stack.runtime.matrix.get_status())["routing"][0] == 2
    assert (await stack.client.post(_SAVE, json={})).status == 200
    stack.sim.state.outputs[0].source = 5
    if not readable:
        monkeypatch.setattr(matrix, "get_preset_info", AsyncMock(return_value=None))
    result = await stack.client.post(_SAVE, json={})
    assert result.status == 200
    assert (await result.json())["data"]["slot_verified"] is readable
    assert stack.sim.state.presets[5].routing[0] == 5
    await matrix._dispose_telnet()
    row = (await shared._catalog(stack))[5]
    assert row["routing_source"] == "saved"
    assert row["routing"].get("1") == (5 if readable else None)


@pytest.mark.parametrize("body", [{}, _CUSTOM])
async def test_empty_slot_after_save_cannot_pass(preset_stack, monkeypatch, body):
    stack = preset_stack
    empty = {"preset": 6, "saved": False, "routing": {}}
    monkeypatch.setattr(stack.runtime.service.client, "get_preset_info", AsyncMock(return_value=empty))
    stack.sim.log.clear()
    response = await stack.client.post(_SAVE, json=body)
    result = await response.json()
    assert response.status == 500 and result["success"] is False and result["data"]["saved"] is False
    assert len(sim_writes(stack.sim, "preset save")) == 1
    assert stack.sim.state.outputs[0].source == 2


@pytest.mark.parametrize("kind", ["input", "output"])
def test_failed_offline_label_edit_is_invisible(monkeypatch, kind):
    from rest_api import utils

    labels = {1: "Original"}
    monkeypatch.setattr(utils, "_runtime", None)
    monkeypatch.setattr(utils, "_config_file", None)
    monkeypatch.setattr(utils, f"_{kind}_names", labels)
    assert not utils._save_names_to_config(kind, 1, "Rejected", hardware_updated=False)
    assert labels == {1: "Original"}


async def test_failed_invalidation_prevents_overwriting_a_slot(preset_stack, monkeypatch):
    stack = preset_stack
    assert (await stack.client.post(_SAVE, json={})).status == 200
    stack.sim.state.outputs[0].source = 5
    stack.sim.log.clear()
    monkeypatch.setattr(device_settings, "_save_settings", lambda: False)
    assert (await stack.client.post(_SAVE, json={})).status == 500
    assert not sim_writes(stack.sim)
    assert stack.sim.state.presets[5].routing[0] == 2


@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_readback_cannot_revive_old_fallback(preset_stack, monkeypatch, cancel):
    from types import SimpleNamespace

    from rest_api.control import handle_preset_save

    stack = preset_stack
    assert (await stack.client.post(_SAVE, json={})).status == 200
    assert device_settings.get_preset_setting(6)["routing"]["1"] == 2
    stack.sim.state.outputs[0].source = 5
    matrix = stack.runtime.service.client
    read = matrix.get_preset_info

    async def interrupted(slot):
        if cancel:
            raise asyncio.CancelledError
        monkeypatch.setattr(device_settings, "_save_settings", lambda: False)
        return await read(slot)

    monkeypatch.setattr(matrix, "get_preset_info", interrupted)
    request = SimpleNamespace(match_info={"preset": "6"}, can_read_body=True, json=AsyncMock(return_value={}))
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await handle_preset_save(request)
    else:
        response = await handle_preset_save(request)
        assert json.loads(response.text)["data"]["fallback_persisted"] is False
    assert stack.sim.state.presets[5].routing[0] == 5
    device_settings._load_settings()
    assert not device_settings.get_preset_setting(6)["routing"]


@pytest.mark.parametrize("reply", [None, {}, {"model": "BK-808", "version": ""}, "drop"])
async def test_probe_requires_valid_reply_and_live_link(preset_stack, monkeypatch, reply):
    matrix = preset_stack.runtime.service.client

    async def probe():
        if reply == "drop":
            matrix._connected = False
            return {"model": "BK-808", "version": "1"}
        return reply

    monkeypatch.setattr(matrix, "get_device_info", probe)
    result = await preset_stack.client.post("/api/settings/test-connection")
    assert result.status == 503
    assert (await result.json())["data"]["connected"] is False


async def test_same_address_edit_returns_effective_telnet_port(runtime_builder, aiohttp_client):
    runtime, _ = runtime_builder(MATRIX_HOST="192.168.1.20", UC_ENABLED="false")
    client = await aiohttp_client(create_rest_app(runtime=runtime))
    try:
        assert (await runtime.reconfigure(MatrixAddress("192.168.1.20", 443, 2323))).success
        result = await client.post("/api/settings/matrix-host", json={"host": "192.168.1.20"})
        assert result.status == 200
        data = (await result.json())["data"]
        assert data["applied"] and data["telnet_port"] == runtime.address.telnet_port == 2323
    finally:
        await client.close()
        await runtime.stop()


@pytest.mark.parametrize("kind", ["input", "output"])
async def test_transient_rename_cannot_rewrite_saved_installation(runtime_builder, aiohttp_client, kind):
    runtime, _ = runtime_builder(UC_ENABLED="false")
    path = runtime.prepared.paths.config_dir / "config_state.json"
    saved = {
        "host": runtime.address.host,
        "port": runtime.address.port,
        "input_names": {"1": "Computer"},
        "output_names": {"3": "Projector"},
    }
    original = json.dumps(saved).encode()
    path.write_bytes(original)
    client = await aiohttp_client(create_rest_app(runtime=runtime))
    try:
        assert (await runtime.reconfigure(MatrixAddress("temporary", password="temporary"))).success
        hardware = AsyncMock(return_value=True)
        setattr(runtime.service.client, f"set_{kind}_name", hardware)
        result = await client.post(f"/api/{kind}/1/name", json={"name": "Temporary"})
        assert result.status == 200
        hardware.assert_awaited_once_with(1, "Temporary")
        data = (await result.json())["data"]
        assert data["hardware_updated"] and not data["persisted"]
        assert path.read_bytes() == original
    finally:
        await client.close()
        await runtime.stop()

    restarted, _ = runtime_builder(UC_ENABLED="false")
    client = await aiohttp_client(create_rest_app(runtime=restarted))
    try:
        assert restarted.service.inputs[1] == "Computer" and restarted.service.outputs[3] == "Projector"
        assert path.read_bytes() == original
        assert await restarted.connect()
        restarted.service.client.set_input_name = AsyncMock(return_value=True)
        result = await client.post("/api/input/1/name", json={"name": "Permanent"})
        assert (await result.json())["data"]["persisted"] is True
        assert json.loads(path.read_bytes()) == {**saved, "input_names": {"1": "Permanent"}}
    finally:
        await client.close()
        await restarted.stop()
