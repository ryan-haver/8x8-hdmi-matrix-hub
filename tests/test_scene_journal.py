"""3B: the scene journal keeps its promises through crashes, races and damaged files.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``. The crash tests stop a change
before and after each of its SQL statements, take the files exactly as they are at that moment,
open them as a new process would, and check what the hub would then claim.

The fixture ``scene_journal_v1.json`` holds expected results worked out by another model from
the rules, without this code. Never change it to fit the code.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hub.domain.scene_types import (
    STATE_OF_OUTCOME,
    Command,
    Fence,
    PlannedStep,
    PortRef,
    Receipt,
    ReceiptKey,
    Route,
    ScenePlan,
    SceneRefusedError,
    SetLayout,
)
from hub.persistence import scene_journal
from hub.persistence.scene_journal import FileSceneJournal, SceneJournalError

pytestmark = pytest.mark.mock

START = datetime(2026, 1, 1, tzinfo=UTC)
OUT_1 = PortRef("matrix-a", "out-1")
OUT_2 = PortRef("viewer-a", "out-1")
STEPS = (
    PlannedStep("s1", Route(PortRef("matrix-a", "in-1"), OUT_1)),
    PlannedStep("s2", SetLayout(OUT_2, "quad"), after=("s1",)),
    PlannedStep("pause", None, wait_ms=500, after=("s2",)),
)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


def key(name: str = "press-1", principal: str = "caller", installation: str = "install-a") -> ReceiptKey:
    return ReceiptKey(installation, principal, name)


def plan(steps: tuple[PlannedStep, ...] = STEPS, scene_id: str = "movie", expires: datetime = START) -> ScenePlan:
    return ScenePlan(
        installation_id="install-a",
        scene_id=scene_id,
        scene_revision="1" * 64,
        dependency_revisions=(),
        topology_revision="2" * 64,
        policy_revision="3" * 64,
        authority_epoch=1,
        principal_id="caller",
        expires_at=expires,
        steps=steps,
        exclusive=frozenset({OUT_1, OUT_2}),
        shared=frozenset(),
    )


def states(receipt: Receipt | None) -> list[str]:
    assert receipt is not None
    return [step.state for step in receipt.steps]


async def open_journal(directory: Path, clock: Callable[[], datetime] | None = None) -> FileSceneJournal:
    return await FileSceneJournal.open(directory / "journal.db", clock or Clock())


@pytest.fixture
async def journal(tmp_path: Path) -> FileSceneJournal:
    return await open_journal(tmp_path)


async def unknown_step(journal: FileSceneJournal, name: str = "press-1") -> Fence:
    """A run whose first send may or may not have arrived."""
    receipt, _ = await journal.accept(key(name), plan())
    await journal.begin_attempt(receipt.run_id, "s1")
    await journal.finish_step(receipt.run_id, "s1", "unknown", "delivery_unknown")
    return Fence(OUT_1, receipt.run_id, "s1")


# ------------------------------------------------------------- independent vectors

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "scene_journal_v1.json").read_text(encoding="utf-8")
)["cases"]
#: Words of the fixture for what happened. They are no outcomes of the contract; the other keys say what to check.
LABELS = {
    *("accepted", "not_found", "skipped", "recovered", "fenced", "fence_released"),
    *("duplicate_attempt_refused", "cancelled_step_cannot_begin", "cancelled_run_refuses_begin_attempt"),
    *("unbegun_step_cannot_confirm", "unbegun_step_cannot_be_unknown", "begun_step_cannot_be_cancelled"),
    *("claimed", "duplicate_claim_refused", "digest_mismatch_refused"),
    *("no_open_intent_refused", "finished_step_claim_refused"),
}


def _port(text: str | None) -> PortRef | None:
    return PortRef(*text.split("/")) if text else None


def _command(given: dict[str, Any] | None) -> Command | None:
    if given is None:
        return None
    if given["kind"] == "route":
        return Route(_port(given["source"]), _port(given["destination"]))
    assert given["kind"] == "set_layout"
    return SetLayout(_port(given["output"]), given["mode"], _port(given["input"]))


def _plan(given: dict[str, Any]) -> ScenePlan:
    return ScenePlan(
        **{
            **given,
            "dependency_revisions": tuple((name, revision) for name, revision in given["dependency_revisions"]),
            "expires_at": datetime.fromisoformat(given["expires_at"]),
            "steps": tuple(
                PlannedStep(step["step_id"], _command(step["command"]), step["wait_ms"], tuple(step["after"]))
                for step in given["steps"]
            ),
            "exclusive": frozenset(map(_port, given["exclusive"])),
            "shared": frozenset(map(_port, given["shared"])),
        }
    )


def _check_receipt(receipt: Receipt | None, expected: dict[str, Any] | None) -> None:
    """The fixture leaves out what the rules do not decide, such as the text of a recovered step."""
    if expected is None:
        assert receipt is None
        return
    assert receipt is not None
    for name, value in expected.items():
        if name == "key":
            assert receipt.key == ReceiptKey(**value)
        elif name == "steps":
            assert len(receipt.steps) == len(value)
            for step, wanted in zip(receipt.steps, value, strict=True):
                assert {field: getattr(step, field) for field in wanted} == wanted
        else:
            assert getattr(receipt, name) == value


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
async def test_independent_vectors(case, tmp_path):
    assert case["given"] == {"journal": "empty"}
    journal = await open_journal(tmp_path)
    saved: dict[str, Any] = {}
    accepted: tuple[Receipt, bool] | None = None
    error: Exception | None = None
    run_id = step_id = ""
    result: Any = None

    def resolve(value: Any) -> Any:
        if isinstance(value, dict):
            return {name: resolve(item) for name, item in value.items()}
        if isinstance(value, list):
            return [resolve(item) for item in value]
        return saved[value[1:]] if isinstance(value, str) and value.startswith("$") else value

    def fence(given: dict[str, Any]) -> Fence:
        return Fence(_port(given["output"]), given["run_id"], given["step_id"])

    for step in case["do"]:
        assert error is None, "only the last call of a case may be refused"
        given = resolve(step)
        call, save_run, save_result, save_digest = (
            given.pop(name, None) for name in ("call", "save_run_id_as", "save_result_as", "save_request_digest_as")
        )
        run_id, step_id = given.get("run_id", run_id), given.get("step_id", step_id)
        result = None
        try:
            if call == "restart":
                journal = await open_journal(tmp_path)
            elif call == "journal.accept":
                accepted = await journal.accept(ReceiptKey(**given.pop("key")), _plan(given.pop("plan")))
                assert not given
                run_id = accepted[0].run_id
            elif call == "journal.release_fence":
                await journal.release_fence(fence(given.pop("fence")), **given)
            else:
                result = await getattr(journal, call.removeprefix("journal."))(**given)
        except (SceneRefusedError, SceneJournalError) as exc:
            error = exc
        if save_run:
            saved[save_run] = run_id
        if save_result:
            saved[save_result] = result
        if save_digest:
            assert accepted is not None
            saved[save_digest] = accepted[0].request_digest

    expected = resolve(case["expect"])
    assert (error is not None) is expected.pop("raises", False), error
    outcome = expected.pop("outcome")
    if isinstance(error, SceneRefusedError):
        assert error.outcome == outcome
    elif outcome in STATE_OF_OUTCOME:
        stored = await journal.receipt(run_id)
        assert stored is not None
        assert [step.outcome for step in stored.steps if step.step_id == step_id] == [outcome]
    else:
        assert outcome in LABELS
    if "is_new" in expected:
        assert accepted is not None
        assert accepted[1] is expected.pop("is_new")
        assert await journal.receipt(run_id) == accepted[0]
    if "same_run_id_as" in expected:
        assert run_id == expected.pop("same_run_id_as")
    if "distinct_run_ids" in expected:
        run_ids = expected.pop("distinct_run_ids")
        assert len(set(run_ids)) == len(run_ids)
    if "receipt" in expected:
        _check_receipt(await journal.receipt(run_id), expected.pop("receipt"))
    if "is_attempting" in expected:
        assert await journal.is_attempting(run_id, step_id) is expected.pop("is_attempting")
    if "claimed" in expected:
        assert result is expected.pop("claimed")
    for name in saved.keys() & expected.keys():
        assert saved[name] is expected.pop(name)
    assert await journal.fences() == {fence(given) for given in expected.pop("fences")}
    # A journal gets no session and no gate, so it has nothing to send with.
    assert expected == {"send_count": 0, "sends": []}


# --------------------------------------------------------------------- accepting


async def test_the_same_request_gets_the_same_receipt_after_a_restart(journal, tmp_path):
    first, new = await journal.accept(key(), plan())
    assert new
    assert (first.key, first.scene_id, first.request_digest) == (key(), "movie", plan().request_digest)
    assert [(step.step_id, step.state, step.outcome) for step in first.steps] == [
        ("s1", "pending", None),
        ("s2", "pending", None),
        ("pause", "pending", None),
    ]
    again = await (await open_journal(tmp_path)).accept(key(), plan(expires=START + timedelta(hours=1)))
    assert again == (first, False)


async def test_a_key_is_never_used_for_two_requests(journal):
    first, _ = await journal.accept(key(), plan())
    with pytest.raises(SceneRefusedError) as refused:
        await journal.accept(key(), plan(scene_id="other"))
    assert refused.value.outcome == "idempotency_conflict"
    assert await journal.receipt(first.run_id) == first


async def test_one_of_many_simultaneous_callers_is_told_it_is_new(journal, tmp_path):
    """Two journals on one file stand for two processes."""
    other = await open_journal(tmp_path)
    results = await asyncio.gather(*(each.accept(key(), plan()) for each in (journal, other) * 8))
    assert len({receipt.run_id for receipt, _ in results}) == 1
    assert [new for _, new in results].count(True) == 1


async def test_a_plan_is_not_accepted_under_a_foreign_key(journal):
    for foreign, outcome in (
        (key(installation="install-b"), "installation_mismatch"),
        (key(principal="somebody"), "policy_rejected"),
    ):
        with pytest.raises(SceneRefusedError) as refused:
            await journal.accept(foreign, plan())
        assert refused.value.outcome == outcome


async def test_a_plan_that_cannot_be_stored_leaves_its_key_free(journal):
    with pytest.raises(SceneJournalError):
        await journal.accept(key(), plan(steps=(STEPS[0], STEPS[0])))
    assert (await journal.accept(key(), plan()))[1]


# ------------------------------------------------------------------ steps


async def test_a_step_begins_once(journal, tmp_path):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    assert not await journal.is_attempting(run_id, "s1")
    results = await asyncio.gather(
        *(each.begin_attempt(run_id, "s1") for each in (journal, await open_journal(tmp_path)) * 4),
        return_exceptions=True,
    )
    assert results.count(None) == 1
    assert sum(isinstance(result, SceneJournalError) for result in results) == 7
    assert await (await open_journal(tmp_path)).is_attempting(run_id, "s1")
    assert not await journal.is_attempting(run_id, "s2")
    await journal.finish_step(run_id, "s1", "confirmed", "applied")
    assert not await journal.is_attempting(run_id, "s1")
    with pytest.raises(SceneJournalError):
        await journal.begin_attempt(run_id, "s1")


async def test_a_begun_step_is_claimed_once(journal, tmp_path):
    """Two journals on one file stand for two processes."""
    run_id = await begun_run(journal)
    callers = (journal, await open_journal(tmp_path)) * 8
    results = await asyncio.gather(*(each.claim_send(run_id, "s1", plan().request_digest) for each in callers))
    assert results.count(True) == 1
    assert results.count(False) == 15
    assert not await (await open_journal(tmp_path)).claim_send(run_id, "s1", plan().request_digest)
    assert await journal.is_attempting(run_id, "s1")  # claimed is not finished
    await journal.finish_step(run_id, "s1", "confirmed", "applied")
    assert not await journal.claim_send(run_id, "s1", plan().request_digest)


async def test_a_refused_claim_does_not_use_up_the_intent(journal):
    digest = plan().request_digest
    run_id = await begun_run(journal)
    other = plan(scene_id="other")
    other_run = (await journal.accept(key("press-2"), other))[0].run_id
    await journal.begin_attempt(run_id, "pause")
    for refused in (
        ("nobody", "s1", digest),
        (run_id, "s9", digest),
        (run_id, "s2", digest),  # not begun
        (run_id, "pause", digest),  # sends nothing
        (run_id, "s1", other.request_digest),  # accepted, but for another run
        (run_id, "s1", ""),
        (other_run, "s1", other.request_digest),  # begun only in the first run
    ):
        assert await journal.claim_send(*refused) is False
    assert await journal.claim_send(run_id, "s1", digest) is True


async def test_a_step_that_ended_unclaimed_cannot_be_claimed(journal):
    run_id = await begun_run(journal)
    await journal.finish_step(run_id, "s1", "failed", "unreachable_before_send")
    assert not await journal.claim_send(run_id, "s1", plan().request_digest)


async def test_a_cancel_does_not_stop_a_begun_send(journal):
    run_id = await begun_run(journal)
    await journal.request_cancel(run_id)
    assert await journal.claim_send(run_id, "s1", plan().request_digest)


@pytest.mark.parametrize("claimed", [False, True])
async def test_a_begun_step_is_unknown_after_a_restart_claimed_or_not(journal, tmp_path, claimed):
    run_id = await begun_run(journal)
    if claimed:
        assert await journal.claim_send(run_id, "s1", plan().request_digest)
    reopened = await open_journal(tmp_path)
    (recovered,) = await reopened.recover()
    assert states(recovered) == ["unknown", "cancelled", "cancelled"]
    assert recovered.steps[0].outcome == "delivery_unknown"
    assert await reopened.fences() == {Fence(OUT_1, run_id, "s1")}
    assert not await reopened.claim_send(run_id, "s1", plan().request_digest)


@pytest.mark.parametrize(
    ("begun", "step_id", "state", "outcome"),
    [
        (False, "s1", "confirmed", "applied"),  # nothing was sent
        (False, "s1", "unknown", "delivery_unknown"),
        (False, "s1", "pending", None),
        (False, "s1", "attempting", None),  # only begin_attempt records an intent
        (False, "s1", "failed", "accepted"),  # not the outcome of a finished step
        (True, "s1", "pending", None),
        (True, "s1", "cancelled", None),  # a begun send runs to its end
        (True, "s1", "confirmed", None),  # no proof
        (True, "s1", "confirmed", "delivery_unknown"),
        (True, "s1", "confirmed", "converged_unattributed"),
        (True, "s1", "failed", "delivery_unknown"),
        (True, "s1", "skipped", None),
        (True, "s1", "unknown", "applied"),
        (True, "pause", "confirmed", "delivery_unknown"),
    ],
)
async def test_an_illegal_end_changes_nothing(journal, begun, step_id, state, outcome):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    if begun:
        await journal.begin_attempt(run_id, step_id)
    before = await journal.receipt(run_id)
    with pytest.raises(SceneJournalError):
        await journal.finish_step(run_id, step_id, state, outcome)
    assert await journal.receipt(run_id) == before
    assert await journal.fences() == frozenset()


@pytest.mark.parametrize(
    ("begun", "step_id", "state", "outcome"),
    [
        (False, "s1", "failed", None),  # the intent could not be recorded
        (False, "s1", "skipped", None),
        (False, "s1", "cancelled", None),
        (True, "s1", "confirmed", "applied"),
        (True, "s1", "failed", "unreachable_before_send"),
        (True, "s1", "skipped", "simulated_not_applied"),
        (False, "pause", "confirmed", None),
        (True, "pause", "confirmed", None),
        (True, "pause", "cancelled", None),
    ],
)
async def test_an_ended_step_stays_ended(journal, begun, step_id, state, outcome):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    if begun:
        await journal.begin_attempt(run_id, step_id)
    ended = await journal.finish_step(run_id, step_id, state, outcome, "why")
    step = next(step for step in ended.steps if step.step_id == step_id)
    assert (step.state, step.outcome, step.detail) == (state, outcome, "why")
    assert await journal.fences() == frozenset()
    with pytest.raises(SceneJournalError):
        await journal.finish_step(run_id, step_id, "failed", None)
    with pytest.raises(SceneJournalError):
        await journal.begin_attempt(run_id, step_id)
    assert await journal.receipt(run_id) == ended


async def test_unknown_runs_and_steps_are_refused(journal):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    assert await journal.receipt("nobody") is None
    assert not await journal.is_attempting("nobody", "s1")
    for call in (
        journal.begin_attempt("nobody", "s1"),
        journal.begin_attempt(run_id, "s9"),
        journal.finish_step(run_id, "s9", "failed", None),
        journal.request_cancel("nobody"),
    ):
        with pytest.raises(SceneJournalError):
            await call


async def test_nothing_begins_after_a_cancel(journal, tmp_path):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    await journal.begin_attempt(run_id, "s1")
    cancelled = await journal.request_cancel(run_id)
    assert cancelled.cancel_requested
    assert states(cancelled) == ["attempting", "pending", "pending"]
    assert await (await open_journal(tmp_path)).receipt(run_id) == cancelled
    with pytest.raises(SceneJournalError):
        await journal.begin_attempt(run_id, "s2")
    assert states(await journal.finish_step(run_id, "s1", "confirmed", "applied"))[0] == "confirmed"


async def test_a_late_cancel_does_not_change_a_finished_run(journal):
    run_id = (await journal.accept(key(), plan(steps=STEPS[:1])))[0].run_id
    await journal.begin_attempt(run_id, "s1")
    finished = await journal.finish_step(run_id, "s1", "confirmed", "applied")
    assert await journal.request_cancel(run_id) == finished
    assert not finished.cancel_requested


# ------------------------------------------------------------- fences and restarts


@pytest.mark.parametrize("outcome", ["delivery_unknown", "converged_unattributed", "delegated_accepted", None])
async def test_an_unknown_step_fences_its_output_until_release(journal, tmp_path, outcome):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    await journal.begin_attempt(run_id, "s1")
    await journal.finish_step(run_id, "s1", "unknown", outcome)
    fence = Fence(OUT_1, run_id, "s1")
    reopened = await open_journal(tmp_path)
    await reopened.recover()
    assert await reopened.fences() == {fence}

    for wrong in (Fence(OUT_2, run_id, "s1"), Fence(OUT_1, run_id, "s2"), Fence(OUT_1, "nobody", "s1")):
        with pytest.raises(SceneJournalError):
            await reopened.release_fence(wrong, "owner", "checked the screen")
    for who, why in (("", "checked"), ("owner", " ")):
        with pytest.raises(SceneJournalError):
            await reopened.release_fence(fence, who, why)
    assert await reopened.fences() == {fence}

    await reopened.release_fence(fence, "owner", "checked the screen")
    assert await reopened.fences() == frozenset()
    assert states(await reopened.receipt(run_id))[0] == "unknown"
    with pytest.raises(SceneJournalError):
        await reopened.release_fence(fence, "somebody", "again")
    with closing(sqlite3.connect(tmp_path / "journal.db")) as db:
        assert db.execute("SELECT released_by, release_reason, released_at FROM fences").fetchall() == [
            ("owner", "checked the screen", int(START.timestamp()))
        ]


async def test_each_uncertain_send_to_an_output_keeps_its_own_fence(journal):
    first, second = await unknown_step(journal, "press-1"), await unknown_step(journal, "press-2")
    await journal.release_fence(first, "owner", "checked")
    assert await journal.fences() == {second}


async def test_recovery_ends_every_open_run_without_a_claim(journal, tmp_path):
    begun = (await journal.accept(key("begun"), plan()))[0].run_id
    await journal.begin_attempt(begun, "s1")
    waiting = (await journal.accept(key("waiting"), plan()))[0].run_id
    await journal.begin_attempt(waiting, "pause")
    done = (await journal.accept(key("done"), plan(steps=STEPS[:1])))[0].run_id
    await journal.begin_attempt(done, "s1")
    finished = await journal.finish_step(done, "s1", "confirmed", "applied")

    reopened = await open_journal(tmp_path)
    recovered = await reopened.recover()
    assert [receipt.run_id for receipt in recovered] == [begun, waiting]
    assert states(recovered[0]) == ["unknown", "cancelled", "cancelled"]
    assert [step.outcome for step in recovered[0].steps] == ["delivery_unknown", None, None]
    assert states(recovered[1]) == ["cancelled", "cancelled", "unknown"]
    assert all(receipt.finished for receipt in recovered)
    assert await reopened.fences() == {Fence(OUT_1, begun, "s1")}  # a pause has no output

    assert await reopened.recover() == ()
    assert await reopened.receipt(begun) == recovered[0]
    assert await reopened.receipt(done) == finished
    assert await reopened.accept(key("begun"), plan()) == (recovered[0], False)
    with pytest.raises(SceneJournalError):
        await reopened.begin_attempt(begun, "s2")


async def test_recovery_does_not_bring_back_a_released_fence(journal):
    fence = await unknown_step(journal)
    await journal.release_fence(fence, "owner", "checked")
    await journal.recover()
    assert await journal.fences() == frozenset()


# --------------------------------------------------------------------- retention


async def finished_run(journal: FileSceneJournal, name: str) -> str:
    run_id = (await journal.accept(key(name), plan(steps=STEPS[:1])))[0].run_id
    await journal.finish_step(run_id, "s1", "skipped", None)
    return run_id


async def test_only_old_finished_receipts_without_a_fence_are_dropped(journal, monkeypatch):
    monkeypatch.setattr(scene_journal, "KEPT_RECEIPTS", 2)
    fence = await unknown_step(journal, "fenced")
    for step_id in ("s2", "pause"):
        await journal.finish_step(fence.run_id, step_id, "skipped", None)
    unfinished = (await journal.accept(key("unfinished"), plan()))[0].run_id
    runs = [await finished_run(journal, f"run-{i}") for i in range(5)]
    await journal.accept(key("last"), plan())

    assert [await journal.receipt(run_id) is not None for run_id in runs] == [False, False, False, True, True]
    assert await journal.receipt(fence.run_id) is not None
    assert await journal.receipt(unfinished) is not None

    await journal.release_fence(fence, "owner", "checked")
    await journal.accept(key("after release"), plan())
    assert await journal.receipt(fence.run_id) is None


async def test_the_key_of_a_dropped_receipt_stays_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_journal, "KEPT_RECEIPTS", 1)
    clock = Clock()
    journal = await open_journal(tmp_path, clock)
    for name in ("old", "newer"):
        await finished_run(journal, name)
    await journal.accept(key("drops old"), plan())

    clock.now = START + scene_journal.DROPPED_KEY_REFUSED_FOR - timedelta(seconds=1)
    reopened = await open_journal(tmp_path, clock)
    for request in (plan(steps=STEPS[:1]), plan()):
        with pytest.raises(SceneRefusedError) as refused:
            await reopened.accept(key("old"), request)
        assert refused.value.outcome == "idempotency_conflict"
    clock.now += timedelta(seconds=1)
    assert (await reopened.accept(key("old"), plan()))[1]


async def test_a_clock_that_fell_back_does_not_free_a_key_early(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_journal, "KEPT_RECEIPTS", 1)
    clock = Clock()
    journal = await open_journal(tmp_path, clock)
    for name in ("a", "b", "c"):
        await finished_run(journal, name)  # drops "a" with the right time
    clock.now = datetime(1970, 1, 1, tzinfo=UTC)
    await finished_run(journal, "d")  # drops "b"
    clock.now = START + timedelta(days=1)
    with pytest.raises(SceneRefusedError):
        await journal.accept(key("b"), plan())


@pytest.mark.parametrize("now", [datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1)))])
async def test_a_time_that_is_not_utc_is_refused(tmp_path, now):
    journal = await open_journal(tmp_path, lambda: now)
    with pytest.raises(ValueError, match="UTC"):
        await journal.accept(key(), plan())


# ---------------------------------------------------------------- damaged stores


def _files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def _sql(statement: str) -> Callable[[Path], None]:
    def change(path: Path) -> None:
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.executescript(statement)

    return change


def _overwrite(offset: int, data: bytes) -> Callable[[Path], None]:
    def change(path: Path) -> None:
        with path.open("r+b") as file:
            file.seek(offset)
            file.write(data)

    return change


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_bytes(b""),
        lambda path: path.write_bytes(b"not a database" * 100),
        lambda path: path.write_bytes(path.read_bytes()[:50]),
        lambda path: path.write_bytes(path.read_bytes()[:8192]),
        _overwrite(4096, b"\xff" * 4096),
        _overwrite(8192, b"\x00" * 4096),
        _sql("PRAGMA user_version = 2"),
        _sql("PRAGMA user_version = 0"),
        _sql("PRAGMA application_id = 7"),
        _sql("DROP TABLE fences"),
        _sql("ALTER TABLE steps ADD COLUMN later TEXT"),
        _sql("PRAGMA ignore_check_constraints = ON; UPDATE steps SET state = 'attempted'"),
    ],
    ids=[
        "empty",
        "text",
        "cut-header",
        "cut",
        "page-2",
        "page-3",
        "newer",
        "older",
        "foreign",
        "no-fences",
        "changed",
        "bad-state",
    ],
)
async def test_a_store_that_cannot_be_trusted_is_refused_and_left_alone(journal, tmp_path, damage):
    await unknown_step(journal)
    damage(tmp_path / "journal.db")
    before = _files(tmp_path)
    for _ in range(2):
        with pytest.raises(SceneJournalError):
            await open_journal(tmp_path)
    assert _files(tmp_path) == before


async def test_a_newer_store_in_another_journal_mode_is_left_alone(journal, tmp_path):
    """SQLite would create two more files next to it just by looking."""
    _sql("PRAGMA user_version = 2")(tmp_path / "journal.db")
    _sql("PRAGMA journal_mode = WAL")(tmp_path / "journal.db")
    before = _files(tmp_path)
    with pytest.raises(SceneJournalError, match="version 2"):
        await open_journal(tmp_path)
    assert _files(tmp_path) == before


async def test_a_missing_directory_or_an_orphaned_rollback_journal_is_refused(tmp_path):
    with pytest.raises(SceneJournalError):
        await open_journal(tmp_path / "not-mounted")
    assert not (tmp_path / "not-mounted").exists()
    (tmp_path / "journal.db-journal").write_bytes(b"left behind")
    with pytest.raises(SceneJournalError):
        await open_journal(tmp_path)
    assert _files(tmp_path) == {"journal.db-journal": b"left behind"}


async def test_an_unreadable_store_is_refused(tmp_path):
    (tmp_path / "journal.db").mkdir()
    with pytest.raises(SceneJournalError):
        await open_journal(tmp_path)


async def test_a_store_that_disappears_is_not_started_again(journal, tmp_path):
    run_id = (await journal.accept(key(), plan()))[0].run_id
    (tmp_path / "journal.db").unlink()
    for call in (journal.accept(key("next"), plan()), journal.begin_attempt(run_id, "s1"), journal.fences()):
        with pytest.raises(SceneJournalError):
            await call
    assert _files(tmp_path) == {}


# ------------------------------------------------------------------------ crashes


class StoppedError(Exception):
    """The process stops here."""


class StopAt:
    """Stops at one chosen point and keeps a copy of the files, as a dead process leaves them."""

    def __init__(self, directory: Path, survivor: Path, point: int) -> None:
        self.directory, self.survivor, self.point = directory, survivor, point
        self.reached = 0

    def __call__(self) -> None:
        if self.reached == self.point:
            shutil.copytree(self.directory, self.survivor)
        self.reached += 1
        if self.reached > self.point:
            raise StoppedError

    @property
    def stopped(self) -> bool:
        return self.reached > self.point


def _install(monkeypatch: pytest.MonkeyPatch, stop: Callable[[], None]) -> None:
    class Connection(sqlite3.Connection):
        def execute(self, *args: Any) -> sqlite3.Cursor:
            stop()
            result = super().execute(*args)
            stop()
            return result

    connect, link = sqlite3.connect, os.link

    def stopping_link(source: Path, target: Path) -> None:
        stop()
        link(source, target)
        stop()

    monkeypatch.setattr(scene_journal.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Connection, **kw))
    monkeypatch.setattr(scene_journal.os, "link", stopping_link)


async def crash_everywhere(
    tmp_path: Path,
    prepare: Callable[[FileSceneJournal], Awaitable[Any]],
    change: Callable[[FileSceneJournal, Any], Awaitable[Any]],
    observe: Callable[[FileSceneJournal, Any], Awaitable[Any]],
) -> list[Any]:
    """What a restarted hub sees after a stop at each point of ``change``, in order."""
    start = tmp_path / "start"
    start.mkdir()
    prepared = await prepare(await open_journal(start))
    seen = []
    for point in range(500):
        directory, survivor = tmp_path / f"{point}", tmp_path / f"{point}-after"
        shutil.copytree(start, directory)
        journal = await open_journal(directory)
        stop = StopAt(directory, survivor, point)
        with pytest.MonkeyPatch.context() as patch:
            _install(patch, stop)
            if stopped := not await _completes(change(journal, prepared)):
                assert stop.stopped
        if not stopped:
            return seen
        seen.append(await observe(await open_journal(survivor), prepared))
    raise AssertionError("the change never completed")


async def _completes(change: Awaitable[Any]) -> bool:
    try:
        await change
    except StoppedError:
        return False
    return True


def one_switch(seen: list[Any], before: Any, after: Any) -> bool:
    """Everything before one moment, everything after it, and no third state."""
    switch = seen.index(after)
    return switch > 0 and seen == [before] * switch + [after] * (len(seen) - switch)


async def begun_run(journal: FileSceneJournal) -> str:
    run_id = (await journal.accept(key(), plan()))[0].run_id
    await journal.begin_attempt(run_id, "s1")
    return run_id


async def states_and_fences(journal: FileSceneJournal, run_id: str) -> tuple[list[str], int]:
    return states(await journal.receipt(run_id)), len(await journal.fences())


async def test_a_crash_while_creating_the_store_never_blocks_the_next_start(tmp_path):
    for point in range(500):
        directory, survivor = tmp_path / f"{point}", tmp_path / f"{point}-after"
        directory.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            _install(patch, StopAt(directory, survivor, point))
            if await _completes(open_journal(directory)):
                break
        assert (await (await open_journal(survivor)).accept(key(), plan()))[1]
    assert point > 10


async def test_a_crash_while_accepting_leaves_all_or_nothing(tmp_path):
    async def nothing(journal: FileSceneJournal) -> None: ...

    async def observe(journal: FileSceneJournal, _: None) -> tuple[bool, list[str]]:
        receipt, new = await journal.accept(key(), plan())
        return new, states(receipt)

    seen = await crash_everywhere(tmp_path, nothing, lambda journal, _: journal.accept(key(), plan()), observe)
    assert one_switch(seen, (True, ["pending"] * 3), (False, ["pending"] * 3))


async def test_a_crash_around_the_intent(tmp_path):
    async def accepted(journal: FileSceneJournal) -> str:
        return (await journal.accept(key(), plan()))[0].run_id

    seen = await crash_everywhere(
        tmp_path,
        accepted,
        lambda journal, run_id: journal.begin_attempt(run_id, "s1"),
        lambda journal, run_id: journal.is_attempting(run_id, "s1"),
    )
    assert one_switch(seen, False, True)


async def test_a_crash_around_the_claim_never_allows_a_second_send(tmp_path):
    """The caller sends only after the claim returned, so a stored claim must never be given again."""
    seen = await crash_everywhere(
        tmp_path,
        begun_run,
        lambda journal, run_id: journal.claim_send(run_id, "s1", plan().request_digest),
        lambda journal, run_id: journal.claim_send(run_id, "s1", plan().request_digest),
    )
    assert one_switch(seen, True, False)


async def _accept_wins(journal: FileSceneJournal, run_id: str) -> bool:
    return (await journal.accept(key("press-2"), plan()))[1]


async def _begin_wins(journal: FileSceneJournal, run_id: str) -> bool:
    await journal.begin_attempt(run_id, "s2")
    return True


async def _claim_wins(journal: FileSceneJournal, run_id: str) -> bool:
    return await journal.claim_send(run_id, "s1", plan().request_digest)


@pytest.mark.parametrize("change", [_accept_wins, _begin_wins, _claim_wins])
async def test_a_second_process_at_any_moment_never_wins_as_well(tmp_path, monkeypatch, change):
    """The rival tries once between each two statements of the first caller, and once more afterwards."""
    monkeypatch.setattr(scene_journal, "_BUSY_SECONDS", 0)  # a locked store refuses the rival at once
    winners = []

    async def wins(journal: FileSceneJournal, run_id: str) -> bool:
        try:
            return await change(journal, run_id)
        except SceneJournalError:
            return False

    for point in range(500):
        directory = tmp_path / f"{point}"
        directory.mkdir()
        first, rival = await open_journal(directory), await open_journal(directory)
        run_id = await begun_run(first)
        reached = 0
        rival_won = False

        def interrupt(rival: FileSceneJournal = rival, run_id: str = run_id, point: int = point) -> None:
            nonlocal reached, rival_won
            reached += 1
            if reached == point + 1:
                rival_won = asyncio.run(wins(rival, run_id))

        with pytest.MonkeyPatch.context() as patch:
            _install(patch, interrupt)
            first_won = await wins(first, run_id)
        if reached <= point:
            break
        rival_won = rival_won or await wins(rival, run_id)
        assert first_won is not rival_won, f"both or neither won at point {point}"
        winners.append(first_won)
    assert set(winners) == {True, False}  # the rival really got its turn


async def test_no_crash_separates_an_unknown_step_from_its_fence(tmp_path):
    seen = await crash_everywhere(
        tmp_path,
        begun_run,
        lambda journal, run_id: journal.finish_step(run_id, "s1", "unknown", "delivery_unknown"),
        states_and_fences,
    )
    assert one_switch(seen, (["attempting", "pending", "pending"], 0), (["unknown", "pending", "pending"], 1))


async def test_a_crash_during_recovery_can_be_recovered(tmp_path):
    after = (["unknown", "cancelled", "cancelled"], 1)

    async def observe(journal: FileSceneJournal, run_id: str) -> tuple[list[str], int]:
        found = await states_and_fences(journal, run_id)
        await journal.recover()
        assert await states_and_fences(journal, run_id) == after
        return found

    seen = await crash_everywhere(tmp_path, begun_run, lambda journal, _: journal.recover(), observe)
    assert one_switch(seen, (["attempting", "pending", "pending"], 0), after)


async def test_a_crash_during_a_release_keeps_the_fence_or_the_record(tmp_path):
    async def observe(journal: FileSceneJournal, _: Fence) -> tuple[int, str | None]:
        with closing(sqlite3.connect(journal._path)) as db:
            (who,) = db.execute("SELECT released_by FROM fences").fetchone()
        return len(await journal.fences()), who

    seen = await crash_everywhere(
        tmp_path, unknown_step, lambda journal, fence: journal.release_fence(fence, "owner", "checked"), observe
    )
    assert one_switch(seen, (1, None), (0, "owner"))


async def test_no_crash_forgets_the_key_of_a_dropped_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_journal, "KEPT_RECEIPTS", 1)

    async def two_finished(journal: FileSceneJournal) -> str:
        old = await finished_run(journal, "old")
        await finished_run(journal, "newer")
        return old

    async def observe(journal: FileSceneJournal, old: str) -> str:
        if await journal.receipt(old) is not None:
            return "kept"
        with pytest.raises(SceneRefusedError):
            await journal.accept(key("old"), plan(steps=STEPS[:1]))
        return "refused"

    seen = await crash_everywhere(
        tmp_path, two_finished, lambda journal, _: journal.accept(key("next"), plan()), observe
    )
    assert one_switch(seen, "kept", "refused")


async def test_a_change_that_was_half_written_to_the_file_is_undone(journal, tmp_path):
    """The power goes while SQLite is copying the change into the store itself."""
    run_id = await begun_run(journal)
    before = (tmp_path / "journal.db").read_bytes()
    survivor = tmp_path / "after"
    survivor.mkdir()
    with closing(sqlite3.connect(tmp_path / "journal.db", isolation_level=None)) as db:
        db.execute("PRAGMA cache_size = 1")  # write pages to the file before the commit
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE steps SET state = 'confirmed'")
        db.executemany(
            "INSERT INTO fences VALUES (?, 's', 'd', 'p', NULL, NULL, NULL)", [(f"{i}",) for i in range(999)]
        )
        for name in ("journal.db", "journal.db-journal"):
            shutil.copy(tmp_path / name, survivor / name)
    assert (survivor / "journal.db").read_bytes() != before
    assert await states_and_fences(await open_journal(survivor), run_id) == (["attempting", "pending", "pending"], 0)


@pytest.mark.parametrize(("moment", "attempting"), [("before", False), ("after", True)])
async def test_a_killed_process_leaves_what_it_reported(journal, tmp_path, moment, attempting):
    """The same with a process that really dies at the commit."""
    run_id = (await journal.accept(key(), plan()))[0].run_id
    child = f"""
import asyncio, os, sqlite3, sys
from datetime import UTC, datetime
from hub.persistence.scene_journal import FileSceneJournal
real = sqlite3.connect
class Dying(sqlite3.Connection):
    def execute(self, *args):
        if args[0] == "COMMIT" and {moment!r} == "before": os._exit(9)
        result = super().execute(*args)
        if args[0] == "COMMIT": os._exit(9)
        return result
async def main():
    journal = await FileSceneJournal.open(sys.argv[1], lambda: datetime.now(UTC))
    sqlite3.connect = lambda *a, **kw: real(*a, factory=Dying, **kw)
    await journal.begin_attempt(sys.argv[2], "s1")
asyncio.run(main())
"""
    source = str(Path(scene_journal.__file__).parents[2])
    done = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-c", child, str(tmp_path / "journal.db"), run_id],
        env={**os.environ, "PYTHONPATH": source},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == 9, done.stderr.decode()
    assert await (await open_journal(tmp_path)).is_attempting(run_id, "s1") is attempting


# ------------------------------------------------------------ durability and the loop


async def test_every_change_waits_for_the_disk(journal, monkeypatch):
    """A power cut cannot be staged here, so this pins the two settings that survive one."""
    modes = []

    class Connection(sqlite3.Connection):
        def execute(self, *args: Any) -> sqlite3.Cursor:
            if args[0] == "COMMIT":
                modes.append([super(Connection, self).execute(f"PRAGMA {p}").fetchone()[0] for p in PRAGMAS])
            return super().execute(*args)

    PRAGMAS = ("journal_mode", "synchronous")  # noqa: N806
    connect = sqlite3.connect
    monkeypatch.setattr(scene_journal.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Connection, **kw))
    await unknown_step(journal)
    assert modes == [["delete", 3]] * 3  # 3 is EXTRA


async def test_a_slow_disk_does_not_stop_the_event_loop(journal, monkeypatch):
    loop_ran = threading.Event()
    waited = []
    connect = sqlite3.connect

    def slow_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        waited.append(loop_ran.wait(timeout=30))
        return connect(*args, **kwargs)

    monkeypatch.setattr(scene_journal.sqlite3, "connect", slow_connect)
    accepting = asyncio.create_task(journal.accept(key(), plan()))
    await asyncio.sleep(0)
    assert not accepting.done()
    loop_ran.set()
    assert (await accepting)[1]
    assert waited == [True]


async def test_a_failed_write_is_reported_and_changes_nothing(journal, monkeypatch):
    run_id = (await journal.accept(key(), plan()))[0].run_id

    class Full(sqlite3.Connection):
        def execute(self, *args: Any) -> sqlite3.Cursor:
            if args[0] == "COMMIT":
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(*args)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(scene_journal.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Full, **kw))
        with pytest.raises(SceneJournalError):
            await journal.begin_attempt(run_id, "s1")
    assert not await journal.is_attempting(run_id, "s1")
    assert states(await journal.finish_step(run_id, "s1", "failed", None, "the intent was not recorded"))[0] == "failed"


async def test_a_disk_without_hard_links_is_named_as_the_cause(tmp_path, monkeypatch):
    def no_links(source: Path, target: Path) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(scene_journal.os, "link", no_links)
    with pytest.raises(SceneJournalError, match="no hard links"):
        await open_journal(tmp_path)
    assert list(tmp_path.iterdir()) == []
