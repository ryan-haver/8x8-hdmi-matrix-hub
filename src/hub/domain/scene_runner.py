"""Plans a saved scene from what the devices show now, and hands it to the executor.

This is what a button, a schedule or a client calls. It joins the planner, the journal,
the gate and the executor of one installation. The rules are in
``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``. Nothing in the running hub uses it yet.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ..runtime.command_gate import Gate
from .scene_executor import Executor
from .scene_permissions import Authority, Principal
from .scene_plan import plan_scene
from .scene_types import (
    DeviceObservation,
    Policy,
    PortRef,
    Receipt,
    ReceiptKey,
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

    async def preview(self, scene_id: str, principal_id: str) -> ScenePlan:
        """The steps the scene would take now. Sends nothing."""
        return await self._plan(scene_id, principal_id)

    async def run(self, scene_id: str, key: ReceiptKey) -> Receipt:
        """Run the scene and return the finished receipt."""
        return await self._executor.execute(await self._plan(scene_id, key.principal_id), key)

    async def start(self, scene_id: str, key: ReceiptKey) -> Receipt:
        """Start the scene and return its receipt at once, to follow or cancel it by its ``run_id``."""
        return await self._executor.start(await self._plan(scene_id, key.principal_id), key)

    async def cancel(self, run_id: str) -> Receipt:
        return await self._executor.cancel(run_id)

    async def _plan_again(self, plan: ScenePlan) -> ScenePlan:
        return await self._plan(plan.scene_id, plan.principal_id)

    async def _plan(self, scene_id: str, principal_id: str) -> ScenePlan:
        observations = await self._observe()
        # Read after the devices, so that a change saved meanwhile is part of the plan.
        saved = self._installation()
        principal = saved.principals.get(principal_id)
        if principal is None:
            raise SceneRefusedError("policy_rejected", "the caller is unknown", principal_id)
        return plan_scene(
            scene_id,
            topology=saved.topology,
            policy=saved.policy,
            scenes=saved.scenes.values(),
            observations=observations,
            authority=saved.authority,
            principal=principal,
            now=self._clock(),
            valid_for=self._plan_valid_for,
        )

    async def _observe(self) -> list[DeviceObservation]:
        """What each device shows now. What cannot be read, is too old or is fenced is left out, so it is unknown."""
        devices = self._installation().topology.devices
        read = await asyncio.gather(*(self._read(device.device_id) for device in devices if device.capabilities))
        fenced = {fence.output for fence in await self._journal.fences()}
        return [_without(observation, fenced) for observation in read if observation is not None]

    async def _read(self, device_id: str) -> DeviceObservation | None:
        session = self._sessions.session(device_id)
        if session is None or session.status().state != "ready":
            return None
        status = await session.refresh()
        if status.state != "ready" or status.binding_id is None or status.observation is None:
            return None
        age = self._clock() - status.observation.observed_at
        return status.observation if timedelta(0) <= age <= self._max_observation_age else None


def _without(observation: DeviceObservation, fenced: set[PortRef]) -> DeviceObservation:
    return replace(
        observation,
        routes={output: shown for output, shown in observation.routes.items() if output not in fenced},
        layouts={output: layout for output, layout in observation.layouts.items() if output not in fenced},
    )
