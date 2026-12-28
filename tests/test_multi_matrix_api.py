"""What the multi-matrix API accepts, refuses and saves. No matrix is needed: nothing here connects."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from hub.domain.installation_document import DocumentError, Link, parse_scene, parse_setup, parse_trigger
from hub.domain.scene_types import ReceiptKey
from hub.persistence.occurrences import OccurrenceStore, OccurrenceStoreError
from hub.runtime import multi_matrix
from hub.runtime.multi_matrix import Login, MultiMatrix
from rest_api.app import create_rest_app
from rest_api.security import route_level
from tools import multi_matrix_stack

API = "/api/multi-matrix"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)  # a Monday


def port(name: str) -> dict[str, str]:
    device_id, port_id = name.split("/")
    return {"device_id": device_id, "port_id": port_id}


def _port(port_id: str, direction: str, number: int = 1) -> dict[str, Any]:
    return {"port_id": port_id, "name": "HDMI", "direction": direction, "number": number}


def _setup() -> dict[str, Any]:
    matrix = [_port("in1", "input"), _port("out1", "output"), _port("out2", "output", 2)]
    return {
        "time_zone": "UTC",
        "devices": [
            {"device_id": "pc", "name": "Büro-PC", "model_id": "pc", "ports": [_port("out", "output")], "connection": None},
            {"device_id": "tv", "name": "TV", "model_id": "tv", "ports": [_port("in", "input")], "connection": None},
            {"device_id": "bk", "name": "Matrix", "model_id": "bk-808", "ports": matrix, "connection": None},
        ],
        "connections": [
            {"connection_id": "a", "from": port("pc/out"), "to": port("bk/in1")},
            {"connection_id": "b", "from": port("bk/out1"), "to": port("tv/in")},
        ],
        "policy": {"private_sources": [], "capture_inputs": [], "protected_inputs": []},
        "clients": [],
    }


LINK = {"host": "192.168.9.9", "port": 443, "hardware_address": "02:00:00:00:00:01"}
SCENE = {
    "scene_id": "movie", "name": "Movie", "scope": "local", "device_ids": ["bk"],
    "steps": [{"kind": "show_source", "source": port("pc/out"), "destination": port("tv/in"), "via": []}],
}
TRIGGER = {"trigger_id": "t", "name": "T", "scene_id": "movie", "enabled": True, "when": {"kind": "button"}}


def changed(document: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """A copy with one value replaced; ``path`` is like ``devices.2.connection``."""
    made = copy.deepcopy(document)
    *parents, last = [int(part) if part.isdigit() else part for part in path.split(".")]
    place: Any = made
    for part in parents:
        place = place[part]
    place[last] = value
    return made


# ---------------------------------------------------------------- the document


@pytest.mark.parametrize(("path", "value", "where"), [
    ("time_zone", "Mars/Olympus", "setup.time_zone"),
    ("time_zone", "../../etc/passwd", "setup.time_zone"),
    ("extra", 1, "setup"),
    ("devices.0.device_id", "PC 1", "setup.devices[0].device_id"),
    ("devices.0.device_id", "tv", "setup"),
    ("devices.0.model_id", "PC 1", "setup.devices[0].model_id"),
    ("devices.0.name", "", "setup.devices[0].name"),
    ("devices.0.name", "a\nb", "setup.devices[0].name"),
    ("devices.0.connection", LINK, "setup.devices[0].connection"),
    ("devices.2.ports.0.number", 9, "setup.devices[2].ports[0].number"),
    ("devices.2.ports.0.number", True, "setup.devices[2].ports[0]"),
    ("devices.2.ports.0.direction", [], "setup.devices[2].ports[0]"),
    ("devices.2.connection", {**LINK, "host": "http://a:b@c"}, "setup.devices[2].connection.host"),
    ("devices.2.connection", {**LINK, "port": 0}, "setup.devices[2].connection.port"),
    ("devices.2.connection", {**LINK, "hardware_address": "unknown"}, "setup.devices[2].connection.hardware_address"),
    ("devices.2.connection", {**LINK, "password": "secret"}, "setup.devices[2].connection"),
    ("connections.1.to", port("bk/in1"), "setup.connections"),
    ("connections.1.to", port("bk/in7"), "setup"),
    ("connections.1.from", port("tv/in"), "setup"),
    ("policy.capture_inputs", [port("pc/out")], "setup.policy.capture_inputs"),
    ("policy.private_sources", [port("gone/out")], "setup.policy.private_sources"),
    ("clients", [{"client_id": "operator", "device_ids": []}], "setup.clients[0].client_id"),
    ("clients", [{"client_id": "x", "device_ids": ["tv"]}], "setup.clients[0].device_ids"),
])
def test_a_mistake_in_the_setup_is_named_by_its_place(path: str, value: Any, where: str):
    with pytest.raises(DocumentError) as refused:
        parse_setup(changed(_setup(), path, value), "home")
    assert refused.value.path == where and "secret" not in str(refused.value)


def test_two_devices_are_never_the_same_matrix():
    twin = {**_setup()["devices"][2], "device_id": "bk-2", "connection": {**LINK, "hardware_address": "02-00-00-00-00-01"}}
    setup = changed(_setup(), "devices.2.connection", LINK)
    with pytest.raises(DocumentError, match="same hardware address"):
        parse_setup({**setup, "devices": [*setup["devices"], twin]}, "home")


@pytest.mark.parametrize(("path", "value", "where"), [
    ("scope", "everywhere", "scene"),
    ("scope", ["local"], "scene"),
    ("device_ids", ["bk", "bk"], "scene.device_ids"),
    ("device_ids", ["bk", "bk-2"], "scene"),
    ("steps", [], "scene.steps"),
    ("steps", [{"kind": "reboot"}], "scene.steps[0].kind"),
    ("steps", ["wait"], "scene.steps[0].kind"),
    ("steps", [{"kind": "wait", "milliseconds": -1}], "scene.steps[0]"),
    ("steps", [{"kind": "wait", "milliseconds": 1.5}], "scene.steps[0]"),
    ("steps", [{"kind": "wait", "milliseconds": 1}] * 129, "scene.steps"),
    ("steps.0.via", "cable", "scene.steps[0].via"),
])
def test_a_mistake_in_a_scene_is_named_by_its_place(path: str, value: Any, where: str):
    with pytest.raises(DocumentError) as refused:
        parse_scene(changed(SCENE, path, value), "home")
    assert refused.value.path == where


@pytest.mark.parametrize("when", [
    None, {"kind": "daily"}, {"kind": "button", "time": "10:00"}, {"kind": "once", "date": "2026-02-30", "time": "10:00"},
    {"kind": "once", "date": 20261224, "time": "10:00"}, {"kind": "once", "date": "2026-12-24", "time": "24:00"},
    {"kind": "weekly", "days": [], "time": "10:00"}, {"kind": "weekly", "days": [True], "time": "10:00"},
    {"kind": "weekly", "days": [7], "time": "10:00"}, {"kind": "weekly", "days": [0], "time": "9:00"},
])
def test_a_mistake_in_a_schedule_is_refused(when: Any):
    with pytest.raises(DocumentError) as refused:
        parse_trigger({**TRIGGER, "when": when}, "operator", NOW)
    assert refused.value.path.startswith("trigger.when")


# --------------------------------------------------------------------- the API


class Hub:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.now = NOW
        self.service = MultiMatrix(folder / "multi_matrix", clock=lambda: self.now)
        self.client: Any = None

    async def __call__(self, method: str, path: str, body: Any = None, status: int = 200, **more: Any) -> Any:
        response = await self.client.request(method, API + path, json=body, **more)
        answer = await response.json()
        assert response.status == status, answer
        return answer["data"] if response.status < 300 else answer

    async def save_setup(self, setup: dict[str, Any], status: int = 200, **more: Any) -> Any:
        revision = (await self("GET", "/setup"))["revision"]
        return await self("PUT", "/setup", {"revision": revision, "setup": setup, **more}, status)

    async def save(self, kind: str, item: dict[str, Any], revision: str | None = None, status: int = 200) -> Any:
        item_id = item[f"{kind}_id"]
        return await self("PUT", f"/{kind}s/{item_id}", {"revision": revision, kind: item}, status)


@pytest.fixture
async def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Hub]:
    for name in ("ADMIN_PIN", "CONTROL_PIN", "API_KEY", "CONTROL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    made = Hub(tmp_path)
    await made.service.start()
    app = create_rest_app(data_dir=tmp_path)
    app["hub_runtime"] = SimpleNamespace(multi_matrix=made.service)
    async with TestClient(TestServer(app)) as made.client:
        await made.save_setup(_setup())
        yield made
    await made.service.stop()


async def test_a_change_needs_the_revision_it_is_based_on(hub: Hub):
    old = await hub("GET", "/setup")
    await hub.save_setup(changed(_setup(), "devices.1.name", "Big TV"))
    answer = await hub("PUT", "/setup", {"revision": old["revision"], "setup": _setup()}, 409)
    assert (answer["code"], answer["details"]) == ("conflict", {"reason": "changed"})
    saved = await hub.save("scene", SCENE)
    await hub.save("scene", SCENE, None, 409)  # it is not new any more
    renamed = await hub.save("scene", {**SCENE, "name": "Film"}, saved["revision"])
    await hub.save("scene", SCENE, saved["revision"], 409)
    await hub("DELETE", f"/scenes/movie?revision={saved['revision']}", None, 409)
    await hub("DELETE", f"/scenes/movie?revision={renamed['revision']}")
    assert (await hub("GET", "/scenes/movie", None, 404))["code"] == "not_found"


async def test_nothing_can_be_removed_while_it_is_used(hub: Hub):
    await hub.save("scene", SCENE)
    outer = {**SCENE, "scene_id": "evening", "steps": [{"kind": "run_scene", "scene_id": "movie"}]}
    await hub.save("scene", outer)
    revision = (await hub("GET", "/scenes/movie"))["revision"]
    answer = await hub("DELETE", f"/scenes/movie?revision={revision}", None, 409)
    assert "evening runs it" in answer["error"] and answer["details"] == {"reason": "in_use", "scene_id": "evening"}
    without_tv = {**_setup(), "devices": _setup()["devices"][::2], "connections": _setup()["connections"][:1]}
    assert "scene movie" in (await hub.save_setup(without_tv, 409))["error"]
    for name, missing in (("source", port("pc/out9")), ("destination", port("gone/in"))):
        await hub.save("scene", {**changed(SCENE, f"steps.0.{name}", missing), "scene_id": "new"}, None, 422)
    await hub.save("trigger", {**TRIGGER, "scene_id": "gone"}, None, 422)


async def test_a_button_is_removed_only_as_it_was_last_seen_and_then_lets_its_scene_go(hub: Hub):
    scene = await hub.save("scene", SCENE)
    old = await hub.save("trigger", TRIGGER)
    new = await hub.save("trigger", {**TRIGGER, "name": "Desk"}, old["revision"])
    await hub("DELETE", f"/scenes/movie?revision={scene['revision']}", None, 409)
    await hub("DELETE", f"/triggers/t?revision={old['revision']}", None, 409)
    await hub("DELETE", f"/triggers/t?revision={new['revision']}")
    assert await hub("GET", "/triggers") == []
    await hub("POST", "/triggers/t/press", {"event_id": "e"}, 404)
    await hub("DELETE", f"/scenes/movie?revision={scene['revision']}")


async def test_a_login_is_never_shown_and_never_moves_to_another_address(hub: Hub):
    connected = changed(_setup(), "devices.2.connection", LINK)
    saved = await hub.save_setup(connected, logins={"bk": {"user": "Admin", "password": "hunter2"}})
    assert saved["logins"] == ["bk"] and "hunter2" not in json.dumps(saved)
    assert "hunter2" not in (hub.folder / "multi_matrix" / "installation.json").read_text(encoding="utf-8")
    assert (await hub.save_setup(changed(connected, "devices.0.name", "PC")))["logins"] == ["bk"]
    moved = await hub.save_setup(changed(connected, "devices.2.connection.host", "192.168.9.10"))
    assert moved["logins"] == []


async def test_a_single_time_that_is_over_shows_no_next_time_in_another_zone(hub: Hub):
    await hub.save("scene", SCENE)
    await hub.save("trigger", {**TRIGGER, "when": {"kind": "once", "date": "2026-06-15", "time": "12:30"}})
    hub.now = NOW + timedelta(minutes=30)
    await hub.service._scheduler.tick()
    await hub.service._scheduler.wait_for_runs()
    await hub.save_setup({**_setup(), "time_zone": "America/New_York"})
    assert [item["next_run_at"] for item in await hub("GET", "/triggers")] == [None]


async def test_a_login_does_not_come_back_with_its_old_address(hub: Hub):
    connected = changed(_setup(), "devices.2.connection", LINK)
    await hub.save_setup(connected, logins={"bk": {"user": "Admin", "password": "hunter2"}})
    await hub.save_setup(changed(connected, "devices.2.connection.host", "192.168.9.10"))
    assert (await hub.save_setup(connected))["logins"] == []
    assert "hunter2" not in (hub.folder / "multi_matrix" / "logins.json").read_text(encoding="utf-8")


async def test_a_new_password_needs_the_last_revision_too(hub: Hub):
    connected = changed(_setup(), "devices.2.connection", LINK)
    seen = (await hub.save_setup(connected))["revision"]
    first = {"revision": seen, "setup": connected, "logins": {"bk": {"user": "Admin", "password": "first"}}}
    await hub("PUT", "/setup", first)
    second = {**first, "logins": {"bk": {"user": "Admin", "password": "second"}}}
    assert (await hub("PUT", "/setup", second, 409))["code"] == "conflict"


async def _logins_after_a_restart(hub: Hub, copy_to: Path) -> list[str | None]:
    """What the drivers of a new hub get that starts from the files as they are now."""
    copy_to.mkdir()
    for name in ("installation.json", "logins.json"):
        shutil.copy(hub.folder / "multi_matrix" / name, copy_to / name)
    (copy_to / multi_matrix.START_WITHOUT_RECORDS).touch()
    used: list[str | None] = []

    def driver(link: Link, login: Login | None) -> Any:
        used.append(login.password if login else None)
        raise OSError("no matrix in this test")

    service = MultiMatrix(copy_to, driver=driver)
    await service.start()
    async with asyncio.timeout(5):
        while not used:
            await asyncio.sleep(0.01)
    await service.stop()
    return used[:1]


async def test_a_crash_between_the_two_files_mixes_no_login_with_another_setup(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    connected = changed(_setup(), "devices.2.connection", LINK)
    await hub.save_setup(connected, logins={"bk": {"user": "Admin", "password": "old"}})
    write = multi_matrix.atomic_write_json

    def broken(path: Path, document: Any, **more: Any) -> Any:
        if path.name == "installation.json":
            raise OSError("the power went off")
        return write(path, document, **more)

    monkeypatch.setattr(multi_matrix, "atomic_write_json", broken)
    await hub.save_setup(connected, 503, logins={"bk": {"user": "Admin", "password": "new"}})
    assert await _logins_after_a_restart(hub, tmp_path / "crashed") == ["old"]


async def test_a_login_of_a_failed_save_never_comes_into_use(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
):
    connected = changed(_setup(), "devices.2.connection", LINK)
    await hub.save_setup(connected)
    write = multi_matrix.atomic_write_json

    def broken(path: Path, document: Any, **more: Any) -> Any:
        if path.name == "installation.json":
            raise OSError("disk full")
        return write(path, document, **more)

    monkeypatch.setattr(multi_matrix, "atomic_write_json", broken)
    await hub.save_setup(connected, 503, logins={"bk": {"user": "Admin", "password": "new"}})
    monkeypatch.setattr(multi_matrix, "atomic_write_json", write)
    await hub.save_setup(connected)  # gets the number that the failed one had
    assert await _logins_after_a_restart(hub, tmp_path / "later") == [None]


async def test_a_caller_that_goes_away_during_a_save_loses_no_change(hub: Hub, monkeypatch: pytest.MonkeyPatch):
    write = multi_matrix.atomic_write_json
    begun, go_on = threading.Event(), threading.Event()

    def slow(*args: Any, **more: Any) -> Any:
        begun.set()
        assert go_on.wait(5)
        return write(*args, **more)

    monkeypatch.setattr(multi_matrix, "atomic_write_json", slow)
    first = asyncio.create_task(hub.service.save_scene(SCENE, None))
    assert await asyncio.to_thread(begun.wait, 5)
    first.cancel()
    await asyncio.wait({first})
    second = asyncio.create_task(hub.service.save_scene({**SCENE, "scene_id": "second"}, None))
    await asyncio.sleep(0.05)
    go_on.set()
    await second
    assert [item["scene"]["scene_id"] for item in await hub("GET", "/scenes")] == ["movie", "second"]
    saved = json.loads((hub.folder / "multi_matrix" / "installation.json").read_text(encoding="utf-8"))
    assert sorted(saved["scenes"]) == ["movie", "second"]


async def test_a_failed_write_changes_nothing(hub: Hub, monkeypatch: pytest.MonkeyPatch):
    before = await hub("GET", "/scenes")

    def full(*_: Any, **__: Any) -> bool:
        raise OSError("disk full: C:/secret/path")

    monkeypatch.setattr(multi_matrix, "atomic_write_json", full)
    answer = await hub.save("scene", SCENE, None, 503)
    assert answer["code"] == "storage" and "secret" not in answer["error"]
    assert await hub("GET", "/scenes") == before


async def test_a_schedule_shows_its_next_time_in_the_zone_of_the_hub(hub: Hub):
    await hub.save("scene", SCENE)
    weekly = {**TRIGGER, "when": {"kind": "weekly", "days": [0], "time": "13:00"}}
    saved = await hub.save("trigger", weekly)
    assert saved["next_run_at"] == "2026-06-15T13:00:00+00:00"
    await hub.save_setup({**_setup(), "time_zone": "America/New_York"})
    assert (await hub("GET", "/triggers"))[0]["next_run_at"] == "2026-06-15T17:00:00+00:00"
    off = await hub.save("trigger", {**weekly, "enabled": False}, saved["revision"])
    assert off["next_run_at"] is None and off["trigger"]["enabled"] is False
    await hub("POST", "/triggers/t/press", {"event_id": "e"}, 409)


async def test_a_time_is_only_saved_in_the_zone_that_the_user_saw(hub: Hub):
    await hub.save("scene", SCENE)
    daily = {**TRIGGER, "when": {"kind": "weekly", "days": [0], "time": "07:00"}}
    body = {"revision": None, "trigger": daily, "time_zone": "America/Denver"}
    assert (await hub("PUT", "/triggers/t", body, 409))["details"] == {"reason": "time_zone", "time_zone": "UTC"}
    assert await hub("GET", "/triggers") == []
    await hub("PUT", "/triggers/t", {**body, "time_zone": "UTC"})


async def test_a_new_time_zone_never_runs_a_time_that_was_already_over(hub: Hub):
    """12:30 in New York is 16:30 UTC. At 17:00 UTC the zone changes to UTC, where 12:30 is long over."""
    await hub.save("scene", SCENE)
    await hub.save_setup({**_setup(), "time_zone": "America/New_York"})
    await hub.save("trigger", {**TRIGGER, "when": {"kind": "once", "date": "2026-06-15", "time": "12:30"}})
    hub.now = NOW + timedelta(hours=2)
    await hub.save_setup(_setup())
    await hub.service._scheduler.tick()
    assert await hub("GET", "/triggers/t/history") == []


async def test_a_client_is_held_to_its_own_devices_and_runs(hub: Hub):
    key = await (await hub.client.post("/api/auth/api-keys", json={"name": "Tablet"})).json()
    key_id, token = key["id"], key["key"]
    await hub.save("scene", SCENE)
    await hub.save_setup({**_setup(), "clients": [{"client_id": key_id, "device_ids": []}]})
    headers = {"X-API-Key": token}
    refused = await hub("POST", "/scenes/movie/run", {"idempotency_key": "k"}, 409, headers=headers)
    assert refused["code"] == "policy_rejected"
    started = await hub("POST", "/scenes/movie/run", {"idempotency_key": "k"}, 202)
    await hub("GET", f"/runs/{started['run_id']}", None, 404, headers=headers)
    await hub("POST", f"/runs/{started['run_id']}/cancel", None, 404, headers=headers)
    assert (await hub("GET", f"/runs/{started['run_id']}"))["run_id"] == started["run_id"]


async def test_a_client_presses_only_what_stays_on_its_devices_and_sees_only_its_runs(hub: Hub):
    keys = [await (await hub.client.post("/api/auth/api-keys", json={"name": name})).json() for name in ("A", "B")]
    none, matrix = ({"X-API-Key": key["key"]} for key in keys)
    await hub.save("scene", SCENE)
    await hub.save("trigger", TRIGGER)
    await hub.save_setup({**_setup(), "clients": [
        {"client_id": keys[0]["id"], "device_ids": []}, {"client_id": keys[1]["id"], "device_ids": ["bk"]},
    ]})
    refused = await hub("POST", "/triggers/t/press", {"event_id": "e"}, 409, headers=none)
    assert refused["code"] == "policy_rejected" and await hub("GET", "/triggers/t/history") == []
    assert (await hub("POST", "/triggers/t/press", {"event_id": "e"}, headers=matrix))["run"]
    [full] = await hub("GET", "/triggers/t/history")
    assert full["run"]
    for headers in (none, matrix):  # the run belongs to the operator, who saved the trigger
        assert await hub("GET", "/triggers/t/history", headers=headers) == [{**full, "detail": "", "run": None}]
    own = {**TRIGGER, "trigger_id": "own"}
    await hub.service.save_trigger(own, None, keys[1]["id"])
    await hub("POST", "/triggers/own/press", {"event_id": "e"}, headers=matrix)
    assert (await hub("GET", "/triggers/own/history", headers=matrix))[0]["run"]
    assert (await hub("GET", "/triggers/own/history", headers=none))[0]["run"] is None


async def test_an_unknown_key_is_nobody_and_a_limited_key_changes_nothing(hub: Hub):
    key = await (await hub.client.post("/api/auth/api-keys", json={"name": "Tablet"})).json()
    limited = {"X-API-Key": key["key"]}
    scene = await hub.save("scene", SCENE)
    new = {"revision": scene["revision"], "scene": {**SCENE, "name": "Film"}}
    await hub.save_setup({**_setup(), "clients": [{"client_id": key["id"], "device_ids": ["bk"]}]})
    assert (await hub("PUT", "/scenes/movie", new, 403, headers=limited))["code"] == "not_allowed"
    await hub("DELETE", f"/scenes/movie?revision={scene['revision']}", None, 403, headers=limited)
    await hub("PUT", "/triggers/t", {"revision": None, "trigger": TRIGGER}, 403, headers=limited)
    await hub("POST", "/devices/identify", {"host": "192.168.9.9", "port": 443}, 403, headers=limited)
    await hub("GET", "/scenes", headers=limited)
    await hub("POST", "/scenes/movie/run", {"idempotency_key": "k"}, 202, headers=limited)
    for wrong in ({"headers": {"X-API-Key": key["key"][:-1]}}, {"params": {"key": "x"}}):
        for method, path, body in (("GET", "/scenes", None), ("PUT", "/scenes/movie", new),
                                   ("POST", "/scenes/movie/run", {"idempotency_key": "k2"})):
            assert (await hub(method, path, body, 401, **wrong))["code"] == "unknown_key"
    await hub.save_setup(_setup())  # not limited any more
    await hub("PUT", "/scenes/movie", new, headers=limited)


@pytest.mark.parametrize("limited", [False, True], ids=["the operator", "a client with limits"])
async def test_a_press_with_a_preview_runs_nothing_else(hub: Hub, limited: bool):
    headers = {}
    if limited:  # the trigger belongs to the operator all the same
        key = await (await hub.client.post("/api/auth/api-keys", json={"name": "Tablet"})).json()
        await hub.save_setup({**_setup(), "clients": [{"client_id": key["id"], "device_ids": ["bk"]}]})
        headers = {"X-API-Key": key["key"]}
    other = {**SCENE, "scene_id": "other", "name": "Other", "steps": [
        {"kind": "route", "device_id": "bk", "source_port_id": "in1", "destination_port_id": "out2"}]}
    for scene in (SCENE, other):
        await hub.save("scene", scene)
    saved = await hub.save("trigger", TRIGGER)
    digest = (await hub("POST", "/scenes/movie/preview", headers=headers))["digest"]

    async def press(event_id: str) -> dict[str, Any]:
        return await hub("POST", "/triggers/t/press", {"event_id": event_id, "preview_digest": digest}, headers=headers)

    first = await press("1")
    assert first["run"]["scene_id"] == "movie"
    await hub.save("trigger", {**TRIGGER, "scene_id": "other"}, saved["revision"])
    ended = await press("2")
    assert (ended["state"], ended["outcome"], ended["run"]) == ("refused", "policy_rejected", None)
    assert "preview is out of date" in ended["detail"]
    assert await press("1") == first and await press("2") == ended


async def test_a_repeated_run_for_a_presser_finds_its_receipt(hub: Hub):
    await hub.save_setup({**_setup(), "clients": [{"client_id": "tablet", "device_ids": ["bk"]}]})
    await hub.save("scene", SCENE)
    runner, key = hub.service._runner, ReceiptKey(hub.service.installation_id, "operator", "k")
    digest = (await runner.preview("movie", "tablet")).request_digest
    first = await runner.run("movie", key, pressed_by="tablet", expected_digest=digest)
    assert await runner.run("movie", key, pressed_by="tablet", expected_digest=digest) == first


async def test_a_scene_that_is_changed_after_the_press_is_checked_as_it_runs(hub: Hub, monkeypatch: pytest.MonkeyPatch):
    key = await (await hub.client.post("/api/auth/api-keys", json={"name": "Tablet"})).json()
    setup = _setup()
    setup["devices"].append({**setup["devices"][2], "device_id": "bk2", "name": "Other"})
    await hub.save_setup({**setup, "clients": [{"client_id": key["id"], "device_ids": ["bk"]}]})
    scene = await hub.save("scene", SCENE)
    await hub.save("trigger", TRIGGER)
    observe = hub.service._runner._observe

    async def meanwhile(own: frozenset[str]) -> Any:
        await hub.service.save_scene({**SCENE, "scope": "global", "device_ids": ["bk", "bk2"]}, scene["revision"])
        return await observe(own)

    monkeypatch.setattr(hub.service._runner, "_observe", meanwhile)
    ended = await hub("POST", "/triggers/t/press", {"event_id": "e"}, headers={"X-API-Key": key["key"]})
    assert (ended["state"], ended["outcome"], ended["run"]) == ("refused", "policy_rejected", None)


@pytest.mark.parametrize(("name", "content"), [
    ("installation.json", '{"half'), ("logins.json", '{"half'), ("logins.json", "[]"), ("logins.json", "{}"),
    ("logins.json", '{"0": {}, "bk": {"password": "hunter2"}}'),
])
async def test_a_file_that_is_damaged_or_does_not_fit_is_named_and_left_alone(
    hub: Hub, tmp_path: Path, name: str, content: str,
):
    folder = tmp_path / "copy"
    folder.mkdir()
    shutil.copy(hub.folder / "multi_matrix" / "installation.json", folder)
    (folder / name).write_text(content, encoding="utf-8")
    with pytest.raises(DocumentError, match=re.escape(name)) as refused:
        await MultiMatrix(folder).start()
    assert "hunter2" not in str(refused.value) and "backup of the whole folder" in str(refused.value)
    assert (folder / name).read_text(encoding="utf-8") == content


async def test_live_history_loss_cannot_recreate_the_store(tmp_path: Path):
    service = MultiMatrix(tmp_path)
    await service.start()
    path = tmp_path / "occurrences.sqlite3"
    try:
        await asyncio.to_thread(path.unlink)
        with pytest.raises(OccurrenceStoreError):
            await asyncio.to_thread(service._occurrences.history)
        assert not path.exists()
    finally:
        await service.stop()
    with pytest.raises(DocumentError, match="occurrences.sqlite3: is missing"):
        await MultiMatrix(tmp_path).start()


@pytest.mark.parametrize("damage", ["empty", "foreign", "partial"])
def test_damaged_history_is_never_reinitialized(tmp_path: Path, damage: str):
    path = tmp_path / "history #1.db"
    if damage == "partial":
        OccurrenceStore(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE used_once")
    elif damage == "foreign":
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE other (id INTEGER)")
    else:
        path.touch()
    before = path.read_bytes()
    with pytest.raises(OccurrenceStoreError):
        OccurrenceStore(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("trigger_first", [False, True])
async def test_trigger_named_api_and_direct_request_have_independent_receipts(hub: Hub, trigger_first: bool):
    await hub.save("scene", SCENE)
    await hub.save("trigger", {**TRIGGER, "trigger_id": "api"})

    async def run(press: bool) -> str:
        if press:
            return (await hub("POST", "/triggers/api/press", {"event_id": "42"}))["run"]["run_id"]
        return (await hub("POST", "/scenes/movie/run", {"idempotency_key": "event:42"}, 202))["run_id"]

    first = await run(trigger_first)
    async with asyncio.timeout(5):
        while not (await hub("GET", f"/runs/{first}"))["finished"]:
            await asyncio.sleep(0.01)
    second = await run(not trigger_first)
    assert first != second
    assert await run(trigger_first) == first
    assert await run(not trigger_first) == second


async def test_unrepresentable_local_time_is_refused_before_saving(hub: Hub):
    await hub.save("scene", SCENE)
    await hub.save_setup({**_setup(), "time_zone": "America/Denver"})
    trigger = {**TRIGGER, "when": {"kind": "once", "date": "9999-12-31", "time": "23:30"}}
    await hub.save("trigger", trigger, status=422)
    assert not await hub.service.triggers()
    await hub.save_setup({**_setup(), "time_zone": "UTC"})
    await hub.save("trigger", trigger)
    await hub.save_setup({**_setup(), "time_zone": "America/Denver"}, status=422)
    assert (await hub.service.triggers())[0]["next_run_at"].startswith("9999")


@pytest.mark.parametrize("lost", ["scene_journal.sqlite3", "occurrences.sqlite3"])
async def test_lost_records_stop_the_start_until_a_person_decides(tmp_path: Path, lost: str):
    async def start() -> None:
        service = MultiMatrix(tmp_path)
        await service.start()
        await service.stop()

    await start()
    word = tmp_path / multi_matrix.START_WITHOUT_RECORDS
    for _ in range(2):  # the word counts for one start
        (tmp_path / lost).unlink()
        for _ in range(2):
            with pytest.raises(DocumentError, match=f"{re.escape(lost)}: is missing"):
                await start()
            assert not (tmp_path / lost).exists()
        word.touch()
        await start()
        assert (tmp_path / lost).exists() and not word.exists()
    word.touch()
    await start()  # and it is not kept for a later loss
    assert not word.exists()


async def test_a_first_start_that_broke_off_is_not_taken_for_a_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with monkeypatch.context() as patch:
        patch.setattr(multi_matrix, "OccurrenceStore", None)  # the hub ends after the journal was made
        with pytest.raises(TypeError):
            await MultiMatrix(tmp_path).start()
    service = MultiMatrix(tmp_path)
    await service.start()
    await service.stop()
    assert (tmp_path / "installation.json").exists()


@pytest.mark.parametrize("said", [None, False, "true", 1])
async def test_a_block_goes_only_with_the_word_that_the_command_cannot_arrive(hub: Hub, said: Any):
    body = {"port_id": "out1", "run_id": "r", "step_id": "1", "reason": "it shows the PC"}
    await hub("POST", "/devices/bk/release", body if said is None else {**body, "command_cannot_arrive": said}, 400)


def test_the_test_stack_forgets_the_login_of_a_real_matrix(monkeypatch: pytest.MonkeyPatch):
    for name in ("OREI_USER", "OREI_PASSWORD", "MATRIX_HOST", "MATRIX_PASSWORD", "UC_CONFIG_HOME",
                 "ADMIN_PIN", "CONTROL_PIN", "API_KEY", "CONTROL_API_KEY", "FLIC_ENABLED", "HA_DISCOVERY_ENABLED",
                 "ALLOWED_HOSTS", "CORS_ALLOWED_ORIGINS", "REST_API_PORT"):
        monkeypatch.setenv(name, "real")
    multi_matrix_stack.forget_real_matrix()
    assert "real" not in os.environ.values()


async def test_a_used_key_is_refused_for_another_scene(hub: Hub):
    await hub.save("scene", SCENE)
    await hub.save("scene", {**SCENE, "scene_id": "other"})
    await hub("POST", "/scenes/movie/run", {"idempotency_key": "k"}, 202)
    answer = await hub("POST", "/scenes/other/run", {"idempotency_key": "k"}, 409)
    assert answer["code"] == "idempotency_conflict"


@pytest.mark.parametrize(("method", "path", "body", "status"), [
    ("PUT", "/setup", {"setup": {}}, 400),
    ("PUT", "/setup", [], 400),
    ("PUT", "/scenes/movie", {"revision": None, "scene": {**SCENE, "scene_id": "other"}}, 400),
    ("PUT", "/scenes/movie", {"revision": None, "scene": 5}, 422),
    ("PUT", "/triggers/t", {"revision": None, "trigger": 5}, 422),
    ("POST", "/preview", {"scene": 5}, 422),
    ("POST", "/scenes/movie/run", {"idempotency_key": "k"}, 404),
    ("POST", "/scenes/movie/run", {"idempotency_key": ""}, 400),
    ("POST", "/scenes/movie/run", {"idempotency_key": "k" * 201}, 400),
    ("POST", "/scenes/movie/run", {"idempotency_key": "k", "force": True}, 400),
    ("POST", "/runs/nothing/cancel", None, 404),
    ("POST", "/triggers/t/press", {"event_id": "e"}, 404),
    ("POST", "/devices/identify", {"host": "169.254.169.254", "port": 443}, 400),
    ("POST", "/devices/identify", {"host": 5, "port": 443}, 400),
    ("POST", "/devices/bk/release", {"port_id": "out1", "run_id": "r", "step_id": "1", "reason": "checked",
                                        "command_cannot_arrive": True}, 404),
    ("POST", "/devices/B K/release", {"port_id": "out1", "run_id": "r", "step_id": "1", "reason": "checked",
                                        "command_cannot_arrive": True}, 404),
])
async def test_a_bad_request_gets_a_clear_answer(hub: Hub, method: str, path: str, body: Any, status: int):
    answer = await hub(method, path, body, status)
    assert answer["success"] is False and answer["error"] and answer["code"]


def test_changes_need_admin_and_runs_need_control():
    levels = {
        ("GET", "/setup"): None, ("POST", "/preview"): None, ("POST", "/scenes/a/preview"): None,
        ("POST", "/scenes/a/run"): "control", ("POST", "/runs/a/cancel"): "control",
        ("POST", "/triggers/a/press"): "control", ("PUT", "/setup"): "admin", ("PUT", "/scenes/run"): "admin",
        ("DELETE", "/scenes/preview"): "admin", ("PUT", "/triggers/press"): "admin",
        ("POST", "/devices/identify"): "admin", ("POST", "/devices/a/release"): "admin", ("POST", "/new"): "admin",
    }
    assert {case: route_level(case[0], API + case[1]) for case in levels} == levels


async def test_a_hub_without_it_says_so(tmp_path: Path):
    async with TestClient(TestServer(create_rest_app(data_dir=tmp_path))) as client:
        state = await (await client.get(API)).json()
        assert state["data"]["enabled"] is False and "bk-808" in state["data"]["models"]
        assert (await client.get(f"{API}/scenes")).status == 503
        page = await client.get("/ui/multi-matrix")
        assert page.status == 200 and "All matrices" in await page.text()


async def test_a_damaged_file_is_never_overwritten(tmp_path: Path):
    path = tmp_path / "installation.json"
    path.write_text('{"schema_version": 1, "half": ', encoding="utf-8")
    service = MultiMatrix(tmp_path)
    with pytest.raises(ValueError):
        await service.start()
    await service.stop()
    assert not service.running and path.read_text(encoding="utf-8").endswith("half\": ")
