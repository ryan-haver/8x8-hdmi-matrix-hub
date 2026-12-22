"""Several matrices in one hub: what is saved, the connections, and the scenes that run on them.

This owns one installation and is what the REST API and the other clients call. It is
off unless ``MULTI_MATRIX_ENABLED`` is true. The rules are in
``docs/api/MULTI_MATRIX_API_V1.md`` and ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from _file_io import atomic_write_json
from orei_matrix import OreiMatrix, write_verdict

from ..domain.installation_document import (
    DocumentError,
    Link,
    Setup,
    digest,
    parse_scene,
    parse_setup,
    parse_trigger,
    unknown_reference,
)
from ..domain.scene_permissions import Authority
from ..domain.scene_runner import Installation, Runner
from ..domain.scene_triggers import Once, Trigger, TriggerScheduler, Weekly, next_occurrence
from ..domain.scene_types import (
    DeviceTransport,
    Fence,
    PortRef,
    Receipt,
    ReceiptKey,
    Scene,
    ScenePlan,
    TopologyDevice,
)
from ..persistence.occurrences import Occurrence, OccurrenceStore
from ..persistence.scene_journal import FileSceneJournal
from .bk808_transport import Bk808Transport, bound_to
from .device_sessions import DeviceSessions, SessionTiming

_LOG = logging.getLogger(__name__)

EMPTY_SETUP: dict[str, Any] = {
    "time_zone": "UTC",
    "devices": [],
    "connections": [],
    "policy": {"private_sources": [], "capture_inputs": [], "protected_inputs": []},
    "clients": [],
}


class ConflictError(Exception):
    """The saved state does not allow this change: somebody else changed it, or something still uses it."""


class NotFoundError(LookupError):
    """There is no such scene, trigger, run or device."""


@dataclass(frozen=True)
class Login:
    """For one address only. It is never sent to another one."""

    host: str
    port: int
    user: str
    password: str


@dataclass(frozen=True)
class _Target:
    """Everything a connection is made from. When any of it changes, the session is replaced."""

    device: TopologyDevice
    link: Link
    login: Login | None


@dataclass(frozen=True)
class _Saved:
    """One consistent state: the JSON as saved, and the same content as the engine's types."""

    document: dict[str, Any]
    setup: Setup
    scenes: Mapping[str, Scene]
    triggers: tuple[Trigger, ...]


class _Driver(OreiMatrix):
    """Scenes use the web interface only. The matrix has few Telnet connections, and others need them."""

    async def _connect_telnet(self) -> bool:
        return False


def open_driver(link: Link, login: Login | None) -> OreiMatrix:
    return _Driver(link.host, port=link.port, user=login.user if login else None,
                   password=login.password if login else None)


class MultiMatrix:
    """Every method that changes something saves it first and puts it into effect at once."""

    def __init__(
        self,
        folder: Path,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        driver: Callable[[Link, Login | None], OreiMatrix] = open_driver,
        timing: SessionTiming = SessionTiming(),
    ) -> None:
        self._folder = folder
        self._clock = clock
        self._driver = driver
        self._timing = timing
        self._saving = asyncio.Lock()
        self._targets: dict[str, tuple[str, _Target]] = {}
        self._by_endpoint: dict[str, _Target] = {}
        self._scheduler: TriggerScheduler
        self._scheduler_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------ start and stop

    async def start(self) -> None:
        """Load everything and connect. Raises when a file is damaged: then nothing is connected or overwritten."""
        self._logins = await asyncio.to_thread(self._load_logins)
        self._saved = await asyncio.to_thread(self._load)
        self._journal = await FileSceneJournal.open(self._folder / "scene_journal.sqlite3", self._clock)
        for receipt in await self._journal.recover():
            _LOG.warning("Scene run %s was broken off by the last stop of the hub", receipt.run_id)
        self._occurrences = await asyncio.to_thread(OccurrenceStore, self._folder / "occurrences.sqlite3")
        await asyncio.to_thread(self._occurrences.recover)
        self._sessions = DeviceSessions(self._open, self._verify, timing=self._timing)
        self._runner = Runner(self._installation, self._sessions, self._journal, self._clock)
        self._start_sessions()
        self._scheduler = TriggerScheduler(
            self.installation_id, lambda: self._saved.setup.zone, lambda: self._saved.triggers, self._runner,
            self._occurrences, self._clock, asyncio.sleep,
        )
        self._scheduler_task = asyncio.create_task(self._scheduler.serve(), name="multi_matrix_schedules")

    @property
    def running(self) -> bool:
        return self._scheduler_task is not None and not self._scheduler_task.done()

    async def stop(self) -> None:
        """No new run begins, the running ones stop before their next step, then the connections close."""
        if self._scheduler_task is None:
            return
        self._scheduler_task.cancel()
        await asyncio.wait({self._scheduler_task})
        await self._runner.stop()
        await self._scheduler.wait_for_runs()
        await self._sessions.close()

    def _load(self) -> _Saved:
        path = self._folder / "installation.json"
        if not path.exists():
            document = {"schema_version": 1, "installation_id": f"hub-{uuid4().hex[:12]}", "setup": EMPTY_SETUP,
                        "scenes": {}, "triggers": {}}
            self._folder.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, document)
        else:
            document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("schema_version") != 1:
            raise DocumentError("installation", "is not a file of this version")
        return _read(document)

    def _load_logins(self) -> dict[str, Login]:
        path = self._folder / "logins.json"
        if not path.exists():
            return {}
        return {device_id: Login(**login) for device_id, login in json.loads(path.read_text(encoding="utf-8")).items()}

    # --------------------------------------------------------- connections

    def _start_sessions(self) -> None:
        """Connect what is new or changed, and end what is gone. Everything else goes on undisturbed."""
        devices = {device.device_id: device for device in self._saved.setup.topology.devices}
        wanted = {
            device_id: _Target(devices[device_id], link, self._login_for(device_id, link))
            for device_id, link in self._saved.setup.links.items()
        }
        for device_id in self._targets.keys() - wanted.keys():
            endpoint, _ = self._targets.pop(device_id)
            del self._by_endpoint[endpoint]
            self._sessions.retire_soon(device_id)
        for device_id, target in wanted.items():
            known = self._targets.get(device_id)
            if known and known[1] == target:
                continue
            if known:
                del self._by_endpoint[known[0]]
            endpoint = uuid4().hex  # stands for exactly this target, so an old session never gets a new login
            self._targets[device_id] = (endpoint, target)
            self._by_endpoint[endpoint] = target
            self._sessions.start(device_id, endpoint)

    def _login_for(self, device_id: str, link: Link) -> Login | None:
        login = self._logins.get(device_id)
        return login if login and (login.host, login.port) == (link.host, link.port) else None

    def _open(self, device_id: str, endpoint: str) -> DeviceTransport:
        target = self._by_endpoint[endpoint]
        return Bk808Transport(target.device, self._driver(target.link, target.login), self._clock, write_verdict)

    async def _verify(self, device_id: str, endpoint: str, transport: DeviceTransport) -> bool:
        expected = self._by_endpoint[endpoint].link.hardware_address
        return await bound_to({device_id: expected})(device_id, endpoint, transport)

    async def identify(self, host: str, port: int, user: str | None, password: str | None) -> dict[str, Any]:
        """Which matrix answers at this address? Logs in and reads. It changes nothing and saves nothing."""
        login = Login(host, port, user, password) if user is not None and password is not None else None
        driver = self._driver(Link(host, port, ""), login)
        driver.auto_reconnect = False
        try:
            async with asyncio.timeout(15):
                info = await driver.get_device_info() if await driver.connect() else None
        except (TimeoutError, OSError, ValueError):
            info = None
        finally:
            await driver.disconnect()
        if not info or not info.get("macaddress"):
            return {"found": False, "problem": driver.login_failure or "other"}
        return {
            "found": True,
            "model_id": str(info.get("model", "")).lower(),
            "firmware": info.get("version"),
            "hardware_address": info["macaddress"],
        }

    async def devices(self) -> list[dict[str, Any]]:
        """The state of every device that can be controlled, from the last regular reading."""
        fences = await self._journal.fences()
        found = []
        for device in self._saved.setup.topology.devices:
            if not device.capabilities:
                continue
            session = self._sessions.session(device.device_id)
            status = session.status() if session else None
            seen = status.observation if status else None
            found.append({
                "device_id": device.device_id,
                "state": status.state if status else "not_connected",
                "problem": status.last_error if status else None,
                "observed_at": seen.observed_at.isoformat() if seen else None,
                "routes": {output.port_id: shown.port_id if shown else None for output, shown in seen.routes.items()}
                if seen else {},
                "fences": [{"port_id": fence.output.port_id, "run_id": fence.run_id, "step_id": fence.step_id}
                           for fence in sorted(fences, key=lambda fence: fence.output)
                           if fence.output.device_id == device.device_id],
            })
        return found

    async def release_fence(self, output: PortRef, run_id: str, step_id: str, principal_id: str, reason: str) -> None:
        fence = Fence(output, run_id, step_id)
        if fence not in await self._journal.fences():
            raise NotFoundError("there is no such block")
        await self._journal.release_fence(fence, principal_id, reason)

    # --------------------------------------------------------------- setup

    @property
    def installation_id(self) -> str:
        return self._saved.document["installation_id"]

    def setup(self) -> dict[str, Any]:
        """As saved, with its revision. A login is never part of it, only whether there is one."""
        setup = self._saved.document["setup"]
        return {
            "revision": digest(setup),
            "setup": setup,
            "logins": sorted(name for name, link in self._saved.setup.links.items() if self._login_for(name, link)),
        }

    async def save_setup(self, setup: object, revision: object, logins: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        """``logins`` has the new user and password of a device. Without one, the device keeps what it has."""
        async with self._saving:
            old = self._saved
            self._check_revision(revision, old.document["setup"])
            parsed = parse_setup(setup, self.installation_id)
            for scene in old.scenes.values():
                if problem := unknown_reference(scene, parsed.topology, old.scenes.keys()):
                    raise ConflictError(f"scene {scene.scene_id} still uses it: {problem}")
            for trigger in old.document["triggers"].values():
                if trigger["principal_id"] not in parsed.principals:
                    raise ConflictError(f"trigger {trigger['trigger_id']} belongs to a client that would be removed")
            if unknown := sorted(logins.keys() - parsed.links.keys()):
                raise DocumentError("logins", f"names {len(unknown)} devices without a connection")
            document = {**old.document, "setup": setup}
            if parsed.zone.key != old.setup.zone.key:  # a schedule never runs for a time that was already over when it got its new meaning
                now = self._clock().isoformat()
                document["triggers"] = {key: {**item, "saved_at": now} for key, item in document["triggers"].items()}
            new_logins = {name: login for name, login in self._logins.items() if name in parsed.links}
            for name, (user, password) in logins.items():
                new_logins[name] = Login(parsed.links[name].host, parsed.links[name].port, user, password)
            if new_logins != self._logins:
                await asyncio.to_thread(atomic_write_json, self._folder / "logins.json",
                                        {name: vars(login) for name, login in new_logins.items()})
                self._logins = new_logins
            await self._put(document)
            self._start_sessions()
        return self.setup()

    # -------------------------------------------------------------- scenes

    def scenes(self) -> list[dict[str, Any]]:
        return [self._item("scenes", scene_id) for scene_id in sorted(self._saved.document["scenes"])]

    def scene(self, scene_id: str) -> dict[str, Any]:
        return self._item("scenes", scene_id)

    async def save_scene(self, document: object, revision: object) -> dict[str, Any]:
        """``revision`` is the one the change is based on, or None for a new scene."""
        scene = parse_scene(document, self.installation_id)
        async with self._saving:
            self._check_revision(revision, self._saved.document["scenes"].get(scene.scene_id))
            self._check_references(scene)
            await self._put_item("scenes", scene.scene_id, document)
        return self.scene(scene.scene_id)

    async def delete_scene(self, scene_id: str, revision: object) -> None:
        async with self._saving:
            self._check_revision(revision, self._item("scenes", scene_id)["scene"])
            for scene in self._saved.scenes.values():
                if scene_id in scene.dependency_ids:
                    raise ConflictError(f"scene {scene.scene_id} runs it")
            for trigger in self._saved.document["triggers"].values():
                if trigger["scene_id"] == scene_id:
                    raise ConflictError(f"trigger {trigger['trigger_id']} starts it")
            await self._put_item("scenes", scene_id, None)

    async def preview(self, scene_id: str, principal_id: str) -> dict[str, Any]:
        self._item("scenes", scene_id)
        return _preview(await self._runner.preview(scene_id, principal_id))

    async def preview_draft(self, document: object, principal_id: str) -> dict[str, Any]:
        """The same for a scene that is not saved. It cannot run before it is."""
        scene = parse_scene(document, self.installation_id)
        self._check_references(scene)
        return _preview(await self._runner.preview(scene.scene_id, principal_id, draft=scene))

    def _check_references(self, scene: Scene) -> None:
        known = {*self._saved.scenes, scene.scene_id}
        if problem := unknown_reference(scene, self._saved.setup.topology, known):
            raise DocumentError("scene", problem)

    # ---------------------------------------------------------------- runs

    async def run(self, scene_id: str, principal_id: str, key: str, preview_digest: str | None) -> dict[str, Any]:
        """Start the scene and return at once. The same key again returns the same run."""
        self._item("scenes", scene_id)
        receipt_key = ReceiptKey(self.installation_id, principal_id, f"api:{key}")
        return _receipt(await self._runner.start(scene_id, receipt_key, expected_digest=preview_digest))

    async def run_state(self, run_id: str, principal_id: str) -> dict[str, Any]:
        return _receipt(await self._own_run(run_id, principal_id))

    async def cancel(self, run_id: str, principal_id: str) -> dict[str, Any]:
        await self._own_run(run_id, principal_id)
        return _receipt(await self._runner.cancel(run_id))

    async def _own_run(self, run_id: str, principal_id: str) -> Receipt:
        """A client sees only its own runs. The operator sees all of them."""
        receipt = await self._journal.receipt(run_id)
        if receipt is None or principal_id not in (receipt.key.principal_id, "operator"):
            raise NotFoundError("there is no such run")
        return receipt

    # ------------------------------------------------------------ triggers

    def triggers(self) -> list[dict[str, Any]]:
        return [self.trigger(trigger_id) for trigger_id in sorted(self._saved.document["triggers"])]

    def trigger(self, trigger_id: str) -> dict[str, Any]:
        item = self._item("triggers", trigger_id)
        trigger = next((one for one in self._saved.triggers if one.trigger_id == trigger_id), None)
        due = None
        if trigger and isinstance(trigger.when, Once | Weekly):
            due = next_occurrence(trigger.when, self._saved.setup.zone, self._clock())
        return {**item, "next_run_at": due.isoformat() if due else None}

    async def save_trigger(self, document: object, revision: object, principal_id: str) -> dict[str, Any]:
        """The trigger acts for the caller who saves it, with that caller's permissions when it runs."""
        now = self._clock()
        parsed = parse_trigger({**document, "enabled": True} if isinstance(document, dict) and
                               type(document.get("enabled")) is bool else document, principal_id, now)
        assert parsed is not None and isinstance(document, dict)
        async with self._saving:
            old = self._saved.document["triggers"].get(parsed.trigger_id)
            self._check_revision(revision, None if old is None else _public(old))
            if parsed.scene_id not in self._saved.scenes:
                raise DocumentError("trigger.scene_id", "there is no such scene")
            await self._put_item("triggers", parsed.trigger_id,
                                 {**document, "principal_id": principal_id, "saved_at": now.isoformat()})
        return self.trigger(parsed.trigger_id)

    async def delete_trigger(self, trigger_id: str, revision: object) -> None:
        async with self._saving:
            self._check_revision(revision, self._item("triggers", trigger_id)["trigger"])
            await self._put_item("triggers", trigger_id, None)

    async def press(self, trigger_id: str, event_id: str) -> dict[str, Any]:
        """Run the scene of a button or an event and wait for the end. The same event ID never runs twice."""
        self._item("triggers", trigger_id)
        return _occurrence(await self._scheduler.deliver(trigger_id, event_id))

    async def history(self, trigger_id: str) -> list[dict[str, Any]]:
        self._item("triggers", trigger_id)
        return [_occurrence(item) for item in await asyncio.to_thread(self._occurrences.history, trigger_id)]

    # -------------------------------------------------------------- saving

    def _installation(self) -> Installation:
        saved = self._saved
        return Installation(saved.setup.topology, saved.setup.policy, Authority("standalone", 1), saved.scenes,
                            saved.setup.principals)

    def principal_for(self, client_id: str | None) -> str:
        """The caller an API key stands for. A key without an entry in the setup acts as the operator, as before."""
        return client_id if client_id in self._saved.setup.principals else "operator"

    @staticmethod
    def _check_revision(revision: object, current: object) -> None:
        if revision != (None if current is None else digest(current)):
            raise ConflictError("it was changed meanwhile; load it again")

    def _item(self, kind: str, item_id: str) -> dict[str, Any]:
        item = self._saved.document[kind].get(item_id)
        if item is None:
            raise NotFoundError(f"there is no such {kind[:-1]}")
        shown = _public(item) if kind == "triggers" else item
        return {"revision": digest(shown), kind[:-1]: shown}

    async def _put_item(self, kind: str, item_id: str, item: object | None) -> None:
        items = {key: value for key, value in self._saved.document[kind].items() if key != item_id}
        if item is not None:
            items[item_id] = item
        await self._put({**self._saved.document, kind: items})

    async def _put(self, document: dict[str, Any]) -> None:
        """Check all of it, write it, and only then use it. A failed write changes nothing."""
        saved = _read(document)
        await asyncio.to_thread(atomic_write_json, self._folder / "installation.json", document)
        self._saved = saved


def _read(document: dict[str, Any]) -> _Saved:
    installation_id = document["installation_id"]
    scenes = {key: parse_scene(item, installation_id) for key, item in document["scenes"].items()}
    triggers = [
        parse_trigger(_public(item), item["principal_id"], datetime.fromisoformat(item["saved_at"]))
        for item in document["triggers"].values()
    ]
    return _Saved(document, parse_setup(document["setup"], installation_id), scenes,
                  tuple(trigger for trigger in triggers if trigger is not None))


def _public(trigger: Mapping[str, Any]) -> dict[str, Any]:
    """What a client sent, without what the hub added."""
    return {key: value for key, value in trigger.items() if key not in ("principal_id", "saved_at")}


def _preview(plan: ScenePlan) -> dict[str, Any]:
    return {
        "digest": plan.request_digest,
        "expires_at": plan.expires_at.isoformat(),
        "steps": [step.projection() for step in plan.steps],
        "changes": [port.projection() for port in sorted(plan.exclusive)],
        "depends_on": [port.projection() for port in sorted(plan.shared)],
    }


def _receipt(receipt: Receipt) -> dict[str, Any]:
    return {
        "run_id": receipt.run_id,
        "scene_id": receipt.scene_id,
        "finished": receipt.finished,
        "cancel_requested": receipt.cancel_requested,
        "steps": [
            {"step_id": step.step_id, "state": step.state, "outcome": step.outcome, "detail": step.detail}
            for step in receipt.steps
        ],
    }


def _occurrence(item: Occurrence) -> dict[str, Any]:
    return {
        "scene_id": item.scene_id,
        "state": item.state,
        "recorded_at": item.recorded_at.isoformat(),
        "event_id": item.event_id,
        "due_at": item.due_at.isoformat() if item.due_at else None,
        "outcome": item.outcome,
        "detail": item.detail,
        "run": _receipt(item.receipt) if item.receipt else None,
    }
