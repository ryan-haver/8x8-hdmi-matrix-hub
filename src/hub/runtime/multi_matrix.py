"""Several matrices in one hub: what is saved, the connections, and the scenes that run on them.

This owns one installation and is what the REST API and the other clients call. It is
off unless ``MULTI_MATRIX_ENABLED`` is true. The rules are in
``docs/api/MULTI_MATRIX_API_V1.md`` and ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Collection, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar
from uuid import uuid4

import aiohttp

from _file_io import atomic_write_json
from _process_lock import ProcessLock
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
    SceneRefusedError,
    TopologyDevice,
)
from ..persistence.installation_registry import INITIAL_IMPORT, InstallationRegistry
from ..persistence.multi_matrix_registry import Observation, resolve_device
from ..persistence.occurrences import Occurrence, OccurrenceStore
from ..persistence.scene_journal import FileSceneJournal
from ..persistence.startup import PersistencePaths
from .bk808_transport import Bk808Transport, bound_to
from .computers import Computers, read_registry
from .device_sessions import DeviceSessions, SessionTiming

_LOG = logging.getLogger(__name__)

EMPTY_SETUP: dict[str, Any] = {
    "time_zone": "UTC",
    "devices": [],
    "connections": [],
    "policy": {"private_sources": [], "capture_inputs": [], "protected_inputs": []},
    "clients": [],
}


T = TypeVar("T")


class ConflictError(Exception):
    """The saved state does not allow this change. ``reason`` and ``more`` say why in a form a program can use."""

    def __init__(self, message: str, reason: Literal["changed", "in_use", "blocked", "time_zone"], **more: str) -> None:
        super().__init__(message)
        self.details = {"reason": reason, **more}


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


#: The file with which a person says that the records are lost and that no old command can arrive any more.
START_WITHOUT_RECORDS = "start_without_records"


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

    def _http_session(self, connector: aiohttp.TCPConnector) -> aiohttp.ClientSession:
        """Everything from the login on goes through one network connection, and a second one is refused.

        A connection leads to one unit until it ends. So the unit that said its hardware address is the one that
        was read and that gets the command, whatever happens to the address meanwhile.
        """
        opened = False

        async def only_once(*_: object) -> None:
            nonlocal opened
            if opened:
                raise aiohttp.ClientConnectionError("the connection to the matrix has ended")
            opened = True

        trace = aiohttp.TraceConfig()
        trace.on_connection_create_start.append(only_once)
        return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(), connector=connector, trace_configs=[trace])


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
        legacy: PersistencePaths | None = None,
        exclusive: bool = True,
    ) -> None:
        self._folder = folder
        self._legacy = legacy
        self.exclusive = exclusive
        self._registry: InstallationRegistry | None = None
        self._owner = ProcessLock(folder / "installation.lock")
        self._lifecycle = asyncio.Lock()
        self._clock = clock
        self._driver = driver
        self._timing = timing
        self._saving = asyncio.Lock()
        self._changes: set[asyncio.Task[Any]] = set()
        self._targets: dict[str, tuple[str, _Target]] = {}
        self._by_endpoint: dict[str, _Target] = {}
        self._scheduler: TriggerScheduler
        self._scheduler_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------ start and stop

    async def start(self) -> None:
        """Load everything and connect. Raises when a file is damaged: then nothing is connected or overwritten."""
        async with self._lifecycle:
            await self._start_owned()

    async def _start_owned(self) -> None:
        if self._owner.held:
            raise RuntimeError("already started")
        self._folder.mkdir(parents=True, exist_ok=True)
        self._owner.acquire()
        self._aborting = False
        startup = asyncio.create_task(self._start())
        try:
            await asyncio.shield(startup)
        except BaseException:
            self._aborting = True
            await self._finish_stop(startup)
            raise

    async def _start(self) -> None:
        self._saved = await asyncio.to_thread(self._load)
        registry_path = self._folder / "computers.json"
        self.computers = Computers(self, registry_path, await asyncio.to_thread(
            read_registry, registry_path, self.installation_id))
        self._logins = await asyncio.to_thread(self._load_logins)
        allow_create = await asyncio.to_thread(self._check_records)
        # No journal recovery or record-loss acknowledgement before a valid import.
        if self._legacy or "registry" in self._saved.document:
            await asyncio.to_thread(self._load_registry)
        if self._aborting:
            return
        self._journal = await FileSceneJournal.open(
            self._folder / "scene_journal.sqlite3", self._clock, allow_create=allow_create)
        for receipt in await self._journal.recover():
            _LOG.warning("Scene run %s was broken off by the last stop of the hub", receipt.run_id)
        self._occurrences = await asyncio.to_thread(
            OccurrenceStore, self._folder / "occurrences.sqlite3", allow_create=allow_create)
        await asyncio.to_thread(self._occurrences.recover)
        await asyncio.to_thread(self._records_are_there)
        if self._aborting:
            return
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
        async with self._lifecycle:
            if self._owner.held:
                await self._finish_stop()

    async def _finish_stop(self, startup: asyncio.Task[None] | None = None) -> None:
        """Hold both locks until storage threads and session cleanup have finished."""
        cleanup = asyncio.create_task(self._stop_owned(startup))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _stop_owned(self, startup: asyncio.Task[None] | None) -> None:
        if startup is not None:
            await asyncio.gather(startup, return_exceptions=True)
        if self._scheduler_task is not None:
            self.computers.halt("Hub stopping")
            self._scheduler_task.cancel()
            await asyncio.wait({self._scheduler_task})
            await self._runner.stop()
            await self._scheduler.wait_for_runs()
            while self._changes:
                await asyncio.wait(set(self._changes))
            if self.computers.worker:
                await asyncio.gather(self.computers.worker, return_exceptions=True)
        # Session creation may have succeeded even if scheduler construction failed.
        if hasattr(self, "_sessions"):
            await self._sessions.close()
            del self._sessions
        self._targets.clear()
        self._by_endpoint.clear()
        self._scheduler_task = None
        self._owner.release()

    def _load_registry(self) -> None:
        document = self._saved.document
        imported = "registry" in document
        if self._legacy is None:
            raise DocumentError("registry", "open this installation with the original configuration directories")
        try:
            self._registry = InstallationRegistry(self._folder, self._legacy, document, self._saved.setup)
        except (ValueError, OSError, TypeError, KeyError):
            raise DocumentError("registry", "cannot verify the import. Check the backup of the whole folder") from None
        if not imported:
            # Older writers cannot maintain retirements or the sealed import.
            document["schema_version"] = 2
            path = self._folder / "installation.json"
            if path.exists():  # A fresh install is published only once both journals exist.
                atomic_write_json(path, document)

    def _load(self) -> _Saved:
        path = self._folder / "installation.json"
        pending = self._folder / INITIAL_IMPORT
        if not path.exists():
            if self._legacy and pending.exists():
                identity = _json_file(pending)
                if not isinstance(identity, str) or not identity.startswith("hub-"):
                    raise DocumentError(INITIAL_IMPORT, "invalid initial identity")
            elif (self._folder / "registry").exists() or pending.exists():
                raise DocumentError("installation.json", "missing from a registered installation")
            else:
                identity = f"hub-{uuid4().hex[:12]}"
            document = {"schema_version": 1, "installation_id": identity, "generation": 0,
                        "setup": EMPTY_SETUP, "scenes": {}, "triggers": {}}
            self._folder.mkdir(parents=True, exist_ok=True)
        else:
            document = _json_file(path)
            if self._legacy and pending.exists() and (
                not isinstance(document, dict) or _json_file(pending) != document.get("installation_id")
            ):
                raise DocumentError(INITIAL_IMPORT, "does not match the installation")
        version = document.get("schema_version") if isinstance(document, dict) else None
        if type(version) is not int or version not in (1, 2):
            raise DocumentError("installation", "is not a file of this version")
        if (version == 2) != ("registry" in document):
            raise DocumentError("installation", "registry does not match this file version")
        return _read(document)

    def _check_records(self) -> bool:
        """Without its records the hub would forget blocked outputs and could repeat a run. So a person decides."""
        if not (self._folder / "installation.json").exists() or (self._folder / START_WITHOUT_RECORDS).exists():
            return True
        for name in ("scene_journal.sqlite3", "occurrences.sqlite3"):
            if not (self._folder / name).exists():
                raise DocumentError(name, "is missing, so the hub does not know which outputs are blocked and what "
                                          "already ran. Put back a backup of the whole folder. Without one, switch "
                                          "every matrix off and on again, so that no old command can still arrive, "
                                          f"and then create the empty file {START_WITHOUT_RECORDS} in the same folder")
        return False

    def _records_are_there(self) -> None:
        """From now on their absence means a loss. The setup is written last, so a broken first start is no loss."""
        if not (self._folder / "installation.json").exists():
            atomic_write_json(self._folder / "installation.json", self._saved.document)
        if self._legacy:
            (self._folder / INITIAL_IMPORT).unlink(missing_ok=True)
        (self._folder / START_WITHOUT_RECORDS).unlink(missing_ok=True)

    def _load_logins(self) -> dict[str, Login]:
        """Those of the setup that is in effect. After a crash the file may hold those of another one as well."""
        path = self._folder / "logins.json"
        if not path.exists():
            return {}
        saved = _json_file(path)
        try:
            logins = saved[str(self._saved.document["generation"])]
            return {device_id: Login(**login) for device_id, login in logins.items()}
        except (AttributeError, KeyError, TypeError):  # its text could hold a password
            raise DocumentError("logins.json", "does not belong to this installation.json. Put back a backup of the "
                                               "whole folder, or delete logins.json and type the logins again") from None

    async def _write_logins(self, generations: Mapping[int, Mapping[str, Login]]) -> None:
        document = {str(generation): {name: vars(login) for name, login in logins.items()}
                    for generation, logins in generations.items()}
        await asyncio.to_thread(atomic_write_json, self._folder / "logins.json", document)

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
        return login if login and _is_for(login, link) else None

    def _open(self, device_id: str, endpoint: str) -> DeviceTransport:
        target = self._by_endpoint[endpoint]
        return Bk808Transport(target.device, self._driver(target.link, target.login), self._clock, write_verdict,
                              check_audio=lambda: self.computers.reserved)

    async def _verify(self, device_id: str, endpoint: str, transport: DeviceTransport) -> bool:
        expected = self._by_endpoint[endpoint].link.hardware_address
        if not await bound_to({device_id: expected})(device_id, endpoint, transport):
            return False
        if self._registry is None:
            return True
        known = self._targets.get(device_id)
        return bool(known and known[0] == endpoint and resolve_device(
            self._registry.registry, device_id, {device_id: Observation.AVAILABLE}
        ).ok)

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
        states = self._device_states(fences)
        # A failed finish blocks the output immediately. Only recovery can give
        # that block a durable identity which an operator can release.
        pending = self._runner.unrecorded_outputs() - {fence.output for fence in fences}
        if pending:
            by_device = {state["device_id"]: state["fences"] for state in states}
            for output in sorted(pending):
                by_device[output.device_id].append({
                    "port_id": output.port_id, "run_id": None, "step_id": None, "recovery_required": True,
                })
        return states

    def _device_states(self, fences: Collection[Fence]) -> list[dict[str, Any]]:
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
            "revision": digest(self._setup_state()),
            "setup": setup,
            "logins": sorted(name for name, link in self._saved.setup.links.items() if self._login_for(name, link)),
            "retired_device_ids": [d.device_id for d in self._registry.registry.devices if d.tombstoned]
            if self._registry else [],
        }

    def _setup_state(self) -> dict[str, Any]:
        """What the revision stands for. The generation makes a new password count as a change, too."""
        return {"setup": self._saved.document["setup"], "generation": self._saved.document["generation"]}

    async def save_setup(self, setup: object, revision: object, logins: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        """``logins`` has the new user and password of a device. Without one, the device keeps what it has.

        Commands that have begun end first, and none begins before the new setup counts.
        """
        return await self._whole(self._save_setup(setup, revision, logins))

    async def _save_setup(self, setup: object, revision: object, logins: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        async with self._saving:
            self._allow_changes()
            old = self._saved
            self._check_revision(revision, self._setup_state())
            parsed = parse_setup(setup, self.installation_id)
            for scene in old.scenes.values():
                if problem := unknown_reference(scene, parsed.topology, old.scenes.keys()):
                    raise ConflictError(f"scene {scene.scene_id} still uses it: {problem}", "in_use", scene_id=scene.scene_id)
            for trigger in old.document["triggers"].values():
                if trigger["principal_id"] not in parsed.principals:
                    raise ConflictError(f"trigger {trigger['trigger_id']} belongs to a client that would be removed",
                                        "in_use", trigger_id=trigger["trigger_id"])
            if unknown := sorted(logins.keys() - parsed.links.keys()):
                raise DocumentError("logins", f"names {len(unknown)} devices without a connection")
            generation = old.document["generation"] + 1
            document = {**old.document, "setup": setup, "generation": generation}
            if self._registry:
                registry = self._registry.prepare(document, parsed, old.setup)
            if parsed.zone.key != old.setup.zone.key:  # a schedule never runs for a time that was already over when it got its new meaning
                for schedule in old.triggers:
                    if isinstance(schedule.when, Once):
                        try:
                            schedule.when.in_utc(parsed.zone)
                        except OverflowError:
                            raise DocumentError("setup.time_zone", f"cannot represent trigger {schedule.trigger_id} in UTC") from None
                now = self._clock().isoformat()
                document["triggers"] = {key: {**item, "saved_at": now} for key, item in document["triggers"].items()}
            new_logins = {name: login for name, login in self._logins.items()
                          if name in parsed.links and old.setup.links.get(name) == parsed.links[name]
                          and _is_for(login, parsed.links[name])}
            for name, (user, password) in logins.items():
                new_logins[name] = Login(parsed.links[name].host, parsed.links[name].port, user, password)
            async with self._runner.paused():
                rules = (parsed.topology, parsed.policy) != (old.setup.topology, old.setup.policy)
                if rules or parsed.links != old.setup.links:
                    for blocked in sorted(await self._runner.fenced_outputs()):
                        # A fence names a logical port. Keep the physical unit there,
                        # even across a disconnect followed by a separate setup edit.
                        previous = old.setup.links.get(blocked.device_id)
                        current = parsed.links.get(blocked.device_id)
                        if not rules and previous and current and previous.hardware_address == current.hardware_address:
                            continue
                        raise ConflictError(
                            f"output {blocked.port_id} of {blocked.device_id} is blocked, because its last command "
                            "may still arrive. Allow it again before you change devices, cables or rules",
                            "blocked", **blocked.projection(),
                        )
                # Writing the setup decides. Before it, the logins of both are there, so a crash mixes nothing.
                has_logins = bool(new_logins) or (self._folder / "logins.json").exists()
                if has_logins:
                    await self._write_logins({generation - 1: self._logins, generation: new_logins})
                await self._put(document)
                if self._registry:
                    self._registry.registry = registry
                self._logins = new_logins
                self._start_sessions()
            if has_logins:
                try:
                    await self._write_logins({generation: new_logins})
                except OSError as error:  # the next change of the setup does it
                    _LOG.warning("Logins that are no longer used are still in the file: %s", type(error).__name__)
            return self.setup()

    async def _whole(self, change: Coroutine[Any, Any, T]) -> T:
        """Finish a change that has begun, although its caller goes away: half of it must never count."""
        task = asyncio.create_task(change)
        self._changes.add(task)
        task.add_done_callback(self._changes.discard)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())  # or asyncio logs its text
        return await asyncio.shield(task)

    # -------------------------------------------------------------- scenes

    def scenes(self) -> list[dict[str, Any]]:
        return [self._item("scenes", scene_id) for scene_id in sorted(self._saved.document["scenes"])]

    def scene(self, scene_id: str) -> dict[str, Any]:
        return self._item("scenes", scene_id)

    async def save_scene(self, document: object, revision: object) -> dict[str, Any]:
        """``revision`` is the one the change is based on, or None for a new scene."""
        return await self._whole(self._save_scene(document, revision))

    async def _save_scene(self, document: object, revision: object) -> dict[str, Any]:
        scene = parse_scene(document, self.installation_id)
        async with self._saving:
            self._check_revision(revision, self._saved.document["scenes"].get(scene.scene_id))
            self._check_references(scene)
            await self._put_item("scenes", scene.scene_id, document)
        return self.scene(scene.scene_id)

    async def delete_scene(self, scene_id: str, revision: object) -> None:
        await self._whole(self._delete_scene(scene_id, revision))

    async def _delete_scene(self, scene_id: str, revision: object) -> None:
        async with self._saving:
            self._check_revision(revision, self._item("scenes", scene_id)["scene"])
            for scene in self._saved.scenes.values():
                if scene.scene_id != scene_id and scene_id in scene.dependency_ids:
                    raise ConflictError(f"scene {scene.scene_id} runs it", "in_use", scene_id=scene.scene_id)
            for trigger in self._saved.document["triggers"].values():
                if trigger["scene_id"] == scene_id:
                    raise ConflictError(f"trigger {trigger['trigger_id']} starts it", "in_use",
                                        trigger_id=trigger["trigger_id"])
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

    async def triggers(self) -> list[dict[str, Any]]:
        used = await asyncio.to_thread(self._occurrences.used_once)
        return [self._trigger(trigger_id, used) for trigger_id in sorted(self._saved.document["triggers"])]

    def _trigger(self, trigger_id: str, used: frozenset[tuple[str, str]]) -> dict[str, Any]:
        item = self._item("triggers", trigger_id)
        trigger = next((one for one in self._saved.triggers if one.trigger_id == trigger_id), None)
        due = None
        if trigger and isinstance(trigger.when, Once | Weekly):
            if not isinstance(trigger.when, Once) or (trigger_id, trigger.when.local_time) not in used:
                due = next_occurrence(trigger.when, self._saved.setup.zone, self._clock())
        return {**item, "next_run_at": due.isoformat() if due else None}

    async def save_trigger(
        self, document: object, revision: object, principal_id: str, time_zone: object = None
    ) -> dict[str, Any]:
        """The trigger acts for the caller who saves it, with that caller's permissions when it runs.

        ``time_zone`` is the one that the caller had in mind with the time. Another one now is a conflict.
        """
        return await self._whole(self._save_trigger(document, revision, principal_id, time_zone))

    async def _save_trigger(
        self, document: object, revision: object, principal_id: str, time_zone: object
    ) -> dict[str, Any]:
        now = self._clock()
        parsed = parse_trigger({**document, "enabled": True} if isinstance(document, dict) and
                               type(document.get("enabled")) is bool else document, principal_id, now)
        assert parsed is not None and isinstance(document, dict)
        async with self._saving:
            old = self._saved.document["triggers"].get(parsed.trigger_id)
            self._check_revision(revision, None if old is None else _public(old))
            zone = self._saved.document["setup"]["time_zone"]
            if time_zone not in (None, zone):
                raise ConflictError(f"the time zone of the hub is {zone} now", "time_zone", time_zone=zone)
            if parsed.scene_id not in self._saved.scenes:
                raise DocumentError("trigger.scene_id", "there is no such scene")
            if isinstance(parsed.when, Once):
                try:
                    parsed.when.in_utc(self._saved.setup.zone)
                except OverflowError:
                    raise DocumentError("trigger.when.date", "cannot represent this time in UTC") from None
            await self._put_item("triggers", parsed.trigger_id,
                                 {**document, "principal_id": principal_id, "saved_at": now.isoformat()})
        return self._trigger(parsed.trigger_id, await asyncio.to_thread(self._occurrences.used_once))

    async def delete_trigger(self, trigger_id: str, revision: object) -> None:
        await self._whole(self._delete_trigger(trigger_id, revision))

    async def _delete_trigger(self, trigger_id: str, revision: object) -> None:
        async with self._saving:
            self._check_revision(revision, self._item("triggers", trigger_id)["trigger"])
            await self._put_item("triggers", trigger_id, None)

    async def press(
        self, trigger_id: str, event_id: str, principal_id: str, preview_digest: str | None = None
    ) -> dict[str, Any]:
        """Run the scene of a button or an event and wait for the end. The same event ID never runs twice.

        The scene acts for whoever saved the trigger. So a client may only press one whose scene stays on devices
        that the client itself may use. With ``preview_digest`` nothing but that preview runs.
        """
        scene_id = self._item("triggers", trigger_id)["trigger"]["scene_id"]
        if not self._saved.scenes[scene_id].device_ids <= self._saved.setup.principals[principal_id].device_ids:
            raise SceneRefusedError("policy_rejected", "the caller may not run this scene")
        return _occurrence(await self._scheduler.deliver(trigger_id, event_id, principal_id, preview_digest))

    async def history(self, trigger_id: str, principal_id: str) -> list[dict[str, Any]]:
        """A client sees that a trigger ran, but the run itself only if it is its own."""
        self._item("triggers", trigger_id)
        found = await asyncio.to_thread(self._occurrences.history, trigger_id)
        return [
            _occurrence(item) if principal_id == "operator" or (item.receipt and item.receipt.key.principal_id == principal_id)
            else {**_occurrence(item), "detail": "", "run": None}
            for item in found
        ]

    # -------------------------------------------------------------- saving

    def _installation(self) -> Installation:
        saved = self._saved
        return Installation(saved.setup.topology, saved.setup.policy, Authority("standalone", 1), saved.scenes,
                            self.computers.principals(saved.setup.principals))

    def _allow_changes(self) -> None:
        if self.computers.reserved:
            raise ConflictError("Stop computer sharing and verify outputs first", "blocked")

    def principal_for(self, client_id: str | None) -> str:
        """The caller an API key stands for. A key without an entry in the setup acts as the operator, as before."""
        return client_id if client_id in self._saved.setup.principals else "operator"

    @staticmethod
    def _check_revision(revision: object, current: object) -> None:
        if revision != (None if current is None else digest(current)):
            raise ConflictError("it was changed meanwhile; load it again", "changed")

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
        self._allow_changes()
        saved = _read(document)
        await asyncio.to_thread(atomic_write_json, self._folder / "installation.json", document)
        self._saved = saved


def _json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:  # its text could hold a password
        raise DocumentError(path.name, "is damaged: it is not valid JSON. Put back a backup of the whole folder") from None


def _is_for(login: Login, link: Link) -> bool:
    return (login.host, login.port) == (link.host, link.port)


def _read(document: dict[str, Any]) -> _Saved:
    if type(document.get("generation")) is not int:
        raise DocumentError("installation.generation", "is a number")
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
