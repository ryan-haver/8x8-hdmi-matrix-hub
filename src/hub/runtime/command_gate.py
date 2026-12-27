"""The only place that sends a scene's command to a device (2B).

Checks everything again just before the send, sends at most once, reads back and
claims no more than the readback proves. It never retries and writes no journal.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``, section "Sending".
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..domain.scene_permissions import PermissionRequest, check_scene_permission
from ..domain.scene_types import (
    Command,
    CurrentState,
    DeviceObservation,
    DeviceSession,
    Fence,
    Outcome,
    Route,
    SceneJournal,
    SendReport,
    SendRequest,
    SendResult,
    SessionDirectory,
    SessionStatus,
)

PictureCheck = Callable[[frozenset[Fence]], None]


@dataclass
class _Attempt:
    """One call's way through the gate, shared with the task that does the work."""

    request: SendRequest
    #: The caller was cancelled. If nothing was sent yet, nothing will be.
    withdrawn: bool = False
    #: The session got its permit to send; from here on something may have been sent.
    begun: bool = False
    check_picture: PictureCheck | None = None


class Gate:
    """A ``CommandGate``. One instance must serve all sends of an installation."""

    def __init__(
        self,
        state: CurrentState,
        sessions: SessionDirectory,
        journal: SceneJournal,
        clock: Callable[[], datetime],
        max_observation_age: timedelta,
        prepare_picture: Callable[[Command], Awaitable[PictureCheck | None]] | None = None,
    ) -> None:
        self._prepare_picture = prepare_picture
        self._state = state
        self._sessions = sessions
        self._journal = journal
        self._clock = clock
        self._max_observation_age = max_observation_age
        self._device_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._turns: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        #: asyncio itself keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[SendResult]] = set()

    def turn(self, device_id: str) -> asyncio.Lock:
        """One at a time per device, as ``send`` does it anyway. Here a step waits before it begins."""
        return self._turns[device_id]

    async def send(self, request: SendRequest) -> SendResult:
        """Check, send at most once and read back.

        A cancelled call sends nothing more, but a send that has begun runs to its end first.
        The caller then has no result and must treat the step as unknown: its intent is still
        open in the journal, so a restart does the same.
        """
        attempt = _Attempt(request)
        task = asyncio.create_task(self._attempt(attempt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            attempt.withdrawn = True
            if attempt.begun:  # the caller holds the output's lock, so keep it until the send has ended
                while not task.done():  # however often the caller is cancelled
                    with suppress(asyncio.CancelledError):
                        await asyncio.wait({task})
            raise

    async def _attempt(self, attempt: _Attempt) -> SendResult:
        command = attempt.request.step.command
        if command is None:
            return _refused("policy_rejected", "command, a wait is not sent")
        # One send at a time per device, each with its own readback.
        async with self._device_locks[command.device_id]:
            refusal = await self._refusal(attempt, command)
            if refusal is None:
                if not await self._claim(attempt.request):
                    return _refused("policy_rejected", "open intent")
                # The claim took time, in which anything else may have changed. The claim itself stays ours.
                refusal = await self._refusal(attempt, command)
            if refusal is not None:
                return refusal
            if self._prepare_picture is not None:
                # Refresh outside the session lock. A permit cannot re-enter its own session.
                try:
                    attempt.check_picture = await self._prepare_picture(command)
                except Exception:
                    return _refused("policy_rejected", "fresh picture path")
            session = self._sessions.session(command.device_id)
            if session is None:
                return _refused("unreachable_before_send", "ready session")
            return await self._deliver(session, attempt, command)

    async def _claim(self, request: SendRequest) -> bool:
        """Use up the step's intent. Without a clear yes from the journal, nothing is sent."""
        if request.step not in request.plan.steps:
            return False
        try:
            return await self._journal.claim_send(request.run_id, request.step.step_id, request.plan.request_digest)
        except Exception:
            return False

    async def _refusal(self, attempt: _Attempt, command: Command) -> SendResult | None:
        """The first check that fails, in the order of the rules. A check that raises has failed.

        The fences are the only answer that has to be waited for, so they are read first.
        """
        state, plan = self._state, attempt.request.plan
        fences: frozenset[Fence] | None = None
        with suppress(Exception):  # an unreadable journal fails the fence check below
            fences = await self._journal.fences()

        def permission() -> Outcome | None:
            wanted = PermissionRequest(plan.installation_id, plan.authority_epoch, (command.effect,))
            for principal_id in (plan.principal_id, plan.pressed_by):
                if principal_id is None:
                    continue
                principal = state.principal(principal_id)
                if principal is None:
                    return "policy_rejected"
                decision = check_scene_permission(state.installation_id(), state.authority(), principal, wanted)
                if decision.outcome != "permitted":
                    return decision.outcome
            return None

        def ready() -> bool:
            status = self._status(command.device_id)
            return status is not None and status.state == "ready"

        def bound() -> bool:
            status = self._status(command.device_id)
            return status is not None and status.binding_id is not None

        def fresh() -> bool:
            status = self._status(command.device_id)
            if status is None or status.observation is None:
                return False
            # A time in the future says nothing about the age, so it is not fresh either.
            return timedelta(0) <= self._clock() - status.observation.observed_at <= self._max_observation_age

        def dependencies_current() -> bool:
            return all(state.scene_revision(scene_id) == revision for scene_id, revision in plan.dependency_revisions)

        def unfenced() -> bool:
            return fences is not None and all(fence.output != command.output for fence in fences)

        checks: tuple[tuple[str, Callable[[], Outcome | None]], ...] = (
            (
                "installation",
                _require("installation_mismatch", lambda: plan.installation_id == state.installation_id()),
            ),
            ("permission", permission),
            ("standalone mode", _require("policy_rejected", lambda: state.authority().mode == "standalone")),
            ("plan expiry", _require("policy_rejected", lambda: self._clock() < plan.expires_at)),
            (
                "topology revision",
                _require("topology_conflict", lambda: state.topology_revision() == plan.topology_revision),
            ),
            ("policy revision", _require("policy_rejected", lambda: state.policy_revision() == plan.policy_revision)),
            (
                "scene revision",
                _require("policy_rejected", lambda: state.scene_revision(plan.scene_id) == plan.scene_revision),
            ),
            ("dependency revisions", _require("policy_rejected", dependencies_current)),
            ("fence", _require("policy_rejected", unfenced)),
            ("ready session", _require("unreachable_before_send", ready)),
            ("verified binding", _require("binding_unverified", bound)),
            ("fresh observation", _require("unreachable_before_send", fresh)),
            ("caller still waiting", _require("policy_rejected", lambda: not attempt.withdrawn)),
        )
        for name, check in checks:
            try:
                outcome = check()
            except Exception:  # its text could hold an address, so only the name goes on
                outcome = "policy_rejected"
            if outcome is not None:
                return _refused(outcome, name)
        if attempt.check_picture is not None:
            try:
                assert fences is not None  # the fence check above passed
                attempt.check_picture(fences)
            except Exception:
                return _refused("policy_rejected", "picture path")
        return None

    async def _deliver(self, session: DeviceSession, attempt: _Attempt, command: Command) -> SendResult:
        """Send once. Once the permit was given, whatever goes wrong may only make the claim weaker."""
        refusal: SendResult | None = None
        binding_id: str | None = None

        async def permit() -> str | None:
            """The session may have been busy with a poll, so everything is checked again when it is free."""
            nonlocal refusal, binding_id
            refusal = await self._refusal(attempt, command)
            status = self._status(command.device_id)
            if refusal is None and status is not None:
                binding_id = status.binding_id
                attempt.begun = binding_id is not None
            return binding_id

        try:
            report: SendReport
            try:
                report = await session.send(command, permit)
            except Exception:  # the command may have left before the error
                report = "unknown" if attempt.begun else "not_sent"
            if refusal is not None:
                return refusal
            if report == "not_sent" or binding_id is None:
                return SendResult("unreachable_before_send", "the session did not send the command")
            if report == "refused":
                return SendResult("policy_rejected", "the device refused the command")
            shown = await self._reads_back(session, command, binding_id)
        except asyncio.CancelledError:  # the hub or the session is stopping, not the caller
            if not attempt.begun:
                raise
            return SendResult("delivery_unknown", "interrupted after the send")
        if not shown:
            return SendResult("delivery_unknown", "no readback after the send shows the wanted state")
        if report == "acknowledged":
            return SendResult("applied")
        return SendResult("converged_unattributed", "the wanted state is shown, but the send was not acknowledged")

    async def _reads_back(self, session: DeviceSession, command: Command, binding_id: str) -> bool:
        """Whether a new observation of the same bound device shows what the command wanted."""
        try:
            # A fast device answers within one step of a coarse clock. So the time may be equal, but the
            # observation must be another one than the session had when the send returned.
            sent_at, known = self._clock(), session.status().observation
            status = await session.refresh()
            current = self._status(command.device_id)  # the session may have been replaced meanwhile
            age = self._clock() - status.observation.observed_at if status.observation else None
            return (
                current is not None
                and status.binding_id == current.binding_id == binding_id
                and status.observation is not None
                and status.observation is not known
                and status.observation.observed_at >= sent_at
                and age is not None
                and timedelta(0) <= age <= self._max_observation_age
                and _shows(status.observation, command)
            )
        except Exception:  # a failed readback proves nothing
            return False

    def _status(self, device_id: str) -> SessionStatus | None:
        session = self._sessions.session(device_id)
        return session.status() if session else None


def _require(outcome: Outcome, holds: Callable[[], bool]) -> Callable[[], Outcome | None]:
    return lambda: None if holds() else outcome


def _refused(outcome: Outcome, check: str) -> SendResult:
    return SendResult(outcome, f"failed check: {check}")


def _shows(observation: DeviceObservation, command: Command) -> bool:
    if isinstance(command, Route):
        return observation.routes.get(command.destination) == command.source
    return observation.layouts.get(command.output) == command
