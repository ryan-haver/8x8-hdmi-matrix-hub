"""End-to-end paired computer protocol on the normal REST app and simulated matrices."""

from __future__ import annotations

import asyncio

import pytest

from hub.domain.scene_types import SceneRefusedError
from hub.runtime.computers import ComputerError, read_registry, validate_routes

from . import test_sim_multi_matrix_api as shared
from .test_sim_multi_matrix_api import API, hub, port, routes, scene, setup

matrices = shared.matrices

pytestmark = pytest.mark.mock
PIN = "406251"
DESK = scene("desk", ("pc/out", "monitor/in"))


async def call(api, endpoint, status=200, token=None, **body):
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


async def start(api, units, *scenes):
    config = setup(units)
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
        assert (await sender(api, b))["session"] == session
        sid = session["session_id"]
        assert (await accept(api, a, session))["session"]["state"] == "invited"
        await sender(api, a, "ready", 409, session_id=sid)
        assert (await accept(api, b, session, "window"))["session"]["state"] == "preparing"
        await sender(api, a, "ready", session_id=sid)
        assert all(routes(unit) == [5] * 8 for unit in matrices.values())
        await sender(api, b, "ready", session_id=sid)
        await wait_for(api, a, "live")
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
        assert (await sender(api, pc))["session"] is None
        assert (await call(api, "admin", action="list"))["session"]["state"] == "uncertain"
        await call(api, "admin", status=409, action="clear", session_id=g["session_id"])
        await call(api, "admin", action="clear", session_id=g["session_id"], verified_off=True)
        assert (await call(api, "admin", action="list"))["session"] is None
        assert routes(matrices["bk-pc"]) == [5] * 8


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


async def test_audio_consented_repeat_and_silent_isolation(tmp_path, matrices):
    async with hub(tmp_path) as api:
        await start(api, matrices, DESK)
        pc = await enroll(api)
        for rid in ("first", "again"):
            g = (await sender(api, pc, "request", scene_id="desk", request_id=rid))["session"]
            sid = g["session_id"]
            await sender(api, pc, "accept", session_id=sid, mode="mirror", scope=g["scope"], audio=True)
            await sender(api, pc, "ready", session_id=sid)
            await wait_for(api, pc, "live")
            await sender(api, pc, "stop", session_id=sid)
            assert not (await sender(api, pc, "off", session_id=sid))["session"]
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
        assert (await call(api, "admin", action="list"))["session"]["state"] == "uncertain"
        with pytest.raises(SceneRefusedError):
            await api.service.run("desk", "operator", "blocked", None)
