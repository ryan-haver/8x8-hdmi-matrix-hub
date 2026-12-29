"""Runs an accepted plan: locks its outputs, checks once more, then sends its steps in order.

It talks to the journal and the command gate, never to a session, and it sends
nothing twice. The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``,
section "Running". What they leave open is decided here:

- A run belongs to the executor, not to the task that asked for it. When that
  task is cancelled, for example because a client hung up, the run goes on to its end
  and gives its locks back. The same key returns its receipt. ``cancel`` stops a run.
- When the journal cannot record how a step ended, ``execute`` raises that error once
  the independent branches are done. It never returns an unfinished receipt of a run
  it has just made. When nobody waits for the run, the error is logged instead.
- A plan whose steps wait for each other, or that sets an output it does not lock, is
  refused before it reaches the journal.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from graphlib import CycleError, TopologicalSorter
from typing import Any, TypeVar

from .scene_types import (
    STATE_OF_OUTCOME,
    Command,
    CommandGate,
    Outcome,
    PlannedStep,
    PortRef,
    Receipt,
    ReceiptKey,
    SceneJournal,
    ScenePlan,
    SceneRefusedError,
    SendRequest,
    SendResult,
    StepState,
)

_LOG = logging.getLogger(__name__)

T = TypeVar("T")

#: More than the time limits of a session allow for one command with its readings.
LONGEST_STEP = timedelta(seconds=30)
LONGEST_RUN = timedelta(days=7)


class _CancelRequestedError(Exception):
    """The run was cancelled while it waited for something that is not a send."""


@dataclass
class _Run:
    """What this process knows about a run that is going."""

    run_id: str
    plan: ScenePlan
    #: Done as soon as a cancel is asked for, before the journal has written it.
    stop: asyncio.Future[None]
    #: Per step: done when every step in its ``after`` has ended.
    ready: dict[str, asyncio.Future[None]]
    #: How each step ended; None when the journal could not record it.
    ended: dict[str, StepState | None] = field(default_factory=dict)
    receipt: asyncio.Task[Receipt] = field(init=False)
    #: One per caller of ``execute``; cancelled when that caller is.
    waiters: list[asyncio.Future[Receipt]] = field(default_factory=list)
    cancel_write: asyncio.Task[Receipt] | None = None
    #: The first journal error that left the receipt incomplete.
    failure: Exception | None = None

    def wake_ready_steps(self) -> None:
        """In plan order, wherever the plan lists the steps they wait for."""
        for step in self.plan.steps:
            ready = self.ready[step.step_id]
            if not ready.done() and self.ended.keys() >= set(step.after):
                ready.set_result(None)


@dataclass
class _Locks:
    """One queue per output, in order of arrival. A claim waits only for the claims before it.

    A writer in the queue therefore holds back later readers and cannot starve. Every
    run queues for its ports in the same order, so no two runs wait for each other.
    """

    _queues: dict[PortRef, list[tuple[str, bool]]] = field(default_factory=dict)
    _released: asyncio.Event = field(default_factory=asyncio.Event)

    async def acquire(self, run_id: str, plan: ScenePlan) -> None:
        for port in sorted(plan.exclusive | plan.shared):
            claim = (run_id, port in plan.exclusive)
            self._queues.setdefault(port, []).append(claim)
            while self._must_wait(port, claim):
                await self._released.wait()

    def _must_wait(self, port: PortRef, claim: tuple[str, bool]) -> bool:
        queue = self._queues[port]
        earlier = queue[: queue.index(claim)]
        return bool(earlier) if claim[1] else any(exclusive for _, exclusive in earlier)

    def release(self, run_id: str) -> None:
        """Give back everything the run holds or waits for."""
        remaining = {port: [claim for claim in queue if claim[0] != run_id] for port, queue in self._queues.items()}
        self._queues = {port: queue for port, queue in remaining.items() if queue}
        self._released.set()
        self._released = asyncio.Event()


class Executor:
    """The ``SceneExecutor``. One instance per journal; its locks live in this process."""

    def __init__(
        self,
        journal: SceneJournal,
        gate: CommandGate,
        sleep: Callable[[float], Awaitable[None]],
        replan: Callable[[ScenePlan], Awaitable[ScenePlan]],
    ) -> None:
        """``sleep`` takes seconds. ``replan`` reads the devices afresh and plans the same scene again."""
        self._journal = journal
        self._gate = gate
        self._sleep = sleep
        self._replan = replan
        self._locks = _Locks()
        self._runs: dict[str, _Run] = {}
        self._accepting = asyncio.Lock()
        self._stopping = False
        #: Outputs of begun steps whose end could not be recorded. They count as fenced until the restart,
        #: when ``recover`` writes the fence.
        self._unrecorded: set[PortRef] = set()
        #: The commands under way: begun, and their end not recorded yet.
        self._sending: dict[PortRef, Command] = {}
        self._watchers: list[set[Command]] = []
        #: Clear while no command may begin.
        self._may_begin = asyncio.Event()
        self._may_begin.set()
        self._begun = 0
        self._none_begun = asyncio.Event()
        self._none_begun.set()
        #: The event loop keeps only weak references to tasks.
        self._calls: set[asyncio.Task[tuple[Receipt, _Run | None]]] = set()

    async def execute(self, plan: ScenePlan, key: ReceiptKey) -> Receipt:
        """Run the plan and return the finished receipt. A known key returns its receipt and sends nothing."""
        receipt, run = await self._accept(plan, key)
        return await self._ended(receipt, run)

    async def follow(self, receipt: Receipt) -> Receipt:
        """The finished receipt of a run that the journal knows. Starts nothing."""
        return await self._ended(receipt, self._runs.get(receipt.run_id))

    def is_running(self, run_id: str) -> bool:
        """Whether a local run can still send or finish writing its steps."""
        return run_id in self._runs

    async def _ended(self, receipt: Receipt, run: _Run | None) -> Receipt:
        if run is not None:
            waiter = asyncio.shield(run.receipt)
            run.waiters.append(waiter)
            return await waiter
        # The run may have ended since the journal answered.
        return receipt if receipt.finished else await self._journal.receipt(receipt.run_id) or receipt

    async def start(self, plan: ScenePlan, key: ReceiptKey) -> Receipt:
        """Start the run and return the receipt as accepted, so that a client can follow or cancel it by its run_id.

        A known key returns its receipt as it stands and starts nothing.
        """
        receipt, _ = await self._accept(plan, key)
        return receipt

    async def fenced_outputs(self) -> frozenset[PortRef]:
        """Outputs that an earlier send may still change at any time, also those whose fence could not be written."""
        fenced = frozenset(fence.output for fence in await self._journal.fences())
        return self.include_unrecorded(fenced)

    def include_unrecorded(self, fenced: frozenset[PortRef]) -> frozenset[PortRef]:
        """Include failed journal writes even in the final synchronous send check."""
        return fenced | self._unrecorded

    @contextmanager
    def commands_under_way(self) -> Iterator[set[Command]]:
        """A set of every command that is under way at some time inside this block. It grows meanwhile.

        A device that is read during a command may answer with the state before or after it.
        """
        seen = set(self._sending.values())
        self._watchers.append(seen)
        try:
            yield seen
        finally:
            self._watchers = [other for other in self._watchers if other is not seen]

    @asynccontextmanager
    async def paused(self) -> AsyncIterator[None]:
        """Inside, no command is under way and none begins. Runs wait and then go on. One caller at a time."""
        self._may_begin.clear()
        try:
            await self._none_begun.wait()
            yield
        finally:
            self._may_begin.set()

    async def cancel(self, run_id: str) -> Receipt:
        """Stop before the next step. Returns the receipt as it is now; a begun send still finishes."""
        run = self._runs.get(run_id)
        if run is None:
            return await self._journal.request_cancel(run_id)
        if run.cancel_write is None:
            _stop(run)  # first, so that nothing new begins while the journal writes, or if it fails
            run.cancel_write = asyncio.create_task(self._journal.request_cancel(run_id))
        return await asyncio.shield(run.cancel_write)

    async def stop(self) -> None:
        """For the end of the hub: accept nothing more, cancel every run and wait until they are over."""
        self._stopping = True
        while self._calls:  # a run that is being accepted would be missed below
            await asyncio.wait(set(self._calls))
        runs = list(self._runs.values())
        await asyncio.gather(*(self.cancel(run.run_id) for run in runs), return_exceptions=True)
        if runs:
            await asyncio.wait([run.receipt for run in runs])

    async def _accept(self, plan: ScenePlan, key: ReceiptKey) -> tuple[Receipt, _Run | None]:
        """The receipt, and its run while that is going. A caller that is cancelled does not stop this half way."""
        if self._stopping:
            raise SceneRefusedError("policy_rejected", "the hub is stopping")
        _check_plan(plan)
        call = asyncio.create_task(self._accept_and_run(plan, key))
        self._calls.add(call)
        call.add_done_callback(self._calls.discard)
        return await asyncio.shield(call)

    async def _accept_and_run(self, plan: ScenePlan, key: ReceiptKey) -> tuple[Receipt, _Run | None]:
        async with self._accepting:  # a second call with this key must find the run, not only its receipt
            receipt, new = await self._journal.accept(key, plan)
            if new:
                loop = asyncio.get_running_loop()
                ready = {step.step_id: loop.create_future() for step in plan.steps}
                run = _Run(receipt.run_id, plan, loop.create_future(), ready)
                self._runs[run.run_id] = run
                run.receipt = asyncio.create_task(self._run(run))
                run.receipt.add_done_callback(lambda _: _log_unseen_error(run))
            return receipt, self._runs.get(receipt.run_id)

    async def _run(self, run: _Run) -> Receipt:
        try:
            try:
                await self._unless_cancelled(run, self._locks.acquire(run.run_id, run.plan))
                run.plan = await self._unless_cancelled(run, self._check_again(run.plan))
            except _CancelRequestedError:
                for step in run.plan.steps:
                    await self._finish(run, step, "cancelled")
            except SceneRefusedError as refusal:
                for step in run.plan.steps:
                    await self._finish(run, step, "failed", refusal.outcome, refusal.detail)
            else:
                run.wake_ready_steps()
                async with asyncio.TaskGroup() as group:
                    for step in run.plan.steps:
                        group.create_task(self._step(run, step))
            await _cancel_written(run)
            if run.failure is not None:
                raise run.failure
            receipt = await self._journal.receipt(run.run_id)
            if receipt is None or not receipt.finished:
                raise RuntimeError(f"the journal has no finished receipt for run {run.run_id}")
            return receipt
        finally:
            self._locks.release(run.run_id)
            del self._runs[run.run_id]

    async def _check_again(self, plan: ScenePlan) -> ScenePlan:
        """With the locks held: is this still the plan that was accepted, on outputs that nothing else can change?

        It then is valid for as long as the run may take from now on, whatever its turn and its waits took.
        """
        try:
            if await self.fenced_outputs() & (plan.exclusive | plan.shared):
                raise SceneRefusedError("policy_rejected", "an earlier send to an output of this scene may still land")
            fresh = await self._replan(plan)
            if (fresh.request_digest, fresh.exclusive, fresh.shared) != (
                plan.request_digest,
                plan.exclusive,
                plan.shared,
            ):
                raise SceneRefusedError("policy_rejected", "the devices changed and the scene now needs another plan")
            return replace(plan, expires_at=fresh.expires_at + _longest(plan))
        except SceneRefusedError:
            raise
        except Exception as error:  # its text may hold an address, so it stays out of the receipt
            raise SceneRefusedError("policy_rejected", "the scene could not be checked again") from error

    async def _step(self, run: _Run, step: PlannedStep) -> None:
        state: StepState | None = None
        try:
            state = await self._run_step(run, step)
        except _CancelRequestedError:
            state = await self._finish(run, step, "cancelled")
        finally:
            run.ended[step.step_id] = state
            run.wake_ready_steps()

    async def _run_step(self, run: _Run, step: PlannedStep) -> StepState | None:
        await self._unless_cancelled(run, run.ready[step.step_id])
        for earlier in step.after:
            if run.ended[earlier] != "confirmed":
                return await self._finish(run, step, "skipped", detail=f"{earlier} was not confirmed")
        if step.command is None:
            try:
                await self._unless_cancelled(run, self._sleep(step.wait_ms / 1000))
            except _CancelRequestedError:
                raise
            except Exception:
                return await self._finish(run, step, "failed", detail="the wait did not run to its end")
            return await self._finish(run, step, "confirmed")
        return await self._send(run, step, step.command)

    async def _send(self, run: _Run, step: PlannedStep, command: Command) -> StepState | None:
        async with self._turn(run, command.device_id):
            while not self._may_begin.is_set():
                await self._unless_cancelled(run, self._may_begin.wait())
            self._begun += 1
            self._none_begun.clear()
            try:
                return await self._begin_and_send(run, step, command)
            finally:
                self._begun -= 1
                if not self._begun:
                    self._none_begun.set()

    @asynccontextmanager
    async def _turn(self, run: _Run, device_id: str) -> AsyncIterator[None]:
        """A step begins only when the gate can take it, so that one that waits for others can still be cancelled."""
        turn = self._gate.turn(device_id)
        entered = asyncio.ensure_future(turn.__aenter__())
        try:
            await self._unless_cancelled(run, entered)
            yield
        finally:
            if entered.done() and not entered.cancelled():  # also when the cancel came at the same moment
                await turn.__aexit__(None, None, None)

    async def _begin_and_send(self, run: _Run, step: PlannedStep, command: Command) -> StepState | None:
        try:
            await self._journal.begin_attempt(run.run_id, step.step_id)
        except Exception:
            if await self._is_cancelled(run):
                raise _CancelRequestedError from None
            return await self._finish(run, step, "failed", "policy_rejected", "the intent could not be recorded")
        # Begun: from here the step runs to its end, whatever happens to the run.
        self._sending[command.output] = command
        for seen in self._watchers:
            seen.add(command)
        recorded: StepState | None = None
        try:
            try:
                result = await self._gate.send(SendRequest(run.run_id, step, run.plan))
                state = STATE_OF_OUTCOME[result.outcome]
            except (Exception, asyncio.CancelledError):  # a connection that closed, perhaps after the send
                result = SendResult("delivery_unknown", "the gate did not say what happened")
                state = "unknown"
            recorded = await self._finish(run, step, state, result.outcome, result.detail)
            return recorded
        finally:
            if recorded is None:
                self._unrecorded.add(command.output)
            del self._sending[command.output]

    async def _finish(
        self, run: _Run, step: PlannedStep, state: StepState, outcome: Outcome | None = None, detail: str = ""
    ) -> StepState | None:
        """Record how a step ended. None when that failed: then nothing may build on the step."""
        if state == "cancelled":
            await _cancel_written(run)
        try:
            await self._journal.finish_step(run.run_id, step.step_id, state, outcome, detail)
        except Exception as error:
            run.failure = run.failure or error
            return None
        return state

    async def _is_cancelled(self, run: _Run) -> bool:
        """Whether the journal refused to begin a step because of a cancel, also one it got from elsewhere."""
        if not run.stop.done():
            try:
                receipt = await self._journal.receipt(run.run_id)
            except Exception:
                return False
            if receipt is not None and receipt.cancel_requested:
                _stop(run)
        return run.stop.done()

    async def _unless_cancelled(self, run: _Run, work: Awaitable[T]) -> T:
        """The result of ``work``, or ``_CancelRequestedError`` at once when the run is cancelled. Never for a send."""
        task = asyncio.ensure_future(work)
        waiting: set[asyncio.Future[Any]] = {task, run.stop}
        try:
            if not run.stop.done():
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if run.stop.done():
                raise _CancelRequestedError
            if task.cancelled():  # from inside, for example by a connection that closed; not a cancel of this run
                raise SceneRefusedError("policy_rejected", "the check was broken off")
            return task.result()
        finally:
            task.cancel()


def _longest(plan: ScenePlan) -> timedelta:
    """How long the run may take when every step is slow and none runs beside another."""
    return execution_budget(sum(step.wait_ms for step in plan.steps), len(plan.steps))


def execution_budget(waits_ms: int, steps: int) -> timedelta:
    """Upper bound shared by scene execution and paired source reservations."""
    seconds = waits_ms / 1000 + LONGEST_STEP.total_seconds() * steps
    return timedelta(seconds=min(seconds, LONGEST_RUN.total_seconds()))


def _check_plan(plan: ScenePlan) -> None:
    """Refuse a plan that could not run to its end, or would set an output without its lock."""
    order = {step.step_id: step.after for step in plan.steps}
    if len(order) != len(plan.steps):
        raise SceneRefusedError("policy_rejected", "two steps have the same ID")
    for step in plan.steps:
        if not order.keys() >= set(step.after):
            raise SceneRefusedError("policy_rejected", "a step waits for one that does not exist", step.step_id)
        if step.command is not None and step.command.output not in plan.exclusive:
            raise SceneRefusedError("policy_rejected", "a step sets an output that is not exclusive", step.step_id)
    try:
        TopologicalSorter(order).prepare()
    except CycleError:
        raise SceneRefusedError("policy_rejected", "steps wait for each other") from None


def _stop(run: _Run) -> None:
    if not run.stop.done():
        run.stop.set_result(None)


async def _cancel_written(run: _Run) -> None:
    """The receipt says that a cancel was asked for before it says what the cancel stopped."""
    if run.cancel_write is not None:
        await asyncio.wait({run.cancel_write})


def _log_unseen_error(run: _Run) -> None:
    """Only the type of the error: its text may hold an address."""
    if run.receipt.cancelled():  # the hub stops; ``recover`` settles the receipt
        return
    error = run.receipt.exception()  # also keeps asyncio from logging the text itself
    if error is not None and all(waiter.cancelled() for waiter in run.waiters):
        _LOG.error("Scene run %s ended with %s", run.run_id, type(error).__name__)
