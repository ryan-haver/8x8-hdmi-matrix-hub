"""Plans a saved scene from what the devices show now, and hands it to the executor.

This is what a button, a schedule or a client calls. It joins the planner, the journal,
the gate and the executor of one installation. The rules are in
``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``. Nothing in the running hub uses it yet.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..runtime.command_gate import Gate
from .scene_executor import Executor
from .scene_permissions import Authority, Principal
from .scene_plan import plan_scene, request_basis
from .scene_types import (
    DeviceObservation,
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
    Topology,
)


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
        gate = Gate(_Current(installation), sessions, journal, clock, max_observation_age)
        self._executor = Executor(journal, gate, sleep, self._plan_again)

    async def preview(self, scene_id: str, principal_id: str, *, draft: Scene | None = None) -> ScenePlan:
        """The steps the scene would take now. Sends nothing. ``draft`` stands in for the saved scene."""
        return await self._plan(scene_id, principal_id, draft)

    async def run(self, scene_id: str, key: ReceiptKey) -> Receipt:
        """Run the scene and return the finished receipt. A repeated call finds its run, as with ``start``."""
        plan = await self._plan_or_known(scene_id, key, None)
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

    async def _plan_or_known(self, scene_id: str, key: ReceiptKey, expected_digest: str | None) -> ScenePlan | Receipt:
        """The plan, or when there is none now, the receipt of the run that this key already started.

        An uncertain run can itself be the reason why its scene cannot be planned again.
        """
        try:
            plan = await self._plan(scene_id, key.principal_id)
            if expected_digest not in (None, plan.request_digest):
                raise SceneRefusedError("policy_rejected", "the preview is out of date", scene_id)
        except SceneRefusedError:
            known = await self._journal.find(key, self._basis(scene_id, key.principal_id))
            if known is None:
                raise
            if expected_digest not in (None, known.request_digest):
                raise SceneRefusedError("idempotency_conflict", "the key belongs to another request") from None
            return known
        return plan

    async def stop(self) -> None:
        """Cancel every run and return when they are over. A begun send still finishes."""
        await self._executor.stop()

    def paused(self) -> AbstractAsyncContextManager[None]:
        """Inside, no command is under way and none begins. For a change that every command has to respect."""
        return self._executor.paused()

    async def fenced_outputs(self) -> frozenset[PortRef]:
        return await self._executor.fenced_outputs()

    async def cancel(self, run_id: str) -> Receipt:
        return await self._executor.cancel(run_id)

    async def _plan_again(self, plan: ScenePlan) -> ScenePlan:
        return await self._plan(plan.scene_id, plan.principal_id)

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

    async def _plan(self, scene_id: str, principal_id: str, draft: Scene | None = None) -> ScenePlan:
        with self._executor.commands_under_way() as under_way:
            observations = await self._observe()
            fenced = await self._executor.fenced_outputs()
        # Read after the devices, so that a change saved meanwhile is part of the plan.
        saved = self._installation()
        principal = saved.principals.get(principal_id)
        if principal is None:
            raise SceneRefusedError("policy_rejected", "the caller is unknown")  # the name could be a password
        return plan_scene(
            scene_id,
            topology=saved.topology,
            policy=saved.policy,
            scenes=({**saved.scenes, draft.scene_id: draft} if draft else saved.scenes).values(),
            observations=observations,
            authority=saved.authority,
            principal=principal,
            now=self._clock(),
            valid_for=self._plan_valid_for,
            fenced=fenced,
            under_way=under_way,
        )

    async def _observe(self) -> list[DeviceObservation]:
        """What each device shows now. What cannot be read or is too old is left out, so it is unknown."""
        devices = self._installation().topology.devices
        read = await asyncio.gather(*(self._read(device.device_id) for device in devices if device.capabilities))
        return [observation for observation in read if observation is not None]

    async def _read(self, device_id: str) -> DeviceObservation | None:
        session = self._sessions.session(device_id)
        if session is None or session.status().state != "ready":
            return None
        status = await session.refresh()
        if status.state != "ready" or status.binding_id is None or status.observation is None:
            return None
        age = self._clock() - status.observation.observed_at
        return status.observation if timedelta(0) <= age <= self._max_observation_age else None
