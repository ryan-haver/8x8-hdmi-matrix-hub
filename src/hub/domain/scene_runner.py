"""Plans a saved scene from what the devices show now, and hands it to the executor.

This is what a button, a schedule or a client calls. It joins the planner, the journal,
the gate and the executor of one installation. The rules are in
``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``. Nothing in the running hub uses it yet.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from weakref import WeakKeyDictionary

from ..runtime.command_gate import Gate, PictureCheck
from .scene_executor import Executor
from .scene_permissions import Authority, Principal
from .scene_plan import PictureGuard, plan_scene, request_basis, switched_devices
from .scene_types import (
    Command,
    DeviceObservation,
    DeviceSession,
    Fence,
    Policy,
    PortRef,
    Receipt,
    ReceiptKey,
    RequestBasis,
    Scene,
    SceneJournal,
    ScenePlan,
    SceneRefusedError,
    SessionDirectory,
    SessionStatus,
    Topology,
)

#: How long a scene waits for the reading of a device that it does not change, and how old its last one may be then.
OTHER_DEVICE_SECONDS = 0.3
RECENT = timedelta(seconds=10)


@dataclass(frozen=True)
class Installation:
    """Everything that is saved about one installation, as one consistent set."""

    topology: Topology
    policy: Policy
    authority: Authority
    scenes: Mapping[str, Scene]
    principals: Mapping[str, Principal]


class _Current:
    """The ``CurrentState`` of the gate. It asks again every time, so a saved change counts at once."""

    def __init__(self, installation: Callable[[], Installation]) -> None:
        self._installation = installation

    def installation_id(self) -> str:
        return self._installation().topology.installation_id

    def authority(self) -> Authority:
        return self._installation().authority

    def principal(self, principal_id: str) -> Principal | None:
        return self._installation().principals.get(principal_id)

    def topology_revision(self) -> str:
        return self._installation().topology.revision

    def policy_revision(self) -> str:
        return self._installation().policy.revision

    def scene_revision(self, scene_id: str) -> str | None:
        scene = self._installation().scenes.get(scene_id)
        return scene.revision if scene else None


class Runner:
    """A ``SceneRunner``. One per installation, because the locks of its executor live in this process.

    Call ``recover`` of the journal once before the first run.
    """

    def __init__(
        self,
        installation: Callable[[], Installation],
        sessions: SessionDirectory,
        journal: SceneJournal,
        clock: Callable[[], datetime],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_observation_age: timedelta = timedelta(seconds=30),
        plan_valid_for: timedelta = timedelta(minutes=1),
    ) -> None:
        self._installation = installation
        self._sessions = sessions
        self._journal = journal
        self._clock = clock
        self._max_observation_age = max_observation_age
        self._plan_valid_for = plan_valid_for
        gate = Gate(_Current(installation), sessions, journal, clock, max_observation_age, self._prepare_picture)
        #: The latest reading of a device for a scene that does not change it.
        self._readings: WeakKeyDictionary[DeviceSession, asyncio.Task[SessionStatus]] = WeakKeyDictionary()
        self._executor = Executor(journal, gate, sleep, self._plan_again)

    async def preview(self, scene_id: str, principal_id: str, *, draft: Scene | None = None) -> ScenePlan:
        """The steps the scene would take now. Sends nothing. ``draft`` stands in for the saved scene."""
        return await self._plan(scene_id, principal_id, draft)

    async def run(
        self, scene_id: str, key: ReceiptKey, *, pressed_by: str | None = None, expected_digest: str | None = None
    ) -> Receipt:
        """Run the scene and return the finished receipt. A repeated call finds its run, as with ``start``.

        Whoever pressed a button, if named, must be allowed to use every device of the scene when its turn comes, and
        the device of each command when that is sent. ``expected_digest`` is as with ``start``, from a preview for whoever
        pressed.
        """
        plan = await self._plan_or_known(scene_id, key, expected_digest, pressed_by)
        if isinstance(plan, Receipt):
            return await self._executor.follow(plan)
        return await self._executor.execute(plan, key)

    async def start(self, scene_id: str, key: ReceiptKey, *, expected_digest: str | None = None) -> Receipt:
        """Start the scene and return its receipt at once, to follow or cancel it by its ``run_id``.

        ``expected_digest`` is that of the preview the caller agreed to. Another plan is refused.
        A repeated call finds its run even when the scene could not be planned now.
        """
        plan = await self._plan_or_known(scene_id, key, expected_digest)
        return plan if isinstance(plan, Receipt) else await self._executor.start(plan, key)

    async def _plan_or_known(
        self, scene_id: str, key: ReceiptKey, expected_digest: str | None, pressed_by: str | None = None
    ) -> ScenePlan | Receipt:
        """The receipt of the run that this key already started, or a plan.

        The key comes first: the run itself may be why its scene needs other steps now, or cannot be planned at all.
        """
        known = await self._journal.find(key, self._basis(scene_id, key.principal_id))
        if known is not None:
            # The journal has the digest for the owner of the trigger, so that of whoever pressed cannot be compared.
            if pressed_by is None and expected_digest not in (None, known.request_digest):
                raise SceneRefusedError("idempotency_conflict", "the key belongs to another request")
            return known
        plan = await self._plan(scene_id, key.principal_id, pressed_by=pressed_by)
        # Whoever pressed a button got the preview for themselves, not for the owner of the trigger.
        previewed = plan if pressed_by is None else replace(plan, principal_id=pressed_by)
        if expected_digest not in (None, previewed.request_digest):
            raise SceneRefusedError("policy_rejected", "the preview is out of date", scene_id)
        return plan

    async def stop(self) -> None:
        """Cancel every run and return when they are over. A begun send still finishes."""
        await self._executor.stop()

    def paused(self) -> AbstractAsyncContextManager[None]:
        """Inside, no command is under way and none begins. For a change that every command has to respect."""
        return self._executor.paused()

    async def fenced_outputs(self) -> frozenset[PortRef]:
        return await self._executor.fenced_outputs()

    def unrecorded_outputs(self) -> frozenset[PortRef]:
        """Outputs awaiting journal recovery after a failed step write."""
        return self._executor.include_unrecorded(frozenset())

    def is_running(self, run_id: str) -> bool:
        return self._executor.is_running(run_id)

    async def cancel(self, run_id: str) -> Receipt:
        return await self._executor.cancel(run_id)

    async def _plan_again(self, plan: ScenePlan) -> ScenePlan:
        return await self._plan(plan.scene_id, plan.principal_id, pressed_by=plan.pressed_by)

    def _basis(self, scene_id: str, principal_id: str) -> RequestBasis | None:
        """What a request for this scene is based on now, or None when the scene itself is not valid any more."""
        saved = self._installation()
        principal = saved.principals.get(principal_id)
        if principal is None:
            return None
        try:
            return request_basis(
                scene_id, topology=saved.topology, policy=saved.policy, scenes=saved.scenes.values(),
                authority=saved.authority, principal=principal,
            )
        except SceneRefusedError:
            return None

    async def _plan(
        self, scene_id: str, principal_id: str, draft: Scene | None = None, pressed_by: str | None = None
    ) -> ScenePlan:
        with self._executor.commands_under_way() as under_way:
            before = self._installation()
            switched = switched_devices(scene_id, before.topology, _with(draft, before.scenes))
            observations = await self._observe(switched)
            fenced = await self._executor.fenced_outputs()
        # Read after the devices, so that a change saved meanwhile is part of the plan.
        saved = self._installation()
        principal = saved.principals.get(principal_id)
        if principal is None:
            raise SceneRefusedError("policy_rejected", "the caller is unknown")  # the name could be a password
        if pressed_by is not None and scene_id in saved.scenes:  # of this very version of the scene, which is planned now
            presser = saved.principals.get(pressed_by)
            if presser is None or not saved.scenes[scene_id].device_ids <= presser.device_ids:
                raise SceneRefusedError("policy_rejected", "the caller may not run this scene")
        plan = plan_scene(
            scene_id,
            topology=saved.topology,
            policy=saved.policy,
            scenes=_with(draft, saved.scenes),
            observations=observations,
            authority=saved.authority,
            principal=principal,
            now=self._clock(),
            valid_for=self._plan_valid_for,
            fenced=fenced,
            under_way=under_way,
        )
        return replace(plan, pressed_by=pressed_by)

    async def _prepare_picture(self, command: Command) -> PictureCheck | None:
        """Read the affected switches after the intent is claimed, then check again at permit."""
        saved = self._installation()
        guard = PictureGuard(saved.topology, saved.policy, command)
        if not guard.outputs:
            return None
        verified: dict[str, tuple[DeviceSession, str]] = {}

        async def refresh(device_id: str) -> None:
            session = self._sessions.session(device_id)
            if session is None:
                return
            previous = session.status()
            if previous.state != "ready" or previous.binding_id is None:
                return
            # A pending background read started before this check. Never substitute its cached value.
            reading = self._readings.get(session)
            if reading is not None and not (await asyncio.wait({reading}, timeout=OTHER_DEVICE_SECONDS))[0]:
                return
            current = await session.refresh()
            if (current.state == "ready" and current.binding_id == previous.binding_id
                    and current.observation is not None and current.observation is not previous.observation):
                verified[device_id] = session, previous.binding_id

        devices = {out.device_id for out in guard.outputs}
        async with asyncio.timeout(3), asyncio.TaskGroup() as reads:
            for device_id in devices:
                reads.create_task(refresh(device_id))
        if verified.keys() != devices:
            raise SceneRefusedError("policy_rejected", "the picture path could not be refreshed")

        def check(fences: frozenset[Fence]) -> None:
            observations = []
            for device_id, (session, binding) in verified.items():
                current = session.status()
                view = current.observation
                if (self._sessions.session(device_id) is not session or current.state != "ready"
                        or current.binding_id != binding or view is None or view.device_id != device_id
                        or not timedelta(0) <= self._clock() - view.observed_at <= min(RECENT, self._max_observation_age)):
                    raise SceneRefusedError("policy_rejected", "the picture path is no longer current")
                observations.append(view)
            blocked = self._executor.include_unrecorded(frozenset(fence.output for fence in fences))
            with self._executor.commands_under_way() as pending:
                guard.check(observations, blocked, pending)

        return check

    async def _observe(self, own: frozenset[str]) -> list[DeviceObservation]:
        """What each device shows now. What cannot be read or is too old is left out, so it is unknown.

        ``own`` are the devices that the scene switches. Another one that is busy or slow does not hold the scene up: its last
        reading counts if it is recent. What the hub itself sends there is not missed, because every command is
        read back before it ends, and those under way are known to the planner.
        """
        devices = self._installation().topology.devices
        read = await asyncio.gather(
            *(self._read(device.device_id, device.device_id in own) for device in devices if device.capabilities)
        )
        return [observation for observation in read if observation is not None]

    async def _read(self, device_id: str, own: bool) -> DeviceObservation | None:
        session = self._sessions.session(device_id)
        if session is None or session.status().state != "ready":
            return None
        limit = self._max_observation_age
        if own:
            await session.refresh()
        else:
            reading = self._readings.get(session)
            if reading is None or reading.done():
                # On its own, because a session gives up its connection when a read is cancelled.
                reading = self._readings[session] = asyncio.create_task(session.refresh())
            if not (await asyncio.wait({reading}, timeout=OTHER_DEVICE_SECONDS))[0]:
                limit = min(limit, RECENT)
        status = session.status()
        if status.state != "ready" or status.binding_id is None or status.observation is None:
            return None
        age = self._clock() - status.observation.observed_at
        return status.observation if timedelta(0) <= age <= limit else None


def _with(draft: Scene | None, saved: Mapping[str, Scene]) -> list[Scene]:
    return list(({**saved, draft.scene_id: draft} if draft else saved).values())
