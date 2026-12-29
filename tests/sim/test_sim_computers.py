"""End-to-end paired computer protocol on the normal REST app and simulated matrices."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from hub.domain.scene_types import SceneRefusedError
from hub.persistence.scene_journal import SceneJournalError
from hub.runtime.computers import ComputerError, read_registry, validate_routes

from . import test_sim_multi_matrix_api as shared
from .test_sim_multi_matrix_api import API, hub, port, routes, scene, setup

matrices = shared.matrices

pytestmark = pytest.mark.mock
PIN = "406251"
DESK = scene("desk", ("pc/out", "monitor/in"))
CONTROL_REPORT = {"version": 1, "modes": [], "output_verified": False, "audio": "silent",
                  "permissions": [], "available": True}
SENDER_REPORT = {**CONTROL_REPORT, "output_verified": True, "modes": ["extend", "window"]}


async def call(api, endpoint, status=200, token=None, **body):
    if body.get("action") == "request":
        body.setdefault("setup_revision", api.service.setup()["revision"])
        body.setdefault("revision", api.service.scene(body["scene_id"])["revision"])
    if body.get("action") in ("issue", "grant"):
        body.setdefault("setup_revision", api.service.setup()["revision"])
        body.setdefault("scene_revisions", {sid: api.service.scene(sid)["revision"] for sid in body["scene_ids"]})
    headers = {"X-Admin-PIN": PIN} if endpoint == "admin" else {}
    if token:
        headers["X-Computer-Token"] = token
    response = await api.client.post(f"{API}/computers/{endpoint}", json=body, headers=headers)
    assert response.status == status, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    result = await response.json()
    assert result["success"] is (status == 200)
    return result["data"]


async def start(api, units, *scenes, protect=False):
    config = setup(units)
    if protect:
        config["policy"]["protected_inputs"] = [port("monitor/in")]
    for device in config["devices"]:
        if device["device_id"] in ("pc", "console-1"):
            device["model_id"] = "hdmi-source"
    await api.service.save_setup(config, api.service.setup()["revision"], {})
    await api.ready()
    for item in scenes:
        await api.service.save_scene(item, None)
    await call(api, "admin", status=403, action="list")
    for level in ("control", "admin"):
        answer = await api.client.post("/api/auth/pin", json={"pin": PIN, "level": level})
        assert answer.status == 200, await answer.text()


async def enroll(api, name="pc", scenes=("desk",)):
    result = await call(api, "admin", action="issue", name=name, source=port(f"{name}/out"), scene_ids=list(scenes))
    credentials = await call(api, "pair", code=result["code"])
    await call(api, "pair", status=401, code=result["code"])
    assert result["client_id"] == credentials["client_id"]
    assert result["code"] not in str(await call(api, "admin", action="list"))
    return credentials


async def sender(api, pc, action="poll", status=200, **body):
    return await call(api, "session", token=pc["token"], status=status, action=action, **body)


async def accept(api, pc, session, mode="extend", status=200):
    return await sender(api, pc, "accept", session_id=session["session_id"], mode=mode, scope=session["scope"], status=status)


async def wait_for(api, pc, state):
    async with asyncio.timeout(6):
        while True:
            session = (await sender(api, pc))["session"]
            if session and session["state"] == state:
                return session
            await asyncio.sleep(0.02)


async def test_grants_pair_once_expire_revoke_and_survive_restart(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK, scene("other", ("pc/out", "monitor/in")))
        pc = await enroll(api)
        assert [s["scene_id"] for s in (await sender(api, pc))["scenes"]] == ["desk"]
        await sender(api, pc, "request", 403, scene_id="other", request_id="unshared")
        await call(api, "session", 401, action="poll")
        await call(api, "session", 401, action="poll", token="unknown")
        assert (await api.client.post(API + "/computers/admin", json={"action": "list"})).status == 401
        assert pc["token"] not in (tmp_path / "multi_matrix" / "computers.json").read_text()
    async with hub(tmp_path) as api:
        assert (await sender(api, pc))["scenes"][0]["role"] == "send"
        await call(api, "admin", action="grant", client_id=pc["client_id"], scene_ids=[])
        assert not (await sender(api, pc))["scenes"]
        await call(api, "admin", action="revoke", client_id=pc["client_id"])
        await sender(api, pc, status=401)


async def test_control_only_requires_matching_enrollment_and_cannot_gain_a_source(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK, scene("other", ("pc/out", "monitor/in")))
        assert await call(api, "pair", action="features") == {"control_only": True, "capabilities_version": 1}
        invite = {"action": "issue", "name": "Operator", "scene_ids": ["desk"]}
        await call(api, "admin", 400, **invite)
        await call(api, "admin", 400, **invite, control_only="true")
        await call(api, "admin", 400, **invite, control_only=True, source=port("pc/out"))
        code = (await call(api, "admin", **invite, control_only=True))["code"]
        await call(api, "pair", 409, code=code)
        await call(api, "pair", 400, code=code, control_only=1)
        controller = await call(api, "pair", code=code, control_only=True)
        assert controller["control_only"] and controller["source"] is None and controller["capabilities_version"] == 1
        await call(api, "pair", 401, code=code, control_only=True)
        # No output reservation. A second controller and the actual sender can still enroll.
        await call(api, "admin", **invite, control_only=True)
        wired = await call(api, "admin", **invite, source=port("pc/out"))
        await call(api, "pair", 409, code=wired["code"], control_only=True)
        pc = await call(api, "pair", code=wired["code"])
        assert not pc["control_only"] and pc["source"] == port("pc/out")
        await sender(api, controller, status=403, capabilities=SENDER_REPORT)
        status = await sender(api, controller, capabilities=CONTROL_REPORT)
        assert status["control_only"] and status["scenes"][0]["role"] == "control"
        assert status["scenes"][0]["available"] and status["scenes"][0]["modes"] == []
        await sender(api, controller, "request", 403, scene_id="other", request_id="denied")
        grant = {"action": "grant", "client_id": controller["client_id"], "scene_ids": ["desk"]}
        await call(api, "admin", 400, **grant, source=port("console-1/out"))
        await call(api, "admin", 400, **grant, control_only=False)
        await call(api, "admin", **grant)
    async with hub(tmp_path) as api:
        state = await sender(api, controller)
        assert state["control_only"] and state["scenes"][0]["role"] == "control"
        group = (await sender(api, controller, "request", scene_id="desk", request_id="one"))["session"]
        assert group["self_requested"] and [p["client_id"] for p in group["participants"]] == [pc["client_id"]]
        assert (await sender(api, controller))["session"] == group
        await accept(api, controller, group, status=403)
        await sender(api, controller, "ready", 403, session_id=group["session_id"], source_active=True)
        await sender(api, controller, "off", 403, session_id=group["session_id"])
        await sender(api, controller, "stop", session_id=group["session_id"])
        assert not (await sender(api, pc))["session"]
        await sender(api, controller, "request", scene_id="desk", request_id="two")
        await call(api, "admin", action="revoke", client_id=controller["client_id"])
        assert not (await sender(api, pc))["session"]
        await sender(api, controller, status=401)
        assert not api.service.computers.reserved and routes(matrices["bk-pc"]) == [5] * 8


async def test_invalid_first_report_cannot_fall_back_to_legacy(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        assert (await sender(api, pc))["scenes"][0]["available"]
        await sender(api, pc, status=400, capabilities={**SENDER_REPORT, "version": 2})
        assert not (await sender(api, pc))["scenes"][0]["available"]
        await call(api, "admin", 409, action="request", scene_id="desk", request_id="invalid-first")
    async with hub(tmp_path) as api:
        await api.ready()
        assert not (await sender(api, pc))["scenes"][0]["available"]
        await call(api, "admin", 409, action="request", scene_id="desk", request_id="invalid-restart")
        assert (await sender(api, pc, capabilities=SENDER_REPORT))["scenes"][0]["available"]


async def test_report_filters_invitation_audio_and_modes_and_fails_closed_after_restart(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        for extra in ({"version": True}, {"version": 2}, {"modes": ["screen"]}, {"permissions": ["unknown"]},
                      {"audio": "all"}, {"available": 1}, {"title": "unexpected"}, {"modes": [{}]}):
            await sender(api, pc, status=400, capabilities={**SENDER_REPORT, **extra})
        for changes in ({"available": False}, {"output_verified": False}, {"permissions": ["display"]}):
            poll = await sender(api, pc, capabilities={**SENDER_REPORT, **changes})
            assert not poll["scenes"][0]["available"] and poll["scenes"][0]["unavailable_reason"]
            await call(api, "admin", 409, action="request", scene_id="desk", request_id="denied")
        restricted = {**SENDER_REPORT, "permissions": ["capture", "audio"], "audio": "system_optional"}
        poll = await sender(api, pc, capabilities=restricted)
        assert poll["scenes"][0]["modes"] == ["extend"]
        group = await call(api, "admin", action="request", scene_id="desk", request_id="invite")
        await accept(api, pc, group, "window", 409)
        await accept(api, pc, group, "mirror", 409)
        await sender(api, pc, "accept", 409, session_id=group["session_id"], scope=group["scope"],
                     mode="extend", audio=True)
        await sender(api, pc, "stop", session_id=group["session_id"])
        assert "system_optional" not in (tmp_path / "multi_matrix" / "computers.json").read_text()
    async with hub(tmp_path) as api:
        await api.ready()
        assert not (await sender(api, pc))["scenes"][0]["available"]
        await sender(api, pc, "request", 409, scene_id="desk", request_id="after-restart")
        assert (await sender(api, pc, capabilities=SENDER_REPORT))["scenes"][0]["available"]
        await sender(api, pc, status=400, capabilities={**SENDER_REPORT, "version": 2})
        assert not (await sender(api, pc))["scenes"][0]["available"]


async def test_changed_and_expired_capabilities_require_new_consent_and_verified_stop(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        service = api.service.computers
        now = 1000.0
        service.now = lambda: now
        await sender(api, pc, capabilities=SENDER_REPORT)
        g = await call(api, "admin", action="request", scene_id="desk", request_id="expiry")
        now += 10
        assert (await sender(api, pc))["session"]
        now += 5
        assert not (await sender(api, pc))["session"]  # ordinary polls do not renew capability evidence
        await accept(api, pc, g, status=404)
        await sender(api, pc, capabilities=SENDER_REPORT)
        g = await call(api, "admin", action="request", scene_id="desk", request_id="changed")
        assert (await accept(api, pc, g))["session"]["state"] == "preparing"
        assert (await sender(api, pc, capabilities=SENDER_REPORT))["session"]["state"] == "preparing"
        invalid = await sender(api, pc, capabilities={**SENDER_REPORT, "output_verified": False})
        assert invalid["session"]["state"] == "stopping" and service.reserved
        await sender(api, pc, "ready", 409, session_id=g["session_id"], source_active=True)
        await sender(api, pc, "off", session_id=g["session_id"])
        assert not service.reserved and routes(matrices["bk-pc"]) == [5] * 8


async def test_invite_every_sender_and_verify_switches_before_live(tmp_path, matrices):
    together = scene("together", ("pc/out", "monitor/in"), ("console-1/out", "room-1/in"))
    together["steps"][1]["via"] = ["cable-8"]
    async with hub(tmp_path) as api:
        await start(api, matrices, together)
        a = await enroll(api, scenes=["together"])
        b = await enroll(api, "console-1", ["together"])
        request = {"scene_id": "together", "request_id": "press"}
        session = (await sender(api, a, "request", **request))["session"]
        assert (await sender(api, a, "request", **request))["session"] == session
        assert session["self_requested"] and (await sender(api, a))["session"] == session
        assert (await sender(api, b))["session"] == {**session, "self_requested": False}
        sid = session["session_id"]
        assert (await accept(api, a, session))["session"]["state"] == "invited"
        await sender(api, a, "ready", 409, session_id=sid)
        assert (await accept(api, b, session, "window"))["session"]["state"] == "preparing"
        await sender(api, a, "ready", 409, session_id=sid)
        await sender(api, a, "ready", session_id=sid, source_active=True)
        assert all(routes(unit) == [5] * 8 for unit in matrices.values())
        await sender(api, b, "ready", session_id=sid, source_active=True)
        live = await wait_for(api, a, "live")
        assert all(p["audio"] is False for p in live["participants"])
        assert all(routes(unit)[0] == 1 for unit in matrices.values())
        with pytest.raises(SceneRefusedError, match="caller is unknown"):
            await api.service.run("together", "operator", "other", None)
        await sender(api, b, "stop", session_id=sid)
        assert (await sender(api, a, "off", session_id=sid))["session"]["state"] == "stopping"
        assert (await sender(api, b, "off", session_id=sid))["session"] is None
        await sender(api, a, "request", 409, **request)


async def test_preparing_restart_requires_physical_reset(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        g = await call(api, "admin", action="request", scene_id="desk", request_id="admin")
        await accept(api, pc, g)
    async with hub(tmp_path) as api:
        poll = await sender(api, pc)
        assert poll["session"] is None
        assert not poll["scenes"][0]["available"]
        assert "recovery" in poll["scenes"][0]["unavailable_reason"]
        assert (await call(api, "admin", action="list"))["session"]["state"] == "uncertain"
        await call(api, "admin", status=409, action="clear", session_id=g["session_id"])
        await call(api, "admin", action="clear", session_id=g["session_id"], verified_off=True)
        assert (await call(api, "admin", action="list"))["session"] is None
        assert routes(matrices["bk-pc"]) == [5] * 8


async def test_failed_route_record_retains_hold_without_hanging_shutdown(tmp_path, matrices, monkeypatch):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        group = await call(api, "admin", action="request", scene_id="desk", request_id="record")
        await accept(api, pc, group)
        journal = api.service._journal
        writing, resume = asyncio.Event(), asyncio.Event()

        async def fail_finish(*args):
            writing.set()
            await resume.wait()
            raise SceneJournalError("could not record the completed step")

        monkeypatch.setattr(journal, "finish_step", fail_finish)
        await sender(api, pc, "ready", session_id=group["session_id"], source_active=True)
        service = api.service.computers
        worker = service.worker
        assert worker is not None
        try:
            await asyncio.wait_for(writing.wait(), 5)
            assert routes(matrices["bk-pc"])[0] == 1
            assert not (await asyncio.wait({worker}, timeout=0.25))[0]
            assert service.view()["state"] == "routing"
        finally:
            resume.set()
            await asyncio.wait_for(worker, 5)
        assert service.view()["state"] == "stopping"
        await sender(api, pc, "off", session_id=group["session_id"])
        assert service.reserved
        await asyncio.wait_for(api.service.stop(), 5)

    async with hub(tmp_path) as api:
        assert (await call(api, "admin", action="list"))["session"]["state"] == "uncertain"
        desk = next(row for row in await api.service.devices() if row["device_id"] == "bk-pc")
        assert [block["port_id"] for block in desk["fences"]] == ["out1"]
        assert sum(entry["command"] == "video switch" for entry in matrices["bk-pc"].log) == 1


async def test_poll_near_expiry_cannot_extend_the_invitation(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        desk = api.service.computers
        desk.now = lambda: 100
        await call(api, "admin", action="request", scene_id="desk", request_id="admin")
        desk.now = lambda: 189.25
        reply = await sender(api, pc)
        assert reply["lease_seconds"] == 15
        assert reply["invitation_ms"] == 750
        desk.now = lambda: 190
        assert (await sender(api, pc))["session"] is None


async def test_expired_sender_and_changed_scene_cannot_start(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        g = await call(api, "admin", action="request", scene_id="desk", request_id="admin")
        await accept(api, pc, g)
        desk = api.service.computers
        desk.now = lambda: max(desk.seen.values()) + 20
        await sender(api, pc, "ready", 409, session_id=g["session_id"])
        assert (await sender(api, pc))["session"]["state"] == "stopping"
        await sender(api, pc, "off", session_id=g["session_id"])
        await api.service.save_scene({**DESK, "name": "Changed"}, api.service.scene("desk")["revision"])
        assert (await sender(api, pc))["stale"]
        assert not (await sender(api, pc))["scenes"]
        assert routes(matrices["bk-pc"]) == [5] * 8


async def test_unchanged_fanout_or_unknown_port_blocks_live(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        config = api.service.setup()["setup"]
        states = await api.service.devices()
        wanted = {("pc", "out"): {("monitor", "in")}}
        pc = next(item for item in states if item["device_id"] == "bk-pc")
        pc["routes"]["out1"] = "in1"
        validate_routes(config, states, wanted, [], set())
        with pytest.raises(ComputerError, match="Route receivers"):
            validate_routes(config, states, wanted, [], set(wanted))
        pc["routes"]["out2"] = "in1"
        with pytest.raises(ComputerError, match="unintended"):
            validate_routes(config, states, wanted, [], set())
        with pytest.raises(ComputerError, match="transient"):
            validate_routes(config, states, wanted, [{"command": {
                "kind": "route", "device_id": "bk-pc", "source_port_id": "in5", "destination_port_id": "out2",
            }}], set())
        pc["routes"]["out2"] = None
        with pytest.raises(ComputerError, match="Unknown"):
            validate_routes(config, states, wanted, [], set())
        next(d for d in config["devices"] if d["device_id"] == "bk-pc")["ports"].pop()
        with pytest.raises(ComputerError, match="every physical"):
            validate_routes(config, states, wanted, [], set())


async def test_stale_permissions_and_registry_loss(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        await call(api, "admin", 409, action="issue", name="pc", source=port("pc/out"),
                   scene_ids=["desk"], setup_revision="old")
        pc = await enroll(api)
        await call(api, "admin", 409, action="grant", client_id=pc["client_id"], scene_ids=["desk"],
                   scene_revisions={"desk": "old"})
        identity = api.service.installation_id
    path = tmp_path / "multi_matrix" / "computers.json"
    path.rename(path.with_suffix(".backup"))
    with pytest.raises(ComputerError, match="Missing computer registry"):
        read_registry(path, identity)


async def test_late_consent_and_long_wait_preserve_the_sender_lease(tmp_path, matrices):
    slow = scene("desk", ("pc/out", "monitor/in"))
    slow["steps"].append({"kind": "wait", "milliseconds": 120000})
    async with hub(tmp_path) as api:
        await start(api, matrices, slow)
        service = api.service.computers
        now = 1000.0
        service.now = lambda: now
        pc = await enroll(api)
        g = (await sender(api, pc, "request", scene_id="desk", request_id="wait"))["session"]
        now += 88
        await accept(api, pc, g)
        now += 5
        await sender(api, pc, "ready", session_id=g["session_id"], source_active=True)
        async with asyncio.timeout(5):
            while routes(matrices["bk-pc"])[0] != 1:
                await asyncio.sleep(0.02)
        for _ in range(12):
            now += 10
            assert (await sender(api, pc))["session"]["state"] == "routing"
        now += 16
        assert (await sender(api, pc))["session"]["state"] == "stopping"
        assert routes(matrices["bk-pc"]) == [1] + [5] * 7
        await sender(api, pc, "off", session_id=g["session_id"])


async def test_only_revoking_an_involved_identity_stops_the_group(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        other = await enroll(api, "console-1", [])
        g = (await sender(api, pc, "request", scene_id="desk", request_id="live"))["session"]
        await accept(api, pc, g)
        await sender(api, pc, "ready", session_id=g["session_id"], source_active=True)
        await wait_for(api, pc, "live")
        await call(api, "admin", action="revoke", client_id=other["client_id"])
        assert (await sender(api, pc))["session"]["state"] == "live"
        await call(api, "admin", action="revoke", client_id=pc["client_id"])
        assert (await call(api, "admin", action="list"))["session"]["state"] == "uncertain"


async def test_revoking_a_controller_cancels_its_invitation(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        other = await enroll(api, "console-1")
        await sender(api, other, "request", scene_id="desk", request_id="invite")
        await call(api, "admin", action="revoke", client_id=other["client_id"])
        assert (await sender(api, pc))["session"] is None


async def test_protected_sink_cannot_receive_a_waking_pc(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK, protect=True)
        pc = await enroll(api)
        matrices["bk-pc"].state.outputs[0].source = 1
        await sender(api, pc, "request", 409, scene_id="desk", request_id="protected")
        assert (await sender(api, pc))["session"] is None


async def test_mixed_runtime_cannot_enroll(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        api.service.exclusive = False
        await call(api, "admin", 409, action="issue", name="pc", source=port("pc/out"), scene_ids=["desk"])


async def test_wrong_kind_of_status_cannot_verify_a_route():
    from types import SimpleNamespace

    from hub.runtime.bk808_transport import Bk808Transport

    async def wrong_kind(command, retry_on_failure):
        assert not retry_on_failure and command["comhead"] == "get video status"
        return True, {"comhead": "get ext-audio status", "allsource": [1] * 8}

    driver = SimpleNamespace(connected=True, _send_command=wrong_kind)
    transport = Bk808Transport(SimpleNamespace(device_id="unit", ports=()), driver, lambda: None, bool)
    with pytest.raises(ConnectionError):
        await transport.read()


async def test_preparing_drift_and_early_off(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        g = await call(api, "admin", action="request", scene_id="desk", request_id="drift")
        await accept(api, pc, g, "window")
        service = api.service.computers
        matrices["bk-pc"].state.outputs[0].source = 1
        await wait_for(api, pc, "stopping")
        assert "Route receivers" in service.group["reason"]
        settled = asyncio.Event()
        service.worker = asyncio.create_task(settled.wait())
        assert (await sender(api, pc, "off", session_id=g["session_id"]))["session"]
        settled.set()
        await service.worker
        assert (await sender(api, pc))["session"] is None


async def test_controller_invites_but_cannot_join_or_start_a_sender(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        other = await enroll(api, "console-1")
        assert (await sender(api, other))["scenes"][0]["role"] == "control"
        g = (await sender(api, other, "request", scene_id="desk", request_id="invite"))["session"]
        await accept(api, other, g, status=403)
        await sender(api, pc, "accept", 409, session_id=g["session_id"], mode="extend", scope="different")
        await sender(api, pc, "accept", 400, session_id=g["session_id"], mode="window", scope=g["scope"], audio=True)
        await sender(api, pc, "stop", session_id=g["session_id"])
        assert not (await sender(api, other))["session"]
        await accept(api, pc, g, status=404)
        assert routes(matrices["bk-pc"]) == [5] * 8


async def test_audio_consented_repeat_requires_standby_route(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        for rid in ("first", "again"):
            g = (await sender(api, pc, "request", scene_id="desk", request_id=rid))["session"]
            sid = g["session_id"]
            await sender(api, pc, "accept", session_id=sid, mode="mirror", scope=g["scope"], audio=True)
            await sender(api, pc, "ready", session_id=sid, source_active=True)
            await wait_for(api, pc, "live")
            await sender(api, pc, "stop", session_id=sid)
            assert not (await sender(api, pc, "off", session_id=sid))["session"]
            if rid == "first":
                blocked = (await sender(api, pc, "request", scene_id="desk", request_id="still-routed"))["session"]
                await sender(api, pc, "accept", 409, session_id=blocked["session_id"], mode="mirror",
                             scope=blocked["scope"], audio=True)
                await sender(api, pc, "off", session_id=blocked["session_id"])
                matrices["bk-pc"].state.outputs[0].source = 5
        g = (await sender(api, pc, "request", scene_id="desk", request_id="silent"))["session"]
        await accept(api, pc, g, status=409)
        assert (await sender(api, pc))["session"]["state"] == "stopping"
        await sender(api, pc, "off", session_id=g["session_id"])
        assert routes(matrices["bk-pc"])[0] == 1


async def test_pairing_is_atomic_and_revocation_keeps_live_hold(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        issue = await call(api, "admin", action="issue", name="pc", source=port("pc/out"), scene_ids=["desk"])
        service = api.service.computers
        pair = service.pair
        results = await asyncio.gather(pair(issue["code"]), pair(issue["code"]), return_exceptions=True)
        assert sum(isinstance(r, ComputerError) for r in results) == 1
        pc = next(r for r in results if isinstance(r, dict))
        g = await call(api, "admin", action="request", scene_id="desk", request_id="revoke")
        await accept(api, pc, g)
        await call(api, "admin", action="revoke", client_id=pc["client_id"])
        await sender(api, pc, status=401)
        held = (await call(api, "admin", action="list"))["session"]
        assert held["state"] == "uncertain"
        assert held["participants"][0]["source"] == port("pc/out")
        with pytest.raises(SceneRefusedError):
            await api.service.run("desk", "operator", "blocked", None)


@pytest.mark.parametrize("change", ["audio-input", "audio-independent", "stream", "power"])
async def test_unverified_signal_paths_never_switch(tmp_path, matrices, change):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        await sender(api, pc, "request", 409, scene_id="desk", request_id="old", revision="old")
        g = (await sender(api, pc, "request", scene_id="desk", request_id="new"))["session"]
        state = matrices["bk-pc"].state
        if change.startswith("audio"):
            state.ext_audio["mode"] = 0 if change == "audio-input" else 2
            state.outputs[0].ext_audio_enabled = 1
        elif change == "stream":
            state.outputs[0].stream = 0
        else:
            state.system["power"] = 0
        await accept(api, pc, g, status=409)
        assert (await sender(api, pc))["session"]["state"] == "stopping"
        assert routes(matrices["bk-pc"]) == [5] * 8


async def test_send_permit_checks_other_matrices_during_wait(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        service = api.service.computers
        g = await call(api, "admin", action="request", scene_id="desk", request_id="wait")
        await accept(api, pc, g)
        service.group["state"] = "routing"
        assert service.principals({})
        matrices["bk-rooms"].state.outputs[3].ext_audio_enabled = 1
        await api.service._sessions.session("bk-rooms").refresh()
        assert not service.principals({})
        assert routes(matrices["bk-pc"]) == [5] * 8


async def test_proxy_operator_cookie_and_separate_poll_allowances(tmp_path, matrices, monkeypatch):
    from rest_api import utils

    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        a, b = await enroll(api), await enroll(api, "console-1")
        monkeypatch.setenv("ALLOWED_HOSTS", "hub.example.test")
        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://hub.example.test")
        proxy = {"Host": "hub.example.test", "Origin": "https://hub.example.test"}
        unlocked = await api.client.post("/api/auth/unlock", json={"pin": PIN, "level": "admin"}, headers=proxy)
        assert unlocked.status == 200
        session = unlocked.cookies["orei_session"].value
        url = API + "/computers/admin"
        headers = {**proxy, "Cookie": f"orei_session={session}"}
        assert (await api.client.post(url, json={"action": "list"}, headers=headers)).status == 200
        headers["Origin"] = "https://unrelated.example.test"
        assert (await api.client.post(url, json={"action": "list"}, headers=headers)).status == 403
        utils.reset_rate_limiter()
        monkeypatch.setattr(utils, "RATE_LIMIT_REQUESTS", 2)
        for _ in range(2):
            await sender(api, a)
            await sender(api, b)
        assert (await api.client.post(API + "/computers/session", json={"action": "poll"},
                                      headers={"X-Computer-Token": a["token"]})).status == 429
        assert len((await call(api, "admin", action="list"))["computers"]) == 2
        utils.reset_rate_limiter()


@pytest.mark.skipif(os.environ.get("CHECK_PORTABLE_CLIENT") != "1", reason="Build the portable core checks first")
async def test_portable_control_client_with_running_hub(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        invite = await call(api, "admin", action="issue", name="Controller", control_only=True, scene_ids=["desk"])
        root = Path(__file__).resolve().parents[2]
        assert api.client.server.host == "127.0.0.1"
        result = await asyncio.to_thread(
            subprocess.run, ["dotnet", "desktop/CoreChecks/bin/Release/net10.0/CoreChecks.dll", "--loopback",
                             str(api.client.server.port)], cwd=root, input=invite["code"] + "\n",
            text=True, timeout=20, capture_output=True, check=False,
        )
        assert result.returncode == 0 and "Control loopback passed." in result.stdout
        assert api.service.computers.data["requests"] and not (await sender(api, pc))["session"]
        assert not api.service.computers.reserved and routes(matrices["bk-pc"]) == [5] * 8


@pytest.mark.skipif(os.environ.get("CHECK_WINDOWS_CLIENT") != "1" or os.name != "nt",
                    reason="Opt in after building the offline Windows checks")
async def test_windows_client_contract_with_running_hub(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        invite = await call(api, "admin", action="issue", name="pc", source=port("pc/out"), scene_ids=["desk"])
        checks = Path(__file__).resolve().parents[2] / "desktop/windows/ClientChecks/bin/Release/net10.0-windows"
        assert api.client.server.host == "127.0.0.1"
        result = await asyncio.to_thread(
            subprocess.run, [str(checks / "ClientChecks.exe"), "--simulator", str(api.client.server.port)],
            input=invite["code"] + "\n", text=True, timeout=20, capture_output=True, check=False,
        )
        assert result.returncode == 0 and "Loopback client contract passed" in result.stdout
        assert routes(matrices["bk-pc"])[0] == 1
        assert not api.service.computers.reserved
