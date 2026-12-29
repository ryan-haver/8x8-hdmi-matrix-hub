"""2B: the command gate, the only place that sends a scene's command to a device.

The fixture ``command_gate_v1.json`` holds expected results worked out by another
model from the rules in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md`` and without
this code. Change the rules and the fixture together, never the fixture to fit
the code. The tests below it cover what one table row cannot: what happens when
something changes, fails or is cancelled in the middle of a send.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.domain.scene_permissions import Authority, Principal
from hub.domain.scene_types import (
    Command,
    DeviceObservation,
    Fence,
    PlannedStep,
    PortRef,
    Route,
    ScenePlan,
    SendPermit,
    SendRequest,
    SendResult,
    SessionStatus,
    SetLayout,
)
from hub.runtime.command_gate import Gate

pytestmark = pytest.mark.mock

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "command_gate_v1.json").read_text(encoding="utf-8")
)["cases"]

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
SECRET = "http://admin:hunter2@192.0.2.7"


# ------------------------------------------------------------------- doubles


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class State:
    def __init__(self) -> None:
        self.installation = "install-a"
        self.owner = Authority("standalone", 3)
        self.principals = {"caller": Principal("install-a", "caller", frozenset({"matrix-a", "matrix-b"}))}
        self.topology = "topology-1"
        self.policy = "policy-1"
        self.scenes = {"scene-a": "scene-1", "scene-b": "scene-2"}

    def installation_id(self) -> str:
        return self.installation

    def authority(self) -> Authority:
        return self.owner

    def principal(self, principal_id: str) -> Principal | None:
        return self.principals.get(principal_id)

    def topology_revision(self) -> str:
        return self.topology

    def policy_revision(self) -> str:
        return self.policy

    def scene_revision(self, scene_id: str) -> str | None:
        return self.scenes.get(scene_id)


def nothing() -> None:
    pass


class Journal:
    """Only what the gate may use. ``digest`` None accepts any plan, for a case that names no accepted one."""

    def __init__(self, open_intents: set[tuple[str, str]], digest: str | None = None) -> None:
        self.open_intents = open_intents
        self.digest = digest
        self.fenced: set[Fence] = set()
        self.claims = 0
        self.during_claim: Callable[[], None] = nothing
        self.during_fences: Callable[[], None] = nothing

    async def claim_send(self, run_id: str, step_id: str, request_digest: str) -> bool:
        self.claims += 1
        await asyncio.sleep(0)
        self.during_claim()
        if (run_id, step_id) not in self.open_intents or self.digest not in (None, request_digest):
            return False
        self.open_intents.remove((run_id, step_id))
        return True

    async def fences(self) -> frozenset[Fence]:
        await asyncio.sleep(0)
        self.during_fences()
        return frozenset(self.fenced)


class Session:
    """A device that does what it is told, unless a test says otherwise."""

    def __init__(self, clock: Clock, status: SessionStatus) -> None:
        self.device_id = status.device_id
        self.clock = clock
        self.now = status
        self.report: Any = "acknowledged"
        self.after_send: SessionStatus | None = None
        self.refresh_error: Exception | None = None
        self.sends: list[tuple[Command, str]] = []
        self.readbacks = 0
        self.waiting = asyncio.Event()
        self.free = asyncio.Event()  # not set while a poll uses the device
        self.free.set()
        self.sending = asyncio.Event()
        self.answer = asyncio.Event()
        self.answer.set()
        self.during_refresh: Callable[[], None] = nothing

    def status(self) -> SessionStatus:
        return self.now

    async def send(self, command: Command, permit: SendPermit) -> Any:
        self.waiting.set()
        await self.free.wait()
        binding_id = await permit()
        if binding_id is None:
            return "not_sent"
        self.sends.append((command, binding_id))
        self.sending.set()
        await self.answer.wait()
        if isinstance(self.report, BaseException):
            raise self.report
        return self.report

    async def refresh(self) -> SessionStatus:
        self.readbacks += 1
        await asyncio.sleep(0)
        self.during_refresh()
        if self.refresh_error:
            raise self.refresh_error
        if self.after_send is not None:
            self.now = self.after_send
            if self.now.observation:  # nothing is read before its time, and a clock does not go back
                self.clock.now = max(self.clock.now, self.now.observation.observed_at)
        else:
            self.clock.now += timedelta(seconds=1)
            routes = {command.destination: command.source for command, _ in self.sends if isinstance(command, Route)}
            self.now = replace(self.now, observation=DeviceObservation(self.device_id, self.clock.now, routes))
        return self.now


class Sessions(dict[str, Session]):
    def session(self, device_id: str) -> Session | None:
        return self.get(device_id)


def port(name: str) -> PortRef:
    return PortRef(*name.split("/"))


ROUTE = Route(port("matrix-a/in-1"), port("matrix-a/out-1"))
STEP = PlannedStep("step-1", ROUTE)
PLAN = ScenePlan(
    installation_id="install-a",
    scene_id="scene-a",
    scene_revision="scene-1",
    dependency_revisions=(("scene-b", "scene-2"),),
    topology_revision="topology-1",
    policy_revision="policy-1",
    authority_epoch=3,
    principal_id="caller",
    expires_at=NOW + timedelta(minutes=5),
    steps=(STEP,),
    exclusive=frozenset({ROUTE.output}),
    shared=frozenset(),
)
REQUEST = SendRequest("run-1", STEP, PLAN)


class Rig:
    """Everything right for ``REQUEST``; a test then breaks one thing."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.state = State()
        self.journal = Journal({("run-1", "step-1")}, PLAN.request_digest)
        self.device = Session(
            self.clock,
            SessionStatus("matrix-a", "ready", "bind-1", DeviceObservation("matrix-a", NOW), last_error=SECRET),
        )
        self.sessions = Sessions({"matrix-a": self.device})
        self.gate = Gate(self.state, self.sessions, self.journal, self.clock, timedelta(seconds=30))

    def set_status(self, **changes: Any) -> None:
        self.device.now = replace(self.device.now, **changes)

    def refuses(self, outcome: str, check: str) -> None:
        """The request is refused by this check, and the device hears nothing."""
        assert asyncio.run(self.gate.send(REQUEST)) == SendResult(outcome, f"failed check: {check}")
        assert self.device.sends == []
        assert self.device.readbacks == 0


# ------------------------------------------------------------ expected results


def time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def command_of(data: dict[str, Any]) -> Command:
    if data["kind"] == "route":
        return Route(port(data["source"]), port(data["destination"]))
    return SetLayout(port(data["output"]), data["mode"], port(data["input"]) if data["input"] else None)


def step_of(data: dict[str, Any]) -> PlannedStep:
    return PlannedStep(data["step_id"], command_of(data["command"]), data["wait_ms"], tuple(data["after"]))


def status_of(data: dict[str, Any]) -> SessionStatus:
    seen = data["observation"]
    observation = seen and DeviceObservation(
        seen["device_id"],
        time(seen["observed_at"]),
        {port(output): port(source) if source else None for output, source in seen["routes"].items()},
        {port(output): command_of(layout) for output, layout in seen["layouts"].items()},
    )
    return SessionStatus(data["device_id"], data["state"], data["binding_id"], observation, data["last_error"])


def plan_of(data: dict[str, Any]) -> ScenePlan:
    return ScenePlan(
        installation_id=data["installation_id"],
        scene_id=data["scene_id"],
        scene_revision=data["scene_revision"],
        dependency_revisions=tuple((scene_id, revision) for scene_id, revision in data["dependency_revisions"]),
        topology_revision=data["topology_revision"],
        policy_revision=data["policy_revision"],
        authority_epoch=data["authority_epoch"],
        principal_id=data["principal_id"],
        expires_at=time(data["expires_at"]),
        steps=tuple(step_of(step) for step in data["steps"]),
        exclusive=frozenset(port(name) for name in data["exclusive"]),
        shared=frozenset(port(name) for name in data["shared"]),
    )


async def run_case(case: dict[str, Any]) -> tuple[list[str], Sessions]:
    given = case["given"]
    clock = Clock(time(given["now"]))
    state = State()
    current = given["current_state"]
    state.installation = current["installation_id"]
    state.owner = Authority(current["authority"]["mode"], current["authority"]["epoch"])
    state.principals = {
        key: Principal(who["installation_id"], who["principal_id"], frozenset(who["device_ids"]), who["revoked"])
        for key, who in current["principals"].items()
    }
    state.topology, state.policy = current["topology_revision"], current["policy_revision"]
    state.scenes = current["scene_revisions"]

    accepted = given["journal"].get("accepted_plan")
    journal = Journal(
        {(run_id, step_id) for run_id, step_id in given["journal"]["attempting"]},
        plan_of(accepted).request_digest if accepted else None,
    )
    journal.fenced = {
        Fence(port(fence["output"]), fence["run_id"], fence["step_id"]) for fence in given["journal"]["fences"]
    }
    sessions = Sessions()
    for device_id, data in given["sessions"].items():
        session = sessions[device_id] = Session(clock, status_of(data))
        session.report = data.get("send_report", AssertionError("this case names no report"))
        if "refresh_status" in data:
            session.after_send = status_of(data["refresh_status"])
        else:
            session.refresh_error = RuntimeError(data.get("refresh_error"))

    gate = Gate(state, sessions, journal, clock, timedelta(seconds=given["max_observation_age_seconds"]))
    outcomes = []
    for call in case["do"]:
        assert call["call"] == "gate.send"
        request = call["request"]
        result = await gate.send(
            SendRequest(request["run_id"], step_of(request["step"]), plan_of(request["plan"])),
        )
        outcomes.append(result.outcome)
    return outcomes, sessions


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_independent_results(case):
    outcomes, sessions = asyncio.run(run_case(case))
    expected = case["expect"]
    assert set(expected) - {"first_outcome"} == {"outcome", "send_count", "sends", "readback_count"}
    first = [expected["first_outcome"]] if "first_outcome" in expected else []
    assert outcomes == [*first, expected["outcome"]]
    sends = [(device_id, *send) for device_id, session in sessions.items() for send in session.sends]
    assert sends == [(send["device_id"], command_of(send["command"]), send["binding_id"]) for send in expected["sends"]]
    assert len(sends) == expected["send_count"]
    assert sum(session.readbacks for session in sessions.values()) == expected["readback_count"]


# -------------------------------------------------------------- before the send


def test_a_send_that_passes_reaches_the_device_once_and_is_proven():
    rig = Rig()
    assert asyncio.run(rig.gate.send(REQUEST)) == SendResult("applied")
    assert rig.device.sends == [(ROUTE, "bind-1")]
    assert rig.device.readbacks == 1


@pytest.mark.parametrize(("devices", "outcome"), [
    ({"matrix-a"}, SendResult("applied")),
    ({"matrix-b"}, SendResult("policy_rejected", "failed check: permission")),
    (None, SendResult("policy_rejected", "failed check: permission")),
])
def test_whoever_pressed_the_button_needs_the_permission_too(devices: set[str] | None, outcome: SendResult):
    rig = Rig()
    if devices is not None:
        rig.state.principals["tablet"] = Principal("install-a", "tablet", frozenset(devices))
    request = replace(REQUEST, plan=replace(PLAN, pressed_by="tablet"))
    assert asyncio.run(rig.gate.send(request)) == outcome
    assert len(rig.device.sends) == (outcome.outcome == "applied")


#: What another part of the hub can change, the outcome it must give, and the check that must notice.
CHANGES: dict[str, tuple[Callable[[Rig], None], str, str]] = {
    "installation": (lambda r: setattr(r.state, "installation", "install-b"), "installation_mismatch", "installation"),
    "caller removed": (lambda r: r.state.principals.clear(), "policy_rejected", "permission"),
    "delegated": (
        lambda r: setattr(r.state, "owner", Authority("delegated", 3)),
        "policy_rejected",
        "standalone mode",
    ),
    "new owner": (lambda r: setattr(r.state, "owner", Authority("standalone", 4)), "authority_conflict", "permission"),
    "expired": (lambda r: setattr(r.clock, "now", PLAN.expires_at), "policy_rejected", "plan expiry"),
    "cabling": (lambda r: setattr(r.state, "topology", "topology-2"), "topology_conflict", "topology revision"),
    "policy": (lambda r: setattr(r.state, "policy", "policy-2"), "policy_rejected", "policy revision"),
    "scene deleted": (lambda r: r.state.scenes.pop("scene-a") and None, "policy_rejected", "scene revision"),
    "inner scene": (lambda r: r.state.scenes.update({"scene-b": "new"}), "policy_rejected", "dependency revisions"),
    "fence": (lambda r: r.journal.fenced.add(Fence(ROUTE.output, "run-0", "step-9")), "policy_rejected", "fence"),
    "session gone": (lambda r: r.sessions.clear(), "unreachable_before_send", "ready session"),
    "offline": (lambda r: r.set_status(state="offline"), "unreachable_before_send", "ready session"),
    "binding lost": (lambda r: r.set_status(binding_id=None), "binding_unverified", "verified binding"),
    "too old": (
        lambda r: setattr(r.clock, "now", NOW + timedelta(seconds=30, microseconds=1)),
        "unreachable_before_send",
        "fresh observation",
    ),
    "never read": (lambda r: r.set_status(observation=None), "unreachable_before_send", "fresh observation"),
}


@pytest.mark.parametrize("name", CHANGES)
def test_each_failed_check_is_named_and_uses_up_no_intent(name):
    rig = Rig()
    change, outcome, check = CHANGES[name]
    change(rig)
    rig.refuses(outcome, check)
    assert rig.journal.claims == 0


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_while_the_intent_is_claimed_stops_the_send(name):
    """The claim is a durable write and takes time. What was true before it may not be true after it."""
    rig = Rig()
    change, outcome, check = CHANGES[name]
    rig.journal.during_claim = lambda: change(rig)
    rig.refuses(outcome, check)


@pytest.mark.parametrize("name", [name for name in CHANGES if name != "fence"])
def test_a_change_during_the_very_last_wait_stops_the_send(name):
    rig = Rig()
    change, outcome, check = CHANGES[name]

    def change_after_the_claim() -> None:
        if rig.journal.claims:
            change(rig)

    rig.journal.during_fences = change_after_the_claim
    rig.refuses(outcome, check)


def test_nothing_can_run_between_the_last_check_and_the_send():
    """Whatever else is waiting for its turn comes after the send, so it cannot make the checks stale."""
    rig = Rig()
    sends_at_next_turn: list[int] = []

    def queue_another_task() -> None:
        if rig.journal.claims:
            asyncio.get_running_loop().call_soon(lambda: sends_at_next_turn.append(len(rig.device.sends)))

    rig.journal.during_fences = queue_another_task
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "applied"
    assert sends_at_next_turn[-1] == 1


def test_a_device_rebound_during_the_checks_is_addressed_by_its_new_binding():
    """The session refuses an old binding, so the one that was checked last must be the one that is sent."""
    rig = Rig()
    rig.journal.during_claim = lambda: rig.set_status(binding_id="bind-2")
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "applied"
    assert rig.device.sends == [(ROUTE, "bind-2")]


def test_an_observation_of_exactly_the_maximum_age_is_fresh_and_one_from_the_future_is_not():
    rig = Rig()
    rig.clock.now = NOW + timedelta(seconds=30)
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "applied"
    rig = Rig()
    rig.clock.now = NOW - timedelta(seconds=1)
    rig.refuses("unreachable_before_send", "fresh observation")


def test_the_state_is_read_again_for_the_next_send():
    rig = Rig()
    second = PlannedStep("step-2", Route(port("matrix-a/in-1"), port("matrix-a/out-2")))
    plan = replace(PLAN, steps=(STEP, second))
    rig.journal.digest = plan.request_digest
    rig.journal.open_intents.add(("run-1", "step-2"))

    async def scenario() -> list[str]:
        first = await rig.gate.send(SendRequest("run-1", STEP, plan))
        rig.state.owner = Authority("delegated", 3)
        return [first.outcome, (await rig.gate.send(SendRequest("run-1", second, plan))).outcome]

    assert asyncio.run(scenario()) == ["applied", "policy_rejected"]
    assert len(rig.device.sends) == 1


def test_only_the_accepted_plan_and_its_own_step_can_be_sent():
    other = PlannedStep("step-1", Route(port("matrix-a/in-2"), port("matrix-a/out-1")))
    for request in (
        SendRequest("run-1", other, PLAN),
        SendRequest("run-1", other, replace(PLAN, steps=(other,))),
        SendRequest("run-2", STEP, PLAN),
    ):
        rig = Rig()
        assert asyncio.run(rig.gate.send(request)) == SendResult("policy_rejected", "failed check: open intent")
        assert rig.device.sends == []


def test_a_wait_is_never_sent():
    rig = Rig()
    result = asyncio.run(rig.gate.send(SendRequest("run-1", PlannedStep("step-1", None, 500), PLAN)))
    assert result.outcome == "policy_rejected"
    assert rig.device.sends == []


@pytest.mark.parametrize(
    ("part", "method", "outcome", "check"),
    [
        ("state", "authority", "policy_rejected", "permission"),
        ("state", "topology_revision", "policy_rejected", "topology revision"),
        ("journal", "fences", "policy_rejected", "fence"),
        ("journal", "claim_send", "policy_rejected", "open intent"),
        ("sessions", "session", "policy_rejected", "ready session"),
    ],
)
def test_an_answer_that_cannot_be_read_is_a_no(part, method, outcome, check):
    rig = Rig()

    def fail(*_: object) -> None:
        raise OSError(f"cannot reach {SECRET}")

    setattr(getattr(rig, part), method, fail)
    rig.refuses(outcome, check)


# ------------------------------------------------------------- one send at most


def test_the_same_step_submitted_twice_at_once_is_sent_once():
    rig = Rig()

    async def scenario() -> list[SendResult]:
        return await asyncio.gather(rig.gate.send(REQUEST), rig.gate.send(REQUEST))

    assert [result.outcome for result in asyncio.run(scenario())] == ["applied", "policy_rejected"]
    assert rig.device.sends == [(ROUTE, "bind-1")]


def test_the_same_step_is_not_sent_again_after_an_unproven_send():
    rig = Rig()
    rig.device.refresh_error = OSError(SECRET)

    async def scenario() -> list[str]:
        return [(await rig.gate.send(REQUEST)).outcome for _ in range(2)]

    assert asyncio.run(scenario()) == ["delivery_unknown", "policy_rejected"]
    assert len(rig.device.sends) == 1


@pytest.mark.parametrize("stored", [True, False])
def test_a_claim_that_fails_sends_nothing_whether_or_not_it_was_stored(stored):
    """Nobody can tell the two apart, so the gate neither sends nor asks again."""
    rig = Rig()

    def fail() -> None:
        if stored:
            rig.journal.open_intents.clear()
        raise OSError(f"disk full at {SECRET}")

    rig.journal.during_claim = fail
    rig.refuses("policy_rejected", "open intent")
    assert rig.journal.claims == 1


def test_a_send_that_waits_for_its_device_is_checked_after_the_wait():
    """Two outputs of one device: the second send must not leave on checks from before the first."""
    rig = Rig()
    second = PlannedStep("step-2", Route(port("matrix-a/in-1"), port("matrix-a/out-2")))
    plan = replace(PLAN, steps=(STEP, second))
    rig.journal.digest = plan.request_digest
    rig.journal.open_intents.add(("run-1", "step-2"))
    rig.device.answer.clear()

    async def scenario() -> list[str]:
        sends = [asyncio.create_task(rig.gate.send(SendRequest("run-1", step, plan))) for step in plan.steps]
        await rig.device.sending.wait()
        await settle()
        rig.state.owner = Authority("delegated", 3)
        rig.device.answer.set()
        return [(await send).outcome for send in sends]

    assert asyncio.run(scenario()) == ["applied", "policy_rejected"]
    assert [command for command, _ in rig.device.sends] == [ROUTE]


@pytest.mark.parametrize("name", CHANGES)
def test_a_change_while_a_poll_uses_the_device_stops_the_send(name):
    """The poll itself succeeds, so only the gate can know that the send is no longer allowed."""
    rig = Rig()
    change, outcome, check = CHANGES[name]
    rig.device.free.clear()

    async def scenario() -> SendResult:
        call = asyncio.create_task(rig.gate.send(REQUEST))
        await rig.device.waiting.wait()
        change(rig)
        rig.device.free.set()
        return await call

    assert asyncio.run(scenario()) == SendResult(outcome, f"failed check: {check}")
    assert rig.device.sends == []


def test_a_call_cancelled_while_a_poll_uses_the_device_sends_nothing():
    rig = Rig()
    rig.device.free.clear()

    async def scenario() -> None:
        call = asyncio.create_task(rig.gate.send(REQUEST))
        await rig.device.waiting.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        rig.device.free.set()
        await settle()

    asyncio.run(scenario())
    assert rig.device.sends == []


def test_a_slow_device_does_not_hold_up_another_one():
    rig = Rig()
    other = Session(rig.clock, SessionStatus("matrix-b", "ready", "bind-b", DeviceObservation("matrix-b", NOW)))
    rig.sessions["matrix-b"] = other
    second = PlannedStep("step-2", Route(port("matrix-b/in-1"), port("matrix-b/out-1")))
    plan = replace(PLAN, steps=(STEP, second))
    rig.journal.digest = plan.request_digest
    rig.journal.open_intents.add(("run-1", "step-2"))
    rig.device.answer.clear()

    async def scenario() -> None:
        slow = asyncio.create_task(rig.gate.send(SendRequest("run-1", STEP, plan)))
        await rig.device.sending.wait()
        quick = asyncio.create_task(rig.gate.send(SendRequest("run-1", second, plan)))
        await settle()
        assert quick.done() and not slow.done()
        assert quick.result().outcome == "applied"
        rig.device.answer.set()
        assert (await slow).outcome == "applied"

    asyncio.run(scenario())


# ----------------------------------------------------------------- cancellation


async def settle() -> None:
    """Let everything run that can run without an outside event."""
    for _ in range(20):
        await asyncio.sleep(0)


def test_a_call_cancelled_during_the_checks_sends_nothing():
    rig = Rig()

    async def scenario() -> None:
        call = asyncio.create_task(rig.gate.send(REQUEST))
        rig.journal.during_claim = lambda: call.cancel() and None
        with pytest.raises(asyncio.CancelledError):
            await call
        await settle()

    asyncio.run(scenario())
    assert rig.journal.claims == 1
    assert rig.device.sends == []


@pytest.mark.parametrize("cancels", [1, 3])
def test_a_call_cancelled_after_the_send_ends_only_with_the_send_and_is_not_repeated(cancels):
    """The caller holds the output's lock. Were it freed early, the late send could land on a newer picture."""
    rig = Rig()
    rig.device.answer.clear()

    async def scenario() -> SendResult:
        call = asyncio.create_task(rig.gate.send(REQUEST))
        await rig.device.sending.wait()
        for _ in range(cancels):
            call.cancel()
            await settle()
        assert not call.done()
        rig.device.answer.set()
        with pytest.raises(asyncio.CancelledError):  # no result, so no claim that nothing was sent
            await call
        assert rig.device.readbacks == 1
        return await rig.gate.send(REQUEST)

    assert asyncio.run(scenario()).outcome == "policy_rejected"
    assert len(rig.device.sends) == 1


@pytest.mark.parametrize("error", [asyncio.CancelledError(), OSError(SECRET)])
def test_a_send_that_breaks_off_is_unknown_and_not_repeated(error):
    rig = Rig()
    rig.device.report = error
    rig.device.refresh_error = OSError(SECRET)
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "delivery_unknown"
    assert len(rig.device.sends) == 1


# --------------------------------------------------------------- after the send


def test_a_send_that_raised_but_shows_is_not_claimed_as_ours():
    rig = Rig()
    rig.device.report = OSError(SECRET)
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "converged_unattributed"


@pytest.mark.parametrize("report", ["ok", None, True])
def test_a_report_the_rules_do_not_know_proves_nothing(report):
    rig = Rig()
    rig.device.report = report
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "converged_unattributed"


@pytest.mark.parametrize("report", ["acknowledged", "unknown"])
def test_an_observation_older_than_the_send_is_no_readback(report):
    """``refresh`` returns the older observation when the device cannot be read, even if it already matches."""
    rig = Rig()
    rig.device.report = report
    observation = DeviceObservation("matrix-a", NOW - timedelta(seconds=1), {ROUTE.destination: ROUTE.source})
    rig.device.after_send = replace(rig.device.now, observation=observation)
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "delivery_unknown"


@pytest.mark.parametrize("fresh", [True, False])
def test_at_the_same_clock_time_only_a_new_observation_is_a_readback(fresh):
    """A fast device answers within one step of a coarse clock. A read that failed returns what was known before."""
    rig = Rig()
    known = DeviceObservation("matrix-a", NOW, {ROUTE.destination: ROUTE.source})
    rig.device.now = replace(rig.device.now, observation=known)
    rig.device.after_send = replace(rig.device.now, observation=replace(known) if fresh else known)
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == ("applied" if fresh else "delivery_unknown")


@pytest.mark.parametrize(
    ("age", "outcome"),
    [(timedelta(seconds=-1), "delivery_unknown"), (timedelta(seconds=30), "applied"),
     (timedelta(seconds=30, microseconds=1), "delivery_unknown")],
)
def test_a_readback_must_be_fresh_as_well(age, outcome):
    """By the same rule as before the send: not from the future and not older than the limit."""
    rig = Rig()
    read = NOW + timedelta(seconds=1)

    async def refresh() -> SessionStatus:
        rig.clock.now = read + age
        routes = {ROUTE.destination: ROUTE.source}
        rig.device.now = replace(rig.device.now, observation=DeviceObservation("matrix-a", read, routes))
        return rig.device.now

    rig.device.refresh = refresh
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == outcome


def test_an_observation_from_while_the_send_was_under_way_is_no_readback():
    rig = Rig()
    rig.device.answer.clear()
    observation = DeviceObservation("matrix-a", NOW + timedelta(seconds=1), {ROUTE.destination: ROUTE.source})
    rig.device.after_send = replace(rig.device.now, observation=observation)

    async def scenario() -> SendResult:
        call = asyncio.create_task(rig.gate.send(REQUEST))
        await rig.device.sending.wait()
        rig.clock.now += timedelta(seconds=2)
        rig.device.answer.set()
        return await call

    assert asyncio.run(scenario()).outcome == "delivery_unknown"


@pytest.mark.parametrize("report", ["acknowledged", "unknown"])
def test_a_device_replaced_during_the_readback_proves_nothing(report):
    """The old session still answers for the old unit, but the device is another one now."""
    rig = Rig()
    rig.device.report = report
    new = Session(rig.clock, replace(rig.device.now, binding_id="bind-2"))
    rig.device.during_refresh = lambda: rig.sessions.update({"matrix-a": new})
    assert asyncio.run(rig.gate.send(REQUEST)).outcome == "delivery_unknown"
    assert new.sends == []


# ---------------------------------------------------------------------- details


def test_no_detail_holds_an_address_or_a_login():
    details = []
    for report in ("not_sent", "refused", "acknowledged", "unknown", OSError(SECRET), asyncio.CancelledError(SECRET)):
        for refresh_error in (None, OSError(SECRET)):
            rig = Rig()
            rig.device.report = report
            rig.device.refresh_error = refresh_error
            result = asyncio.run(rig.gate.send(REQUEST))
            assert result.detail or result.outcome == "applied"
            details.append(result.detail)
    for change, _, _ in CHANGES.values():
        rig = Rig()
        change(rig)
        details.append(asyncio.run(rig.gate.send(REQUEST)).detail)
    assert not [detail for detail in details if "192.0.2.7" in detail or "hunter2" in detail]
