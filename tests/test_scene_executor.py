"""3C: the executor that locks, orders and runs the steps of an accepted plan.

The fixture ``scene_executor_v1.json`` holds expected results worked out by another
model from the rules in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``, without this
code. Change the rules and the fixture together, never the fixture to fit the code.

Journal, gate, sleep and planner are small doubles. No clock, network or real pause:
``settle`` lets every task run until all of them wait for something.
"""

from __future__ import annotations

import ast
import asyncio
import gc
import json
import logging
import random
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.domain import scene_executor
from hub.domain.scene_executor import Executor
from hub.domain.scene_types import (
    STATE_OF_OUTCOME,
    Command,
    Fence,
    Outcome,
    PlannedStep,
    PortRef,
    Receipt,
    ReceiptKey,
    Route,
    ScenePlan,
    SceneRefusedError,
    SendRequest,
    SendResult,
    SetLayout,
    StepRecord,
    StepState,
)

pytestmark = pytest.mark.mock

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "scene_executor_v1.json").read_text(encoding="utf-8")
)["cases"]


# ------------------------------------------------------------------- doubles


class JournalDownError(Exception):
    """Stands for a full disk or a locked database."""


class Journal:
    """Keeps receipts in memory and is strict about the order of calls.

    ``fail_before`` and ``fail_after`` name calls that raise without or in spite of
    having stored their change: a method name, or the name with a step or key.
    """

    def __init__(self) -> None:
        self.receipts: dict[str, Receipt] = {}
        self.fence_set: set[Fence] = set()
        self.claimed: set[tuple[str, str]] = set()
        self.fail_before: set[str] = set()
        self.fail_after: set[str] = set()
        self.fail_once: set[str] = set()
        self.after: dict[str, Callable[[str], Awaitable[Any]]] = {}
        self.begins = 0
        self.cancel_may_be_written = asyncio.Event()
        self.cancel_may_be_written.set()

    async def _enter(self, *names: str) -> None:
        await asyncio.sleep(0)
        for name in names:
            if name in self.fail_before or name in self.fail_once:
                self.fail_once.discard(name)
                raise JournalDownError(name)

    async def _leave(self, run_id: str, *names: str) -> None:
        await asyncio.sleep(0)
        for name in names:
            if name in self.after:
                await self.after[name](run_id)
            if name in self.fail_after:
                raise JournalDownError(name)

    def of_key(self, key: ReceiptKey) -> Receipt | None:
        return next((receipt for receipt in self.receipts.values() if receipt.key == key), None)

    def _state(self, run_id: str, step_id: str) -> StepState:
        return next(step.state for step in self.receipts[run_id].steps if step.step_id == step_id)

    def _set(self, run_id: str, record: StepRecord) -> None:
        receipt = self.receipts[run_id]
        steps = tuple(record if step.step_id == record.step_id else step for step in receipt.steps)
        self.receipts[run_id] = replace(receipt, steps=steps)

    async def accept(self, key: ReceiptKey, plan: ScenePlan) -> tuple[Receipt, bool]:
        names = ("accept", f"accept:{key.idempotency_key}")
        await self._enter(*names)
        known = self.of_key(key)
        if known is not None:
            if known.request_digest != plan.request_digest:
                raise SceneRefusedError("idempotency_conflict", "the key belongs to another request")
            return known, False
        steps = tuple(StepRecord(step.step_id, "pending") for step in plan.steps)
        receipt = Receipt(f"run-{len(self.receipts) + 1}", key, plan.request_digest, plan.scene_id, steps)
        self.receipts[receipt.run_id] = receipt
        await self._leave(receipt.run_id, *names)
        return receipt, True

    async def begin_attempt(self, run_id: str, step_id: str) -> None:
        self.begins += 1
        names = ("begin_attempt", f"begin_attempt:{step_id}")
        await self._enter(*names)
        if self.receipts[run_id].cancel_requested:
            raise SceneRefusedError("policy_rejected", "the run is cancelled", step_id)
        assert self._state(run_id, step_id) == "pending"
        self._set(run_id, StepRecord(step_id, "attempting"))
        await self._leave(run_id, *names)

    async def finish_step(
        self, run_id: str, step_id: str, state: StepState, outcome: Outcome | None, detail: str = ""
    ) -> Receipt:
        names = ("finish_step", f"finish_step:{step_id}")
        await self._enter(*names)
        before = self._state(run_id, step_id)
        assert before in ("pending", "attempting"), f"{step_id} was already {before}"
        if before == "attempting" and state == "cancelled":
            raise SceneRefusedError("policy_rejected", "a begun step cannot be cancelled", step_id)
        assert not (before == "pending" and state == "unknown"), "a step must begin before it can be unknown"
        assert not (before == "pending" and outcome == "applied"), "a step must begin before it can be applied"
        if state == "unknown":
            self.fence_set.add(Fence(self.outputs[run_id, step_id], run_id, step_id))
        self._set(run_id, StepRecord(step_id, state, outcome, detail))
        await self._leave(run_id, *names)
        return self.receipts[run_id]

    async def request_cancel(self, run_id: str) -> Receipt:
        await self._enter("request_cancel")
        await self.cancel_may_be_written.wait()
        self.receipts[run_id] = replace(self.receipts[run_id], cancel_requested=True)
        return self.receipts[run_id]

    async def receipt(self, run_id: str) -> Receipt | None:
        await self._enter("receipt")
        return self.receipts.get(run_id)

    async def is_attempting(self, run_id: str, step_id: str) -> bool:
        return self._state(run_id, step_id) == "attempting"

    #: Filled by the gate double: which output a step sets. The real journal keeps the plan.
    outputs: dict[tuple[str, str], PortRef]

    async def claim_send(self, run_id: str, step_id: str, request_digest: str) -> bool:
        fits = self.receipts[run_id].request_digest == request_digest
        if not fits or (run_id, step_id) in self.claimed or not await self.is_attempting(run_id, step_id):
            return False
        self.claimed.add((run_id, step_id))
        return True

    async def recover(self) -> tuple[Receipt, ...]:
        raise AssertionError("the executor never recovers by itself")

    async def fences(self) -> frozenset[Fence]:
        await self._enter("fences")
        return frozenset(self.fence_set)

    async def release_fence(self, fence: Fence, principal_id: str, reason: str) -> None:
        raise AssertionError("the executor never releases a fence")


class Gate:
    """Answers as told, ``applied`` unless told otherwise, and notes what was sent. ``hold`` keeps a send going."""

    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        journal.outputs = {}
        self.answers: dict[PortRef, Outcome | BaseException] = {}
        self.held: dict[PortRef, asyncio.Event] = {}
        self.sent: list[PortRef] = []
        self.on_send: Callable[[SendRequest], None] = lambda request: None
        self.turns: dict[str, asyncio.Lock] = {}  # a device without one takes several commands at a time
        self.on_done: Callable[[SendRequest], None] = lambda request: None

    def turn(self, device_id: str) -> asyncio.Lock:
        return self.turns.get(device_id) or asyncio.Lock()

    def hold(self, *outputs: PortRef) -> None:
        self.held |= {output: asyncio.Event() for output in outputs}

    async def send(self, request: SendRequest) -> SendResult:
        assert request.step.command is not None, "a wait never goes to the gate"
        output = request.step.command.output
        self.journal.outputs[request.run_id, request.step.step_id] = output
        claimed = await self.journal.claim_send(request.run_id, request.step.step_id, request.plan.request_digest)
        assert claimed, "the intent must be durable before the gate is called, and used once"
        self.sent.append(output)
        self.on_send(request)
        if output in self.held:
            await self.held[output].wait()
        await asyncio.sleep(0)
        self.on_done(request)
        answer = self.answers.get(output, "applied")
        if isinstance(answer, BaseException):
            raise answer
        return SendResult(answer)


class Sleep:
    """Ends at once, or only when it is cancelled."""

    def __init__(self) -> None:
        self.seconds: list[float] = []
        self.endless = False
        self.stopped = 0

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)
        if self.endless:
            try:
                await asyncio.Event().wait()
            finally:
                self.stopped += 1


async def same_plan(plan: ScenePlan) -> ScenePlan:
    """A later preview of the same request: equal, but not the same object."""
    return replace(plan)


class Rig:
    """An executor over doubles."""

    def __init__(self, replan: Callable[[ScenePlan], Awaitable[ScenePlan]] = same_plan) -> None:
        self.journal = Journal()
        self.gate = Gate(self.journal)
        self.sleep = Sleep()
        self.executor = Executor(self.journal, self.gate, self.sleep, replan)

    def start(self, plan: ScenePlan, name: str = "key-1") -> asyncio.Task[Receipt]:
        return asyncio.create_task(self.executor.execute(plan, key(name)))

    async def run(self, plan: ScenePlan, name: str = "key-1") -> Receipt:
        return await ended(self.start(plan, name))

    async def accept(self, plan: ScenePlan, name: str = "key-1") -> Receipt:
        """What ``Executor.start`` returns, which must not wait for the run."""
        return await ended(asyncio.create_task(self.executor.start(plan, key(name))))


async def settle() -> None:
    for _ in range(300):
        await asyncio.sleep(0)


async def ended(task: asyncio.Task[Receipt]) -> Receipt:
    """The result, without waiting forever for a run that hangs."""
    await settle()
    assert task.done(), "the run hangs"
    return task.result()


def key(name: str) -> ReceiptKey:
    return ReceiptKey("install-a", "caller", name)


def out(name: str) -> PortRef:
    """``a1`` is output 1 of matrix a."""
    return PortRef(f"matrix-{name[0]}", f"out-{name[1:]}")


def step(step_id: str, name: str, after: Iterable[str] = (), source: str = "in-1") -> PlannedStep:
    output = out(name)
    return PlannedStep(step_id, Route(PortRef(output.device_id, source), output), after=tuple(after))


def wait(step_id: str, milliseconds: int, after: Iterable[str] = ()) -> PlannedStep:
    return PlannedStep(step_id, None, milliseconds, tuple(after))


def plan_of(*steps: PlannedStep, shared: Iterable[str] = (), scene_id: str = "scene-a") -> ScenePlan:
    return ScenePlan(
        installation_id="install-a",
        scene_id=scene_id,
        scene_revision="1" * 64,
        dependency_revisions=(),
        topology_revision="2" * 64,
        policy_revision="3" * 64,
        authority_epoch=1,
        principal_id="caller",
        expires_at=datetime(2026, 12, 21, 12, 5, tzinfo=UTC),
        steps=steps,
        exclusive=frozenset(step.command.output for step in steps if step.command),
        shared=frozenset(map(out, shared)),
    )


def states(receipt: Receipt) -> dict[str, StepState]:
    return {step.step_id: step.state for step in receipt.steps}


# ------------------------------------------------------- independent vectors


def _port(text: str) -> PortRef:
    return PortRef(*text.split("/"))


def _command(given: dict[str, Any]) -> Command:
    if given["kind"] == "route":
        return Route(_port(given["source"]), _port(given["destination"]))
    return SetLayout(_port(given["output"]), given["mode"], _port(given["input"]) if given["input"] else None)


def _plan(given: dict[str, Any]) -> ScenePlan:
    steps = tuple(
        PlannedStep(
            step["step_id"],
            _command(step["command"]) if step["command"] else None,
            step["wait_ms"],
            tuple(step["after"]),
        )
        for step in given["steps"]
    )
    ports = {name: frozenset(map(_port, given[name])) for name in ("exclusive", "shared")}
    dependencies = tuple((scene, revision) for scene, revision in given["dependency_revisions"])
    expires_at = datetime.fromisoformat(given["expires_at"])
    return ScenePlan(**given | ports | {"steps": steps, "dependency_revisions": dependencies, "expires_at": expires_at})


class VectorRig:
    """Plays one vector: the sessions it describes sit behind a gate that follows the table "Sending"."""

    def __init__(self, given: dict[str, Any]) -> None:
        self.given = given
        self.sessions: dict[str, dict[str, Any]] = given["sessions"]
        self.journal = Journal()
        self.journal.outputs = {}
        faults = given.get("journal_faults", {})
        self.journal.fail_before = {f"accept:{name}" for name in faults.get("accept_fail_keys", [])}
        self.journal.fail_before |= {f"begin_attempt:{name}" for name in faults.get("begin_attempt_fail_steps", [])}
        self.journal.fail_once = {f"begin_attempt:{name}" for name in faults.get("begin_attempt_fail_once_steps", [])}
        for fence in given.get("initial_fences", []):
            self.journal.fence_set.add(Fence(_port(fence["output"]), fence["run_id"], fence["step_id"]))
        self.executor = Executor(self.journal, self, self.sleep, self.replan)
        self.pauses: list[str] = []
        self.resumed = asyncio.Event()
        self.sends: list[dict[str, Any]] = []
        self.keys: list[tuple[ScenePlan, str]] = []
        self.names: dict[str, str] = {}
        self.handles: dict[str, asyncio.Task[Receipt]] = {}
        self.results: list[Receipt | Exception] = []
        self.finished: list[str] = []

    async def _pause_at(self, point: str) -> None:
        for pause in self.pauses:
            if pause.removesuffix(":first") == point:
                self.pauses.remove(pause)
                await self.resumed.wait()
                return

    async def sleep(self, seconds: float) -> None:
        for pause in self.pauses:
            if pause.startswith("wait:"):
                await self._pause_at(pause)
                return

    async def replan(self, plan: ScenePlan) -> ScenePlan:
        answer = self.given["replan"]
        if "result" not in answer:
            answer = answer[next(name for known, name in self.keys if known is plan)]
        if answer["result"] == "refused":
            raise SceneRefusedError(answer["outcome"], "refused by the planner")
        if answer["result"] == "different":
            return replace(plan, **{name: frozenset(map(_port, answer[name])) for name in ("exclusive", "shared")})
        return replace(plan)

    def turn(self, device_id: str) -> asyncio.Lock:
        return asyncio.Lock()  # as many at a time as the vector wants

    async def send(self, request: SendRequest) -> SendResult:
        command = request.step.command
        assert command is not None
        session = self.sessions[command.device_id]
        self.journal.outputs[request.run_id, request.step.step_id] = command.output
        if session["state"] != "ready":
            return SendResult("unreachable_before_send")
        if session["binding_id"] is None:
            return SendResult("binding_unverified")
        assert await self.journal.claim_send(request.run_id, request.step.step_id, request.plan.request_digest)
        self.sends.append(
            {"device_id": command.device_id, "binding_id": session["binding_id"], "command": _as_given(command)}
        )
        await self._pause_at(f"session.send:{command.device_id}")
        reports = session.get("send_reports_sequence")
        report = reports.pop(0) if reports else session["send_report"]
        if report in ("not_sent", "refused"):
            return SendResult("unreachable_before_send" if report == "not_sent" else "policy_rejected")
        await self._pause_at(f"session.refresh:{command.device_id}")
        if self._shows(session, command):
            return SendResult("applied" if report == "acknowledged" else "converged_unattributed")
        return SendResult("delivery_unknown")

    def _shows(self, session: dict[str, Any], command: Command) -> bool:
        now = self.given["now"]
        if datetime.fromisoformat(session.get("refresh_observed_at", now)) < datetime.fromisoformat(now):
            return False  # an observation from before the send is no readback
        if session.get("echo_sent_route_on_refresh"):
            return True
        output = "/".join((command.output.device_id, command.output.port_id))
        given = _as_given(command)
        if isinstance(command, Route):
            return bool(session["refresh_routes"].get(output) == given["source"])
        return bool(session["refresh_layouts"].get(output) == given)

    async def play(self, action: dict[str, Any]) -> None:
        call = action["call"]
        if call == "session.set_status":
            self.sessions[action["device_id"]] |= {"send_report": "acknowledged"} | {
                name: action[name] for name in ("state", "binding_id", "observation")
            }
        elif call == "executor.cancel":
            self.results.append(await self.executor.cancel(self.names[action["run_id"]]))
        elif call == "executor.resume_and_await":
            self.resumed.set()
            await settle()
            for handle in action["handles"]:
                self.results.append(await ended(self.handles[handle]))
        else:
            await self._execute(action)

    async def _execute(self, action: dict[str, Any]) -> None:
        if "pause_during" in action:
            self.pauses.append(action["pause_during"])
        if "on_after_accept" in action:
            self.journal.after["accept"] = self.executor.cancel
        if "on_after_begin_attempt_step_1" in action:
            self.journal.after["begin_attempt:step-1"] = self.executor.cancel
        plan, receipt_key = _plan(action["plan"]), ReceiptKey(**action["key"])
        self.keys.append((plan, receipt_key.idempotency_key))
        task = asyncio.create_task(self.executor.execute(plan, receipt_key))
        task.add_done_callback(lambda _: self.finished.append(receipt_key.idempotency_key))
        await settle()
        accepted = self.journal.of_key(receipt_key)
        if "save_run_id_as" in action and accepted is not None:
            self.names["$" + action["save_run_id_as"]] = accepted.run_id
        if "handle" in action:
            self.handles[action["handle"]] = task
            return
        try:
            self.results.append(await ended(task))
        except (SceneRefusedError, JournalDownError) as error:
            self.results.append(error)

    def check_receipt(self, receipt: Receipt | Exception, expected: dict[str, Any]) -> None:
        assert isinstance(receipt, Receipt)
        if "run_id" in expected:
            assert receipt.run_id == self.names[expected["run_id"]]
        assert receipt.finished is expected["finished"]
        if "cancel_requested" in expected:
            assert receipt.cancel_requested is expected["cancel_requested"]
        assert [step.step_id for step in receipt.steps] == [step["step_id"] for step in expected["steps"]]
        for actual, step in zip(receipt.steps, expected["steps"], strict=True):
            assert {name: getattr(actual, name) for name in step} == step


def _as_given(command: Command) -> dict[str, Any]:
    def text(port: PortRef | None) -> str | None:
        return f"{port.device_id}/{port.port_id}" if port else None

    if isinstance(command, Route):
        return {"kind": "route", "source": text(command.source), "destination": text(command.destination)}
    return {"kind": "set_layout", "output": text(command.output), "mode": command.mode, "input": text(command.input)}


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
async def test_independent_vectors(case):
    case = json.loads(json.dumps(case))  # a set_status step changes its session
    rig, expected = VectorRig(case["given"]), case["expect"]
    for action in case["do"]:
        await rig.play(action)

    assert rig.sends == expected["sends"]
    assert len(rig.sends) == expected["send_count"]
    fences = {
        Fence(_port(fence["output"]), rig.names.get(fence["run_id"], fence["run_id"]), fence["step_id"])
        for fence in expected["fences"]
    }
    assert rig.journal.fence_set == fences
    if "completion_order" in expected:
        assert rig.finished == expected["completion_order"]
    for name, which in (("first", 0), ("second", 1)):
        assert isinstance(rig.results[which], Exception) if expected.get(f"{name}_call_raises") else True
        if f"{name}_receipt" in expected:
            rig.check_receipt(rig.results[which], expected[f"{name}_receipt"])
    if "receipt" in expected:
        rig.check_receipt(rig.results[-1], expected["receipt"])
    for number in (1, 2):
        if f"exec_{number}_receipt" in expected:
            rig.check_receipt(rig.handles[f"exec-{number}"].result(), expected[f"exec_{number}_receipt"])
    last = rig.results[-1]
    if "same_run_id_as" in expected:
        assert isinstance(last, Receipt) and last.run_id == rig.names[expected["same_run_id_as"]]
    if isinstance(last, SceneRefusedError):
        assert last.outcome == expected["outcome"]
    elif expected["outcome"] in STATE_OF_OUTCOME:  # the other words, such as "partial_failure", are only a summary
        assert isinstance(last, Receipt) and expected["outcome"] in [step.outcome for step in last.steps]


# ------------------------------------------------------------ order of steps


async def test_after_decides_the_order_and_not_the_list():
    rig = Rig()
    receipt = await rig.run(plan_of(step("step-1", "a1", after=["step-3"]), step("step-2", "a2"), step("step-3", "a3")))
    assert set(states(receipt).values()) == {"confirmed"}
    assert rig.gate.sent.index(out("a3")) < rig.gate.sent.index(out("a1"))


async def test_independent_branches_are_on_their_way_at_the_same_time():
    rig = Rig()
    rig.gate.hold(out("a1"), out("b1"))
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1"), step("step-3", "c1", ["step-1", "step-2"])))
    await settle()
    assert rig.gate.sent == [out("a1"), out("b1")]
    rig.gate.held[out("b1")].set()
    await settle()
    assert out("c1") not in rig.gate.sent, "it must wait for both"
    rig.gate.held[out("a1")].set()
    assert (await ended(task)).finished
    assert rig.gate.sent[-1] == out("c1")


async def test_steps_that_become_ready_together_start_in_plan_order():
    rig = Rig()
    await rig.run(
        plan_of(
            step("step-1", "a1"),
            step("step-2", "a2", ["step-1", "step-5"]),
            step("step-3", "a3", ["step-5"]),
            step("step-4", "a4", ["step-5", "step-1"]),
            step("step-5", "a5"),
        )
    )
    assert rig.gate.sent == [out(name) for name in ("a1", "a5", "a2", "a3", "a4")]


@pytest.mark.parametrize("answer", ["delivery_unknown", "converged_unattributed", "policy_rejected"])
async def test_nothing_builds_on_a_step_that_is_not_confirmed(answer):
    rig = Rig()
    rig.gate.answers[out("a1")] = answer
    receipt = await rig.run(
        plan_of(
            step("step-1", "a1"), step("step-2", "b1", ["step-1"]), step("step-3", "c1", ["step-2"]), step("s4", "d1")
        )
    )
    assert rig.gate.sent == [out("a1"), out("d1")]
    assert states(receipt) == {
        "step-1": STATE_OF_OUTCOME[answer],
        "step-2": "skipped",
        "step-3": "skipped",
        "s4": "confirmed",
    }


@pytest.mark.parametrize("answer", [ConnectionError("10.0.0.7 is gone"), asyncio.CancelledError(), "accepted"])
async def test_a_gate_that_breaks_leaves_the_step_unknown_and_fenced(answer):
    """The send may have landed, so neither "failed" nor a second try would be honest."""
    rig = Rig()
    rig.gate.answers[out("a1")] = answer
    receipt = await rig.run(plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]), step("step-3", "c1")))
    assert receipt.steps[0].outcome == "delivery_unknown"
    assert states(receipt) == {"step-1": "unknown", "step-2": "skipped", "step-3": "confirmed"}
    assert "10.0.0.7" not in receipt.steps[0].detail
    assert rig.journal.fence_set == {Fence(out("a1"), receipt.run_id, "step-1")}
    assert rig.gate.sent == [out("a1"), out("c1")]


async def test_a_wait_takes_its_milliseconds_and_never_reaches_the_gate():
    rig = Rig()
    receipt = await rig.run(plan_of(wait("step-1", 250), step("step-2", "a1", ["step-1"])))
    assert rig.sleep.seconds == [0.25]
    assert receipt.steps[0] == StepRecord("step-1", "confirmed", None)
    assert rig.gate.sent == [out("a1")]


@pytest.mark.parametrize(
    "plan",
    [
        plan_of(step("step-1", "a1", ["step-2"]), step("step-2", "a2", ["step-1"]), step("step-3", "a3")),
        plan_of(step("step-1", "a1"), step("step-2", "a2", ["step-9"])),
        plan_of(step("step-1", "a1"), step("step-1", "a2")),
        replace(plan_of(step("step-1", "a1"), step("step-2", "a2")), exclusive=frozenset({out("a1")})),
    ],
    ids=["steps wait for each other", "unknown step", "double ID", "output without a lock"],
)
async def test_a_plan_that_cannot_run_safely_is_refused_whole(plan):
    rig = Rig()
    with pytest.raises(SceneRefusedError) as refusal:
        await rig.run(plan)
    assert refusal.value.outcome == "policy_rejected"
    assert rig.gate.sent == [] and rig.journal.receipts == {}


# --------------------------------------------------------------------- locks


async def test_a_writer_does_not_starve_behind_a_stream_of_readers():
    rig = Rig()
    rig.gate.hold(out("b1"), out("b2"))
    reader = rig.start(plan_of(step("step-1", "b1"), shared=["a1"]), "reader-1")
    await settle()
    writer = rig.start(plan_of(step("step-1", "a1")), "writer")
    await settle()
    late = rig.start(plan_of(step("step-1", "b2"), shared=["a1"]), "reader-2")
    await settle()
    assert rig.gate.sent == [out("b1")], "the later reader must queue behind the writer"
    rig.gate.held[out("b1")].set()
    await ended(reader)
    await ended(writer)
    assert rig.gate.sent == [out("b1"), out("a1"), out("b2")]
    rig.gate.held[out("b2")].set()
    await ended(late)


async def test_many_overlapping_runs_all_finish_and_never_break_a_lock():
    rig = Rig()
    rng = random.Random(3)
    going: list[ScenePlan] = []

    def begin(request: SendRequest) -> None:
        for other in going:
            if other is not request.plan:
                assert not other.exclusive & (request.plan.exclusive | request.plan.shared)
                assert not other.shared & request.plan.exclusive
        going.append(request.plan)

    rig.gate.on_send = begin
    rig.gate.on_done = lambda request: going.remove(request.plan)
    names = ["a1", "a2", "b1", "b2", "c1"]
    tasks = []
    for number in range(40):
        rng.shuffle(names)
        exclusive, shared = names[: rng.randint(1, 3)], names[3 : rng.randint(3, 5)]
        steps = [step(f"step-{i}", name, [f"step-{i - 1}"] if i else []) for i, name in enumerate(exclusive)]
        tasks.append(rig.start(plan_of(*steps, shared=shared), f"key-{number}"))
    for _ in range(20):
        await settle()
    assert all(task.done() for task in tasks), "some runs wait for each other"
    assert all(set(states(task.result()).values()) == {"confirmed"} for task in tasks)


# ------------------------------------------------------------------ same key


async def test_the_same_key_during_the_run_waits_for_it_and_sends_nothing():
    rig = Rig()
    rig.gate.hold(out("a1"))
    plan = plan_of(step("step-1", "a1"))
    calls = [rig.start(plan), rig.start(plan)]
    await settle()
    calls.append(rig.start(plan))
    await settle()
    assert not any(call.done() for call in calls)
    rig.gate.held[out("a1")].set()
    receipts = [await ended(call) for call in calls]
    assert receipts[0] == receipts[1] == receipts[2]
    assert states(receipts[0]) == {"step-1": "confirmed"}
    assert rig.gate.sent == [out("a1")]


async def test_the_same_key_for_another_request_is_refused_while_the_first_goes_on():
    rig = Rig()
    rig.gate.hold(out("a1"))
    first = rig.start(plan_of(step("step-1", "a1")))
    await settle()
    with pytest.raises(SceneRefusedError) as refusal:
        await rig.run(plan_of(step("step-1", "a2")))
    assert refusal.value.outcome == "idempotency_conflict"
    rig.gate.held[out("a1")].set()
    assert (await ended(first)).finished
    assert rig.gate.sent == [out("a1")]


async def test_a_key_from_before_a_restart_gives_its_receipt_and_sends_nothing():
    rig = Rig()
    plan = plan_of(step("step-1", "a1"))
    old, _ = await rig.journal.accept(key("key-1"), plan)
    assert await rig.run(plan) == old
    assert rig.gate.sent == []


# --------------------------------------------------------------------- start


async def test_start_gives_the_run_id_while_the_run_goes_on():
    rig = Rig()
    rig.gate.hold(out("a1"))
    plan = plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]))
    accepted = await rig.accept(plan)
    assert accepted.run_id == "run-1" and states(accepted) == {"step-1": "pending", "step-2": "pending"}
    await settle()
    assert rig.gate.sent == [out("a1")]
    waiting = rig.start(plan)  # execute with the same key waits for the run that start began
    await rig.executor.cancel(accepted.run_id)
    rig.gate.held[out("a1")].set()
    assert states(await ended(waiting)) == {"step-1": "confirmed", "step-2": "cancelled"}
    assert rig.gate.sent == [out("a1")]


async def test_start_with_a_known_key_returns_the_receipt_as_it_stands_and_starts_nothing():
    rig = Rig()
    rig.gate.hold(out("a1"))
    plan = plan_of(step("step-1", "a1"))
    await rig.accept(plan)
    await settle()
    assert states(await rig.accept(plan)) == {"step-1": "attempting"}
    rig.gate.held[out("a1")].set()
    await settle()
    assert states(await rig.accept(plan)) == {"step-1": "confirmed"}
    await settle()
    assert rig.gate.sent == [out("a1")] and len(rig.journal.receipts) == 1


async def test_start_reports_what_is_refused_before_there_is_a_run():
    rig = Rig()
    rig.journal.fail_once = {"accept"}
    with pytest.raises(JournalDownError):
        await rig.accept(plan_of(step("step-1", "a1")))
    with pytest.raises(SceneRefusedError):
        await rig.accept(plan_of(step("step-1", "a1", ["step-1"])))
    await settle()
    assert rig.gate.sent == [] and rig.journal.receipts == {}


@pytest.mark.parametrize("caller", ["start", "execute, then gone", "execute"])
async def test_an_error_that_nobody_waits_for_is_logged_without_its_text(caller, caplog):
    rig = Rig()
    rig.gate.hold(out("a1"))
    rig.journal.fail_before = {"finish_step:step-1"}  # also the text of the error
    plan = plan_of(step("step-1", "a1"))
    if caller == "start":
        await rig.accept(plan)
    else:
        task = rig.start(plan)
    await settle()
    if caller == "execute, then gone":
        task.cancel()
    rig.gate.held[out("a1")].set()
    await settle()
    if caller == "execute":
        with pytest.raises(JournalDownError):
            task.result()
    gc.collect()  # asyncio reports an error that nobody fetched when its task is collected
    expected = [] if caller == "execute" else ["Scene run run-1 ended with JournalDownError"]
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == expected
    assert "finish_step" not in caplog.text


# -------------------------------------------------------------------- cancel


async def test_cancel_while_the_scene_is_planned_again():
    planning = asyncio.Event()

    async def endless(plan: ScenePlan) -> ScenePlan:
        planning.set()
        await asyncio.Event().wait()
        return plan

    rig = Rig(endless)
    task = rig.start(plan_of(step("step-1", "a1"), wait("step-2", 10)))
    await settle()
    assert planning.is_set()
    await rig.executor.cancel("run-1")
    receipt = await ended(task)
    assert states(receipt) == {"step-1": "cancelled", "step-2": "cancelled"}
    assert receipt.cancel_requested
    assert rig.gate.sent == []


async def test_a_run_cancelled_in_the_queue_leaves_no_claim_behind():
    rig = Rig()
    rig.gate.hold(out("b1"))
    first = rig.start(plan_of(step("step-1", "b1")), "first")
    await settle()
    waiting = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1")), "waiting")  # holds a1, waits for b1
    await settle()
    third = rig.start(plan_of(step("step-1", "a1")), "third")
    await settle()
    assert rig.gate.sent == [out("b1")]
    await rig.executor.cancel("run-2")
    assert set(states(await ended(waiting)).values()) == {"cancelled"}
    assert states(await ended(third)) == {"step-1": "confirmed"}, "it needs only what the cancelled run gave back"
    assert not first.done()
    rig.gate.held[out("b1")].set()
    await ended(first)


async def test_cancel_ends_a_wait_at_once_and_lets_a_begun_send_finish():
    rig = Rig()
    rig.sleep.endless = True
    rig.gate.hold(out("a1"))
    task = rig.start(plan_of(step("step-1", "a1"), wait("step-2", 60_000), step("step-3", "b1", ["step-1"])))
    await settle()
    await rig.executor.cancel("run-1")
    await settle()
    assert rig.sleep.stopped == 1
    assert states(rig.journal.receipts["run-1"]) == {
        "step-1": "attempting",
        "step-2": "cancelled",
        "step-3": "cancelled",
    }
    rig.gate.held[out("a1")].set()
    receipt = await ended(task)
    assert states(receipt)["step-1"] == "confirmed"
    assert rig.gate.sent == [out("a1")]


async def test_a_step_begins_only_when_it_is_its_turn_at_the_device():
    rig = Rig()
    rig.gate.turns["matrix-a"] = asyncio.Lock()
    rig.gate.hold(out("a1"))
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "a2"), step("step-3", "b1")))
    await settle()
    assert states(rig.journal.receipts["run-1"]) == {"step-1": "attempting", "step-2": "pending", "step-3": "confirmed"}
    await rig.executor.cancel("run-1")
    await settle()
    assert states(rig.journal.receipts["run-1"])["step-2"] == "cancelled"
    rig.gate.held[out("a1")].set()
    assert states(await ended(task))["step-1"] == "confirmed"
    again = await ended(rig.start(plan_of(step("step-1", "a2")), "key-2"))  # the turn was given back
    assert states(again) == {"step-1": "confirmed"}


async def test_cancel_in_the_same_turn_that_grants_the_device_releases_it_without_a_send():
    rig = Rig()

    class CancelOnEntry(asyncio.Lock):
        async def __aenter__(self):
            await super().__aenter__()
            # Queue cancellation before the executor wakes to use the granted turn.
            self.cancel = asyncio.create_task(rig.executor.cancel("run-1"))

    lock = CancelOnEntry()
    rig.gate.turns["matrix-a"] = lock
    receipt = await rig.run(plan_of(step("first", "a1")))
    await lock.cancel
    assert states(receipt) == {"first": "cancelled"}
    assert not lock.locked() and not rig.gate.sent and not rig.journal.outputs


@pytest.mark.parametrize("stored", [False, True])
async def test_failed_journal_finish_fences_only_that_output_and_yields_the_matrix_to_another_run(stored):
    rig = Rig()
    rig.gate.turns["matrix-a"] = asyncio.Lock()
    rig.gate.hold(out("a1"))
    (rig.journal.fail_after if stored else rig.journal.fail_before).add("finish_step:first")
    first = rig.start(plan_of(step("first", "a1")))
    await settle()
    second = rig.start(plan_of(step("second", "a2")), "key-2")
    await settle()
    assert rig.gate.sent == [out("a1")]
    assert states(rig.journal.receipts["run-2"]) == {"second": "pending"}
    rig.gate.held[out("a1")].set()
    with pytest.raises(JournalDownError):
        await ended(first)
    assert states(await ended(second)) == {"second": "confirmed"}
    blocked = await rig.run(plan_of(step("again", "a1")), "key-3")
    assert blocked.steps[0].outcome == "policy_rejected"
    assert rig.gate.sent == [out("a1"), out("a2")]


async def test_a_step_that_waits_for_a_failed_and_a_running_step_is_cancelled_and_not_skipped():
    rig = Rig()
    rig.gate.answers[out("a1")] = "unreachable_before_send"
    rig.gate.hold(out("b1"))
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1"), step("step-3", "c1", ["step-1", "step-2"])))
    await settle()
    await rig.executor.cancel("run-1")
    rig.gate.held[out("b1")].set()
    assert states(await ended(task)) == {"step-1": "failed", "step-2": "confirmed", "step-3": "cancelled"}


async def test_nothing_begins_after_a_cancel_at_any_moment():
    """The cancel is not in the journal yet, so only the executor itself can hold the next step back."""
    seen = set()
    for loops in range(80):
        rig = Rig()
        task = rig.start(
            plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]), step("step-3", "c1", ["step-2"]))
        )
        for _ in range(loops):
            await asyncio.sleep(0)
        if "run-1" not in rig.journal.receipts or task.done():
            continue
        rig.journal.cancel_may_be_written.clear()
        cancel = asyncio.create_task(rig.executor.cancel("run-1"))
        await asyncio.sleep(0)
        begins = rig.journal.begins
        await settle()
        assert rig.journal.begins == begins
        rig.journal.cancel_may_be_written.set()
        receipt = await ended(task)
        await cancel
        assert list(states(receipt).values()) == ["confirmed"] * begins + ["cancelled"] * (3 - begins)
        seen.add(begins)
    assert seen == {0, 1, 2, 3}


async def test_a_slow_cancel_is_in_the_receipt_before_anything_it_stopped():
    """And the finished receipt does not hide it, also when there was nothing left to stop."""
    rig = Rig()
    rig.gate.hold(out("a1"), out("b1"))
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "c1", ["step-1"])), "key-1")
    last = rig.start(plan_of(step("step-1", "b1")), "key-2")
    await settle()
    rig.journal.cancel_may_be_written.clear()
    cancels = [asyncio.create_task(rig.executor.cancel(run_id)) for run_id in ("run-1", "run-2")]
    for held in rig.gate.held.values():
        held.set()
    await settle()
    assert states(rig.journal.receipts["run-1"]) == {"step-1": "confirmed", "step-2": "pending"}
    rig.journal.cancel_may_be_written.set()
    first, second = await ended(task), await ended(last)
    assert first.cancel_requested and states(first) == {"step-1": "confirmed", "step-2": "cancelled"}
    assert second.cancel_requested and states(second) == {"step-1": "confirmed"}
    assert all(cancel.done() for cancel in cancels)
    assert rig.gate.sent == [out("a1"), out("b1")]


async def test_a_begin_that_the_journal_refuses_for_a_cancel_is_cancelled_and_not_failed():
    """Also when the cancel reached the journal by another way than this executor."""
    rig = Rig()
    rig.gate.hold(out("a1"))
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"])))
    await settle()
    await rig.journal.request_cancel("run-1")
    rig.gate.held[out("a1")].set()
    assert states(await ended(task)) == {"step-1": "confirmed", "step-2": "cancelled"}
    assert rig.gate.sent == [out("a1")]


async def test_a_begin_that_was_stored_but_reported_an_error_during_a_cancel_sends_and_claims_nothing():
    """The journal holds the step as begun, so it can be neither cancelled nor done. ``recover`` settles it."""
    rig = Rig()
    rig.journal.after["begin_attempt:step-1"] = rig.executor.cancel
    rig.journal.fail_after = {"begin_attempt:step-1"}
    plan = plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]))
    with pytest.raises(SceneRefusedError):
        await rig.run(plan)
    left = await rig.run(plan)
    assert states(left) == {"step-1": "attempting", "step-2": "cancelled"}
    assert left.cancel_requested and not left.finished
    assert rig.gate.sent == [] and rig.journal.claimed == set()
    assert states(await rig.run(plan_of(step("step-2", "a1")), "key-2")) == {"step-2": "confirmed"}, "the lock is free"


async def test_a_cancel_the_journal_cannot_write_still_stops_the_run():
    rig = Rig()
    rig.gate.hold(out("a1"))
    rig.journal.fail_before = {"request_cancel"}
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"])))
    await settle()
    with pytest.raises(JournalDownError):
        await rig.executor.cancel("run-1")
    rig.gate.held[out("a1")].set()
    assert states(await ended(task)) == {"step-1": "confirmed", "step-2": "cancelled"}
    assert rig.gate.sent == [out("a1")]


# ---------------------------------------------------- the caller goes away


@pytest.mark.parametrize("loops", [1, 2, 3, 5, 8, 13, 21, 34, 300])
async def test_a_caller_that_is_cancelled_loses_neither_receipt_nor_locks(loops):
    """Whatever the run was doing at that moment: accepting, planning again, or sending."""
    rig = Rig()
    rig.gate.hold(out("b1"))
    plan = plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]))
    caller = rig.start(plan)
    for _ in range(loops):
        await asyncio.sleep(0)
    caller.cancel()
    await settle()
    assert caller.cancelled()
    rig.gate.held[out("b1")].set()
    assert states(await rig.run(plan)) == {"step-1": "confirmed", "step-2": "confirmed"}
    assert rig.gate.sent == [out("a1"), out("b1")], "the run went on once, not twice"
    assert states(await rig.run(plan, "key-2")) == {"step-1": "confirmed", "step-2": "confirmed"}


async def test_a_caller_cancelled_in_the_queue_does_not_block_the_queue():
    rig = Rig()
    rig.gate.hold(out("a1"))
    plan = plan_of(step("step-1", "a1"))
    first, second = rig.start(plan, "key-1"), rig.start(plan, "key-2")
    await settle()
    second.cancel()
    rig.gate.held[out("a1")].set()
    await ended(first)
    assert states(await rig.run(plan, "key-3")) == {"step-1": "confirmed"}
    assert states(rig.journal.receipts["run-2"]) == {"step-1": "confirmed"}


def test_a_hub_that_stops_during_a_send_leaves_the_step_open_for_recover():
    """``recover`` turns "attempting" into "unknown" with a fence. Any other end would lose the late send."""
    rigs: list[Rig] = []

    async def hub() -> None:
        rig = Rig()
        rigs.append(rig)
        rig.gate.hold(out("a1"))
        rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"])))
        await settle()

    asyncio.run(hub())  # cancels every task on its way out
    left = states(rigs[0].journal.receipts["run-1"])
    assert left["step-1"] in ("attempting", "unknown")
    assert left["step-2"] in ("pending", "skipped", "cancelled")
    assert rigs[0].gate.sent == [out("a1")]


# ------------------------------------------------------------- journal errors


async def test_an_accept_that_was_stored_but_reported_an_error_sends_nothing_later():
    rig = Rig()
    rig.journal.fail_after = {"accept"}
    plan = plan_of(step("step-1", "a1"))
    with pytest.raises(JournalDownError):
        await rig.run(plan)
    rig.journal.fail_after = set()
    assert not (await rig.run(plan)).finished
    assert rig.gate.sent == []


@pytest.mark.parametrize("stored", [False, True])
async def test_an_end_that_the_journal_cannot_record_is_never_reported_as_success(stored):
    rig = Rig()
    (rig.journal.fail_after if stored else rig.journal.fail_before).add("finish_step:step-1")
    task = rig.start(plan_of(step("step-1", "a1"), step("step-2", "b1", ["step-1"]), step("step-3", "c1")))
    with pytest.raises(JournalDownError):
        await ended(task)
    assert rig.gate.sent == [out("a1"), out("c1")], "nothing that depends on it, but the independent branch"
    left = states(rig.journal.receipts["run-1"])
    assert left["step-2"] == "skipped" and left["step-3"] == "confirmed"

    rig.journal.fail_after, rig.journal.fail_before = set(), set()
    again = await rig.run(plan_of(step("step-1", "a1")), "key-2")
    assert again.steps[0].outcome == "policy_rejected", "the first send has no fence yet but may still land"
    reader = await rig.run(plan_of(step("step-1", "d1"), shared=["a1"]), "key-3")
    assert states(reader) == {"step-1": "failed"}
    assert states(await rig.run(plan_of(step("step-1", "b1")), "key-4")) == {"step-1": "confirmed"}
    assert rig.gate.sent == [out("a1"), out("c1"), out("b1")]


async def test_a_wait_that_was_not_recorded_holds_back_what_follows_it():
    rig = Rig()
    rig.journal.fail_before = {"finish_step:step-1"}
    with pytest.raises(JournalDownError):
        await rig.run(plan_of(wait("step-1", 10), step("step-2", "a1", ["step-1"])))
    assert rig.gate.sent == []


async def test_a_begin_that_failed_leaves_the_output_free():
    rig = Rig()
    rig.journal.fail_once = {"begin_attempt"}
    first = await rig.run(plan_of(step("step-1", "a1")))
    assert (first.steps[0].state, first.steps[0].outcome) == ("failed", "policy_rejected")
    assert states(await rig.run(plan_of(step("step-1", "a1")), "key-2")) == {"step-1": "confirmed"}
    assert rig.gate.sent == [out("a1")]


# ------------------------------------------- the check with the locks held


@pytest.mark.parametrize("fenced", ["a1", "b1", "c1"])
async def test_a_fence_on_any_output_of_the_plan_stops_all_of_it(fenced):
    planned: list[ScenePlan] = []

    async def replan(plan: ScenePlan) -> ScenePlan:
        planned.append(plan)
        return plan

    rig = Rig(replan)
    old = Fence(out(fenced), "run-old", "step-1")
    rig.journal.fence_set = {old}
    receipt = await rig.run(plan_of(step("step-1", "a1"), step("step-2", "b1"), wait("step-3", 5), shared=["c1"]))
    assert {(step.state, step.outcome) for step in receipt.steps} == {("failed", "policy_rejected")}
    assert rig.gate.sent == [] and rig.sleep.seconds == [] and planned == []
    assert rig.journal.fence_set == {old}


async def test_a_fence_elsewhere_stops_nothing():
    rig = Rig()
    rig.journal.fence_set = {Fence(out("d1"), "run-old", "step-1")}
    assert states(await rig.run(plan_of(step("step-1", "a1"), shared=["c1"]))) == {"step-1": "confirmed"}


async def test_fences_that_cannot_be_read_count_as_present():
    rig = Rig()
    rig.journal.fail_before = {"fences"}
    receipt = await rig.run(plan_of(step("step-1", "a1")))
    assert (receipt.steps[0].state, receipt.steps[0].outcome) == ("failed", "policy_rejected")
    assert rig.gate.sent == []


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (SceneRefusedError("topology_conflict", "a cable moved"), "topology_conflict"),
        (OSError("no route to 10.0.0.7"), "policy_rejected"),
        (asyncio.CancelledError(), "policy_rejected"),
        ({"scene_revision": "9" * 64}, "policy_rejected"),
        ({"steps": (step("step-1", "a1", source="in-2"), step("step-2", "b1"))}, "policy_rejected"),
        ({"exclusive": frozenset({out("a1"), out("b1"), out("c1")})}, "policy_rejected"),
        ({"shared": frozenset({out("c1")})}, "policy_rejected"),
    ],
    ids=["refused", "device error", "read broken off", "scene", "steps", "exclusive", "shared"],
)
async def test_a_plan_that_no_longer_holds_sends_nothing(answer, outcome):
    async def replan(plan: ScenePlan) -> ScenePlan:
        if isinstance(answer, BaseException):
            raise answer
        return replace(plan, **answer)

    rig = Rig(replan)
    receipt = await rig.run(plan_of(step("step-1", "a1"), step("step-2", "b1")))
    assert {(step.state, step.outcome) for step in receipt.steps} == {("failed", outcome)}
    assert "10.0.0.7" not in receipt.steps[0].detail
    assert rig.gate.sent == []


@pytest.mark.parametrize("private_first", [True, False])
async def test_two_scenes_that_are_only_safe_alone_never_show_the_private_picture(private_first):
    """a1 feeds in-1 of matrix b, and b1 feeds the recorder. a/in-1 is private.

    Both plans are made while nothing private is on the way. One puts the private
    source on a1, the other puts a1 on the recorder. Whichever comes second is refused.
    """
    shown = {out("a1"): "in-2", out("b1"): "in-2"}

    async def replan(plan: ScenePlan) -> ScenePlan:
        after = dict(shown)
        for planned in plan.steps:
            assert isinstance(planned.command, Route)
            after[planned.command.output] = planned.command.source.port_id
        if after == {out("a1"): "in-1", out("b1"): "in-1"}:
            raise SceneRefusedError("policy_rejected", "a private picture would be recorded")
        return replace(plan)

    def land(request: SendRequest) -> None:
        assert isinstance(request.step.command, Route)
        shown[request.step.command.output] = request.step.command.source.port_id

    rig = Rig(replan)
    rig.gate.on_done = land
    private, record = plan_of(step("step-1", "a1"), shared=["b1"]), plan_of(step("step-1", "b1"), shared=["a1"])
    plans = [private, record] if private_first else [record, private]
    rig.gate.hold(out("a1"), out("b1"))
    first, second = (rig.start(plan, f"key-{number}") for number, plan in enumerate(plans))
    await settle()
    assert len(rig.gate.sent) == 1, "the second may not even be checked before the first has ended"
    for held in rig.gate.held.values():
        held.set()
    assert states(await ended(first)) == {"step-1": "confirmed"}
    refused = await ended(second)
    assert (refused.steps[0].state, refused.steps[0].outcome) == ("failed", "policy_rejected")
    assert rig.gate.sent == [next(iter(plans[0].exclusive))]


# ----------------------------------------------------------------- boundaries


def test_the_executor_cannot_reach_a_session_or_a_clock():
    """It gets its gate, journal and sleep handed in; only these modules are imported, and no session type."""
    tree = ast.parse(Path(scene_executor.__file__).read_text(encoding="utf-8"))
    imports = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert {node.module for node in imports} == {
        "__future__",
        "collections.abc",
        "contextlib",
        "dataclasses",
        "datetime",
        "graphlib",
        "typing",
        "scene_types",
    }
    assert not [name.name for node in imports for name in node.names if "Session" in name.name]
    assert [name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names] == [
        "asyncio",
        "logging",
    ]
    assert [name.name for node in imports if node.module == "datetime" for name in node.names] == ["timedelta"]
    assert "asyncio.sleep" not in ast.unparse(tree)


# ------------------------------------------------------- a change of the rules


async def test_a_pause_waits_for_commands_that_have_begun_and_lets_none_begin():
    rig = Rig()
    rig.gate.hold(out("a1"))
    run = rig.start(plan_of(step("1", "a1"), step("2", "a2", after=["1"])))
    await settle()
    inside, leave = asyncio.Event(), asyncio.Event()

    async def change() -> None:
        async with rig.executor.paused():
            inside.set()
            await leave.wait()

    pause = asyncio.create_task(change())
    await settle()
    assert rig.gate.sent == [out("a1")] and not inside.is_set()
    rig.gate.held[out("a1")].set()
    await settle()
    assert inside.is_set() and rig.gate.sent == [out("a1")], "the next command waits for the change"
    leave.set()
    assert states(await ended(run)) == {"1": "confirmed", "2": "confirmed"}
    await pause


async def test_a_run_can_be_cancelled_while_a_change_holds_it():
    rig = Rig()
    async with rig.executor.paused():
        run = rig.start(plan_of(step("1", "a1")))
        await settle()
        assert not run.done()
        await rig.executor.cancel(next(iter(rig.journal.receipts)))
        assert states(await ended(run)) == {"1": "cancelled"}
    assert rig.gate.sent == []


async def test_a_change_that_is_given_up_lets_the_runs_go_on():
    rig = Rig()
    rig.gate.hold(out("a1"))
    run = rig.start(plan_of(step("1", "a1"), step("2", "a2", after=["1"])))
    await settle()
    pause = asyncio.create_task(rig.executor.paused().__aenter__())
    await settle()
    pause.cancel()
    await settle()
    rig.gate.held[out("a1")].set()
    assert states(await ended(run)) == {"1": "confirmed", "2": "confirmed"}


async def test_a_plan_lasts_for_the_waits_and_steps_of_its_run_from_its_turn_on():
    seen: list[datetime] = []
    later = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)

    async def planned_again(plan: ScenePlan) -> ScenePlan:
        return replace(plan, expires_at=later)

    rig = Rig(planned_again)
    rig.gate.on_send = lambda request: seen.append(request.plan.expires_at)
    long = plan_of(step("1", "a1"), wait("2", 3_600_000, ["1"]), step("3", "a2", ["2"]))
    assert states(await rig.run(long)) == dict.fromkeys("123", "confirmed")
    assert seen == [later + timedelta(hours=1, seconds=90)] * 2
    seen.clear()
    await rig.run(plan_of(step("1", "a1"), wait("2", 2**53 - 1, ["1"])), "key-2")
    assert seen == [later + timedelta(days=7)]
