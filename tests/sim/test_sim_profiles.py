"""Profile recall, CEC macros and the scene CEC auto-resolve on the real hub app, a real OreiMatrix and the simulator.

Hub data: ``tests/e2e/fixtures/data`` (``data_hub``): ``movie_night`` routes
input 2 to outputs 1-2, sets HDR 1 / HDCP 3 on output 1, mutes output 2 and
has the power-on macro ``macro_tv_on`` (CEC power on to output 1, then input
2); ``game_day`` routes input 5 to outputs 1-3 and mutes output 3;
``macro_volume_up`` sends three volume-up frames to output 2.

WP-C1 regressions: VAL-01, VAL-02, API-08, API-23. Each test asserts the
effect on the simulator, not only the HTTP answer.
"""

from __future__ import annotations

import pytest

from .conftest import CEC_IN_POWER_ON, CEC_OUT_POWER_ON, CEC_OUT_VOL_UP, body, cec_frames, sim_writes

# ============================================================================= profile recall


async def test_recall_applies_mute_hdr_and_hdcp(data_hub, simulator):
    """VAL-01: recall looked for ``set_audio_mute`` / ``set_hdr_mode`` / ``set_hdcp_mode``, which do not exist."""
    out1 = simulator.state.outputs[0]
    out1.hdr, out1.hdcp = 2, 1
    resp = await data_hub.post("/api/profile/movie_night/recall")
    assert resp.status == 200, await resp.text()
    assert out1.hdr == 0  # profile HDR 1 (API, passthrough) -> device code 0
    assert out1.hdcp == 3
    assert simulator.state.outputs[1].audio_mute == 1
    assert out1.audio_mute == 0
    assert [e["payload"]["mute"] for e in sim_writes(simulator, "set output audio mute")] == [[1, 0], [2, 1]]


async def test_recall_runs_the_power_on_macro(data_hub, simulator):
    """VAL-02: modular mode never wired the macro CEC sender ("CEC sender not configured")."""
    resp = await data_hub.post("/api/profile/movie_night/recall")
    assert resp.status == 200, await resp.text()
    data = (await body(resp))["data"]
    assert data["power_on_macro"]["success"] is True
    assert cec_frames(simulator, obj=1, index=CEC_OUT_POWER_ON, to=1) == 1
    assert cec_frames(simulator, obj=0, index=CEC_IN_POWER_ON, to=2) == 1


async def test_recall_with_every_write_rejected_is_500(data_hub, simulator):
    """API-08: recall answered 200 ``success: true`` when every output failed."""
    simulator.faults.reject_writes = True
    resp = await data_hub.post("/api/profile/game_day/recall")
    assert resp.status == 500, await resp.text()
    payload = await body(resp)
    assert payload["success"] is False
    assert payload["data"]["failed_outputs"] == [1, 2, 3]
    assert payload["data"]["applied"] == []
    assert [o.source for o in simulator.state.outputs[:3]] == [2, 2, 1]


async def test_recall_reports_a_failed_setting_as_partial(data_hub, simulator, monkeypatch):
    """API-08: one output whose mute write is refused -> 207, that output listed as failed."""
    from rest_api.utils import get_matrix_device

    matrix = get_matrix_device()
    real = matrix.set_output_audio_mute

    async def refuse_output_3(output_num, mute):
        return False if output_num == 3 else await real(output_num, mute)

    monkeypatch.setattr(matrix, "set_output_audio_mute", refuse_output_3)
    resp = await data_hub.post("/api/profile/game_day/recall")
    assert resp.status == 207, await resp.text()
    payload = await body(resp)
    assert payload["success"] is False
    assert payload["data"]["failed_outputs"] == [3]
    assert [o.source for o in simulator.state.outputs[:3]] == [5, 5, 5]


async def test_recall_reports_a_missing_power_on_macro(data_hub, simulator):
    """API-08: a power-on macro that does not exist used to be skipped silently."""
    resp = await data_hub.put("/api/profile/game_day", json={"power_on_macro": "macro_nope"})
    assert resp.status == 200, await resp.text()
    resp = await data_hub.post("/api/profile/game_day/recall")
    assert resp.status == 207, await resp.text()
    data = (await body(resp))["data"]
    assert data["power_on_macro"]["success"] is False
    assert data["failed_outputs"] == []
    assert [o.source for o in simulator.state.outputs[:3]] == [5, 5, 5]


# ============================================================================= macros


async def test_macro_execute_sends_cec_frames(data_hub, simulator):
    """VAL-02: ``POST /api/cec/macro/{id}/execute`` in modular mode."""
    resp = await data_hub.post("/api/cec/macro/macro_volume_up/execute")
    assert resp.status == 200, await resp.text()
    assert cec_frames(simulator, obj=1, index=CEC_OUT_VOL_UP, to=2) == 3


async def test_macro_endpoint_uses_default_timeout_when_body_is_absent(data_hub, monkeypatch):
    from unittest.mock import AsyncMock

    from rest_api.utils import get_macro_manager

    execute = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(get_macro_manager(), "execute_macro", execute)
    assert (await data_hub.post("/api/cec/macro/macro_volume_up/execute")).status == 200
    execute.assert_awaited_once_with("macro_volume_up", timeout_s=300.0)


async def test_macro_endpoint_continues_after_one_device_refusal(data_hub, simulator):
    simulator.faults.update({"reject_writes": True, "reject_write_count": 1, "comheads": ["cec command"]})
    resp = await data_hub.post("/api/cec/macro/macro_all_off/execute")
    assert resp.status == 500  # continuing never hides the failed first command
    assert cec_frames(simulator, obj=1, index=1, to=2) == 1  # final step still reaches the device
    commands = [e for e in simulator.log if e.get("command") == "cec command"]
    assert len(commands) == 5
    assert commands[0]["response"]["result"] == 0
    assert commands[-1]["response"]["result"] == 1


async def test_macro_sender_refuses_without_a_connected_matrix(data_hub, simulator):
    from rest_api.utils import get_matrix_device, matrix_cec_sender

    await get_matrix_device().disconnect()
    assert await matrix_cec_sender("output", 1, "POWER_ON") is False
    assert await matrix_cec_sender("bogus", 1, "POWER_ON") is False
    assert cec_frames(simulator, obj=1, index=CEC_OUT_POWER_ON, to=1) == 0


# ============================================================================= scene CEC auto-resolve (v1 alias)


async def test_scene_cec_auto_resolve(data_hub, simulator):
    """API-23: the endpoint called the resolver with the wrong arguments -> always 500."""
    resp = await data_hub.post("/api/scene/game_day/cec/auto-resolve")
    assert resp.status == 200, await resp.text()
    cfg = (await body(resp))["data"]
    assert cfg["auto_resolved"] is True
    assert cfg["nav_targets"] == ["input_5"] and cfg["playback_targets"] == ["input_5"]
    # output 2 is the audio-only soundbar in the seed state (scaler device code 4)
    assert cfg["volume_targets"] == ["output_2"]
    assert cfg["power_on_targets"] == ["input_5", "output_1", "output_2", "output_3"]
    assert cfg["power_off_targets"] == ["output_1", "output_2", "output_3"]
    saved = (await body(await data_hub.get("/api/profile/game_day/cec")))["data"]["cec_config"]
    assert saved["volume_targets"] == ["output_2"]
    assert (await data_hub.post("/api/scene/nope/cec/auto-resolve")).status == 404


async def test_scene_cec_auto_resolve_without_a_matrix_answer(data_hub, simulator):
    """With no output status (matrix unreachable) the resolver still answers from the profile alone."""
    simulator.faults.drop_http = True
    resp = await data_hub.post("/api/scene/game_day/cec/auto-resolve")
    assert resp.status == 200, await resp.text()
    cfg = (await body(resp))["data"]
    assert cfg["volume_targets"] == ["output_1"]


@pytest.mark.parametrize("failure", ["route", "exception", "stream"])
async def test_recall_does_not_expose_output_after_failed_write(data_hub, simulator, monkeypatch, failure):
    from rest_api.utils import get_matrix_device

    matrix = get_matrix_device()
    out = simulator.state.outputs[0]
    out.stream, out.audio_mute = 0, 1
    route, enable = matrix.switch_input, matrix.set_output_enable

    async def switch(source, port):
        if port == 1 and failure == "exception":
            raise OSError("lost reply")
        if port == 1 and failure == "route":
            return False
        return await route(source, port)

    async def stream(port, on):
        if port == 1 and failure == "stream":
            return False
        return await enable(port, on)

    monkeypatch.setattr(matrix, "switch_input", switch)
    monkeypatch.setattr(matrix, "set_output_enable", stream)
    resp = await data_hub.post("/api/profile/game_day/recall")
    assert resp.status == 207, await resp.text()
    assert (await body(resp))["data"]["failed_outputs"] == [1]
    assert (out.stream, out.audio_mute) == (0, 1)
    assert out.source == (5 if failure == "stream" else 2)
    assert simulator.state.outputs[1].source == 5
    assert simulator.state.outputs[2].audio_mute == 1
