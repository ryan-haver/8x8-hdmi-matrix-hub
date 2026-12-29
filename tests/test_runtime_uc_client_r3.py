"""Targeted R3 tests for typed `HubSnapshot` / `HubEvent` consumption and `HubClientLocal` contract in UC integration."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import ucapi

from hub.integrations.hub_client import HubEvent, HubSnapshot, SharedScenes
from hub.integrations.unfolded_circle import (
    UnfoldedCircleIntegration,
    bridge,
    config_from_env,
)
from tools.uc_remote_sim import UcRemoteSim


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class _ExtendedHubSnapshot(HubSnapshot):
    """Typed `HubSnapshot` carrying both existing `power` and R2 contract fields."""

    on: bool = True
    preset_names: dict[int, str] = field(default_factory=dict)
    favorite_presets: list[int] = field(default_factory=list)
    input_signals: Any = field(default_factory=list)
    output_displays: Any = field(default_factory=list)
    input_cables: Any = field(default_factory=list)
    output_cables: Any = field(default_factory=list)
    connection_state: str = "CONNECTED"
    catalog: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _make_typed_snapshot(*, connected: bool = True, on: bool = True) -> _ExtendedHubSnapshot:
    return _ExtendedHubSnapshot(
        connected=connected,
        power=on,
        on=on,
        routing=[1, 2, 3, 4, 5, 6, 7, 8],
        input_names={
            1: "Apple TV",
            2: "Chromecast",
            3: "Blu-ray",
            4: "Switch",
            5: "PC",
            6: "PS5",
            7: "Camera",
            8: "Guest HDMI",
        },
        output_names={
            1: "Living Room TV",
            2: "Bedroom TV",
            3: "Kitchen",
            4: "Office",
            5: "Patio",
            6: "Den",
            7: "Gym",
            8: "Rec Room",
        },
        preset_names={
            1: "Apple TV Everywhere",
            2: "Movie Night",
            3: "PS5",
            4: "Preset 4",
            5: "Preset 5",
            6: "Preset 6",
            7: "Preset 7",
            8: "Preset 8",
        },
        favorite_presets=[1, 2],
        input_signals=[1, 1, 0, 0, 1, 1, 0, 0],
        output_displays=[1, 1, 1, 0, 0, 1, 0, 0],
        input_cables=[1, 1, 1, 0, 1, 1, 0, 0],
        output_cables=[1, 1, 1, 0, 0, 1, 0, 0],
        connection_state="CONNECTED" if connected else "BACKOFF",
        catalog={
            "profiles": [
                {"id": "movie", "name": "Movie Profile", "password_protected": False},
                {"id": "parental", "name": "Parental Profile", "password_protected": True},
            ],
            "scenes": [
                {"id": "night", "name": "Night Scene", "password_protected": False},
                {"id": "locked_scene", "name": "Locked Scene", "requires_pin": True},
            ],
            "macros": [{"id": "warmup", "name": "Warmup"}],
            "shortcuts": [{"id": "mute_all", "name": "Mute All"}],
        },
    )


class _TypedHubClientFake:
    """Structural `HubClientLocal` test double emitting typed `HubSnapshot` and `HubEvent`."""

    def __init__(self) -> None:
        self.state = _make_typed_snapshot()
        self.subscribers: list[Any] = []
        self.switch = AsyncMock(return_value=True)
        self.recall_preset = AsyncMock(return_value=True)
        self.power = AsyncMock(return_value=True)
        self.send_cec = AsyncMock(return_value=True)
        self.run_action = AsyncMock(side_effect=self._run_action)

    @property
    def connected(self) -> bool:
        return self.state.connected

    async def snapshot(self) -> HubSnapshot:
        return self.state

    def subscribe(self, callback: Any) -> Any:
        self.subscribers.append(callback)
        return lambda: self.subscribers.remove(callback) if callback in self.subscribers else None

    def emit(self, kind: str, data: dict[str, Any]) -> None:
        ev = HubEvent(kind=kind, data=data)
        for cb in list(self.subscribers):
            cb(ev)

    async def _run_action(self, kind: str, action_id: str | int, *, pin: str | None = None) -> dict[str, Any]:
        if str(action_id) in ("parental", "locked_scene", "runner_only_locked") and not pin:
            return {"success": False, "data": None, "error": "Passcode required", "status": 403}
        return {"success": True, "data": {"id": action_id}, "error": None, "status": 200}


async def test_typed_hub_snapshot_and_events_drive_uc_entities_and_runner_pin_checks(tmp_path: Path) -> None:
    port = _free_port()
    (tmp_path / "config_state.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 443}),
        encoding="utf-8",
    )
    cfg = config_from_env(
        {
            "UC_ENABLED": "true",
            "UC_INTEGRATION_HTTP_PORT": str(port),
            "UC_INTEGRATION_INTERFACE": "127.0.0.1",
            "UC_DISABLE_MDNS_PUBLISH": "true",
            "DATA_DIR": str(tmp_path),
        }
    )
    hub = _TypedHubClientFake()
    integration = UnfoldedCircleIntegration(cfg)

    await integration.start(hub)
    try:
        async with UcRemoteSim(f"ws://127.0.0.1:{port}") as remote:
            available = {e["entity_id"]: e for e in await remote.get_available_entities()}
            assert len(available) == 74
            assert available["button.preset_1"]["name"] == {"en": "Apple TV Everywhere"}
            assert available["button.preset_3"]["name"] == {"en": "PS5"}

            pages = {
                p["page_id"]: [(i["text"], i["command"]["cmd_id"]) for i in p["items"]]
                for p in available["remote.orei_matrix"]["options"]["user_interface"]["pages"]
            }
            assert pages["orei_matrix_favourites"] == [
                ("Apple TV Everywhere", "PRESET_1"),
                ("Movie Night", "PRESET_2"),
            ]

            await remote.subscribe_events(
                [
                    "switch.matrix_power",
                    "media_player.output_1",
                    "sensor.input_1_signal",
                    "sensor.output_1_connected",
                    "remote.orei_matrix",
                ]
            )
            states = {s["entity_id"]: s["attributes"] for s in await remote.get_entity_states()}
            assert states["switch.matrix_power"]["state"] == "ON"
            assert states["media_player.output_1"]["source"] == "Apple TV"
            assert states["sensor.input_1_signal"]["value"] == "Active"
            assert states["sensor.output_1_connected"]["value"] == "Connected"

            # Unprotected profile succeeds; PIN-protected profile is rejected by projector AND by runner check
            assert (await remote.remote_send_cmd("remote.orei_matrix", "PROFILE_movie"))["code"] == 200
            assert (await remote.remote_send_cmd("remote.orei_matrix", "PROFILE_parental"))["code"] == 400
            # Even if an action was not in projector's blocked set, runner PIN rejection returns 400
            assert (await remote.remote_send_cmd("remote.orei_matrix", "PROFILE_runner_only_locked"))["code"] == 400

            # Live HubEvent("names") updates available entities and subscribed media_player in place
            since = remote.mark()
            hub.emit("names", {"inputs": {3: "Xbox Series X"}, "outputs": {1: "Cinema TV"}})
            await remote.wait_event(
                "entity_change",
                lambda d: d["entity_id"] == "media_player.output_1"
                and "Xbox Series X" in d["attributes"].get("source_list", []),
                since=since,
                timeout=3.0,
            )
            available_after = {e["entity_id"]: e for e in await remote.get_available_entities()}
            assert available_after["remote.input_3_cec"]["name"] == {"en": "Xbox Series X CEC"}
            assert available_after["media_player.output_1"]["name"] == {"en": "Cinema TV"}
            assert (await remote.select_source("media_player.output_1", "Xbox Series X"))["code"] == 200
            hub.switch.assert_awaited_with(3, 1)

            # Live HubEvent("presets") updates preset button names and favourites page in place
            hub.emit(
                "presets",
                {
                    "preset_names": {1: "Apple TV Everywhere", 2: "Movie Night", 3: "Game Night"},
                    "favorite_presets": [1, 2, 3],
                },
            )
            avail_presets = {e["entity_id"]: e for e in await remote.get_available_entities()}
            assert avail_presets["button.preset_3"]["name"] == {"en": "Game Night"}
            fav_items = avail_presets["remote.orei_matrix"]["options"]["user_interface"]["pages"][0]["items"]
            assert [(i["text"], i["command"]["cmd_id"]) for i in fav_items] == [
                ("Apple TV Everywhere", "PRESET_1"),
                ("Movie Night", "PRESET_2"),
                ("Game Night", "PRESET_3"),
            ]

            # Outage and recovery via HubEvent("connection")
            since_outage = remote.mark()
            hub.state.connected = False
            hub.state.connection_state = "BACKOFF"
            hub.emit("connection", {"connected": False, "state": "BACKOFF"})
            await remote.wait_event(
                "entity_change",
                lambda d: d["entity_id"] == "remote.orei_matrix" and d["attributes"].get("state") == "UNAVAILABLE",
                since=since_outage,
                timeout=3.0,
            )
            assert (await remote.get_device_state())["msg_data"]["state"] == "ERROR"
            assert (await remote.select_source("media_player.output_1", "Apple TV"))["code"] == 503

            since_rec = remote.mark()
            hub.state.connected = True
            hub.state.connection_state = "CONNECTED"
            hub.emit("connection", {"connected": True, "state": "CONNECTED"})
            await remote.wait_event(
                "device_state",
                lambda d: d.get("state") == "CONNECTED",
                since=since_rec,
                timeout=3.0,
            )
            assert (await remote.get_device_state())["msg_data"]["state"] == "CONNECTED"
    finally:
        await integration.stop()


class _HubWithSharedScenes(_TypedHubClientFake):
    """``hold_snapshot`` and ``hold_shared`` keep a reading waiting; ``reading`` names the ones that began."""

    def __init__(self) -> None:
        super().__init__()
        self.shared = SharedScenes([], [])
        self.broken = False
        self.hold_snapshot, self.hold_shared = asyncio.Event(), asyncio.Event()
        self.let_go()
        self.reading: asyncio.Queue[str] = asyncio.Queue()
        self.switched_off = asyncio.Event()

    def let_go(self) -> None:
        self.hold_snapshot.set()
        self.hold_shared.set()

    async def snapshot(self) -> HubSnapshot:
        if self.broken:
            raise ConnectionError("no answer")
        state = deepcopy(self.state)
        self.reading.put_nowait("snapshot")
        await self.hold_snapshot.wait()
        return state

    async def shared_scenes(self) -> SharedScenes:
        shared, held = self.shared, self.hold_shared  # as they are when the reading begins
        self.reading.put_nowait("shared")
        await held.wait()
        if shared is None:
            self.switched_off.set()
        return shared

    async def reads(self, what: str) -> None:
        """Wait until the next reading of this kind has begun."""
        async with asyncio.timeout(5):
            while await self.reading.get() != what:
                pass

    def link(self, connected: bool) -> None:
        self.state.connected = connected
        self.state.connection_state = "CONNECTED" if connected else "BACKOFF"
        self.emit("connection", {"connected": connected, "state": self.state.connection_state})


@asynccontextmanager
async def _attached(tmp_path: Path, hub: _HubWithSharedScenes) -> Any:
    port = _free_port()
    (tmp_path / "config_state.json").write_text(json.dumps({"host": "127.0.0.1", "port": 443}), encoding="utf-8")
    integration = UnfoldedCircleIntegration(config_from_env({
        "UC_ENABLED": "true", "UC_INTEGRATION_HTTP_PORT": str(port), "UC_INTEGRATION_INTERFACE": "127.0.0.1",
        "UC_DISABLE_MDNS_PUBLISH": "true", "DATA_DIR": str(tmp_path)}))
    await integration.start(hub)
    try:
        async with UcRemoteSim(f"ws://127.0.0.1:{port}") as remote:
            await remote.attach()
            yield remote
    finally:
        async with asyncio.timeout(10):  # also while a reading is held
            await integration.stop()


@asynccontextmanager
async def _matrix_away(tmp_path: Path, hub: _HubWithSharedScenes) -> Any:
    """A Remote that knows that the matrix is away, and a scene that it does not know yet."""
    async with _attached(tmp_path, hub) as remote:
        since = remote.mark()
        hub.link(False)
        await remote.wait_event("device_state", lambda d: d["state"] == "ERROR", since=since)
        hub.shared = SharedScenes([{"id": "pc", "name": "PC"}], [])
        while not hub.reading.empty():
            hub.reading.get_nowait()
        yield remote


async def _states(remote: UcRemoteSim, since: float) -> list[str]:
    await remote.get_driver_version()  # everything sent until now has arrived
    return remote.device_states(since)


async def _connected(remote: UcRemoteSim, since: float) -> set[str]:
    """What a Remote can list as soon as it hears CONNECTED."""
    await remote.wait_event("device_state", lambda d: d["state"] == "CONNECTED", since=since)
    return {entity["entity_id"] for entity in await remote.get_available_entities()}


async def _listed(remote: UcRemoteSim) -> None:
    async with asyncio.timeout(10):
        while "button.shared_scene_pc" not in {e["entity_id"] for e in await remote.get_available_entities()}:
            await asyncio.sleep(0.02)


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """No limit ends a reading that a test holds."""
    monkeypatch.setattr(bridge, "SHARED_READ_LIMIT", 60)
    monkeypatch.setattr(bridge, "ANNOUNCE_LIMIT", 60)


@pytest.mark.parametrize("link", [[True], [True, False, True]], ids=["once", "twice"])
async def test_connected_is_announced_only_when_the_new_entities_can_be_listed(
    tmp_path: Path, patient: None, link: list[bool]
) -> None:
    hub = _HubWithSharedScenes()
    async with _matrix_away(tmp_path, hub) as remote:
        hub.hold_shared.clear()
        since = remote.mark()
        for connected in link:
            hub.link(connected)
        for _ in range(link.count(True)):
            await hub.reads("shared")
        assert "CONNECTED" not in await _states(remote, since)
        hub.let_go()
        assert "button.shared_scene_pc" in await _connected(remote, since)


async def test_an_older_reading_does_not_undo_a_disconnect(tmp_path: Path, patient: None) -> None:
    hub = _HubWithSharedScenes()
    async with _matrix_away(tmp_path, hub) as remote:
        hub.hold_snapshot.clear()
        since = remote.mark()
        hub.link(True)
        await hub.reads("snapshot")
        hub.link(False)
        hub.let_go()
        await hub.reads("shared")
        assert "CONNECTED" not in await _states(remote, since)
        assert (await remote.entity_state("remote.orei_matrix") or {})["state"] == "UNAVAILABLE"


@pytest.mark.parametrize("held", ["snapshot", "shared", "broken"])
async def test_connected_is_announced_also_when_the_reading_fails_or_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    hub = _HubWithSharedScenes()
    async with _matrix_away(tmp_path, hub) as remote:
        monkeypatch.setattr(bridge, "SHARED_READ_LIMIT", 0.05)
        monkeypatch.setattr(bridge, "ANNOUNCE_LIMIT", 0.05 if held == "snapshot" else 60)
        monkeypatch.setattr(bridge, "SHARED_REFRESH", 0.05)
        hub.broken = held == "broken"
        if held != "broken":
            getattr(hub, f"hold_{held}").clear()
        since = remote.mark()
        hub.link(True)
        await _connected(remote, since)
        hub.broken = False
        hub.let_go()

        await _listed(remote)  # it follows later


async def test_shared_scenes_follow_when_the_first_reading_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "SHARED_READ_LIMIT", 0.05)
    monkeypatch.setattr(bridge, "SHARED_REFRESH", 0.05)
    hub = _HubWithSharedScenes()
    hub.shared = SharedScenes([{"id": "pc", "name": "PC"}], [])
    hub.hold_shared.clear()
    async with _attached(tmp_path, hub) as remote:
        hub.let_go()
        await _listed(remote)


@pytest.mark.parametrize("first", ["older", "newer"])
@pytest.mark.parametrize("older_by", ["connect", "link"])
async def test_a_reading_that_overlaps_the_newest_one_neither_announces_nor_replaces_it(
    tmp_path: Path, patient: None, older_by: str, first: str
) -> None:
    hub = _HubWithSharedScenes()
    async with (_attached if older_by == "connect" else _matrix_away)(tmp_path, hub) as remote:
        hub.shared = SharedScenes([], [])
        while not hub.reading.empty():
            hub.reading.get_nowait()
        older = hub.hold_shared = asyncio.Event()
        since = remote.mark()
        if older_by == "connect":
            await remote.send_connect()
        else:
            hub.link(True)
        await hub.reads("shared")
        hub.shared = SharedScenes([{"id": "pc", "name": "PC"}], [])
        newer = hub.hold_shared = asyncio.Event()
        hub.link(False)
        hub.link(True)
        await hub.reads("shared")
        if first == "older":
            older.set()
            assert await _states(remote, since) == []
            newer.set()
            assert "button.shared_scene_pc" in await _connected(remote, since)
        else:
            newer.set()
            await _listed(remote)
            older.set()
            assert "button.shared_scene_pc" in await _connected(remote, since)


async def test_the_shared_scenes_are_no_longer_read_when_they_are_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "SHARED_REFRESH", 0.02)
    hub = _HubWithSharedScenes()
    async with _attached(tmp_path, hub):
        hub.shared = None  # type: ignore[assignment]
        await asyncio.wait_for(hub.switched_off.wait(), 5)
        while not hub.reading.empty():
            hub.reading.get_nowait()
        await asyncio.sleep(0.3)
        assert hub.reading.empty()


async def test_a_connect_while_connected_is_being_sent_gets_its_own_answer(
    tmp_path: Path, patient: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    send, sent, go_on = ucapi.IntegrationAPI.set_device_state, asyncio.Event(), asyncio.Event()

    async def slow(api: Any, state: Any) -> None:
        await send(api, state)
        if state == ucapi.DeviceStates.CONNECTED and not sent.is_set():
            sent.set()
            await go_on.wait()  # as if another Remote were slow to take it

    hub = _HubWithSharedScenes()
    async with _matrix_away(tmp_path, hub) as remote:
        monkeypatch.setattr(ucapi.IntegrationAPI, "set_device_state", slow)
        since = remote.mark()
        hub.link(True)
        await _connected(remote, since)
        await asyncio.wait_for(sent.wait(), 5)
        since = remote.mark()
        await remote.send_connect()
        assert "button.shared_scene_pc" in await _connected(remote, since)
        go_on.set()
