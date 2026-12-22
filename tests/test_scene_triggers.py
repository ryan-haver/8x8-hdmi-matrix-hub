"""Scene engine: buttons, events and schedules, and the record that makes them run once.

The fixture ``scene_triggers_v1.json`` holds expected results worked out by
another model family, from the rules in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``
and without this code. Never change it to fit the code.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import struct
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from hub.domain.scene_permissions import Authority, Effect, PermissionRequest, Principal, check_scene_permission
from hub.domain.scene_triggers import Once, Trigger, TriggerScheduler, Weekly, next_occurrence
from hub.domain.scene_types import Receipt, ReceiptKey, SceneRefusedError, StepRecord
from hub.persistence.occurrences import Occurrence, OccurrenceStore, OccurrenceStoreError

pytestmark = pytest.mark.mock

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "scene_triggers_v1.json").read_text(encoding="utf-8")
)["cases"]

#: Cases that the rules or the interfaces leave open, with the reason.
OPEN_CASES = {
    "external_event_duplicate_event_id_while_inflight_returns_same_receipt": (
        "SceneRunner.run returns a receipt only once it is finished, so the repeated event waits for it instead of "
        "answering 'accepted'; see test_the_same_event_during_its_run_waits_for_the_same_receipt"
    )
}

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DAILY = frozenset(range(7))
SUNDAY = frozenset({6})
MINUTE = timedelta(minutes=1)

# ------------------------------------------------------------------ time zones

#: The rules in force in 2026 and 2027, in the POSIX form that every tz file ends with.
TZ_RULES = {"Europe/Berlin": "CET-1CEST,M3.5.0,M10.5.0/3", "America/Denver": "MST7MDT,M3.2.0,M11.1.0"}


def _zone_from_rule(key: str) -> ZoneInfo:
    """A real ``ZoneInfo`` without a tz database, which Windows does not have."""
    header = b"TZif2" + bytes(15)
    empty_v1 = header + struct.pack(">6l", 0, 0, 0, 0, 0, 0)
    one_type = header + struct.pack(">6l", 0, 0, 0, 0, 1, 4) + struct.pack(">lbb", 0, 0, 0) + b"LMT\0"
    return ZoneInfo.from_file(io.BytesIO(empty_v1 + one_type + b"\n" + TZ_RULES[key].encode() + b"\n"), key=key)


BERLIN = _zone_from_rule("Europe/Berlin")
DENVER = _zone_from_rule("America/Denver")
ZONES = {"Europe/Berlin": BERLIN, "America/Denver": DENVER}


@pytest.mark.parametrize("key", TZ_RULES)
def test_the_zones_of_these_tests_match_the_tz_database(key):
    try:
        real = ZoneInfo(key)
    except ZoneInfoNotFoundError:
        pytest.skip("this computer has no tz database")
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    while moment.year < 2028:
        assert moment.astimezone(real).utcoffset() == moment.astimezone(ZONES[key]).utcoffset()
        moment += timedelta(minutes=30)


# --------------------------------------------------------------------- doubles


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


class Clock:
    def __init__(self, now: str) -> None:
        self.now = at(now)

    def __call__(self) -> datetime:
        return self.now


class Runner:
    """Stands in for planner, executor and journal: it "sends" the steps and returns their receipt."""

    def __init__(self) -> None:
        self.keys: list[ReceiptKey] = []
        self.sends: list[Any] = []
        #: Raise from here to refuse or break a run, or look at the world while it runs.
        self.check: Callable[[str, ReceiptKey], None] = lambda scene_id, key: None
        self.steps: Callable[[str], list[Any]] = lambda scene_id: [scene_id]
        #: Scenes that wait until their gate opens.
        self.gates: dict[str, asyncio.Event] = {}
        self.run_ids: dict[str, str] = {}
        self.leaves_open = False

    async def run(self, scene_id: str, key: ReceiptKey, *, pressed_by=None, expected_digest=None) -> Receipt:
        self.keys.append(key)
        self.check(scene_id, key)
        if scene_id in self.gates:
            async with asyncio.timeout(20):  # a run that should not have begun fails its test instead of hanging it
                await self.gates[scene_id].wait()
        self.sends += self.steps(scene_id)
        run_id = self.run_ids.get(key.idempotency_key, f"run-{len(self.keys)}")
        last = StepRecord("step-2", "attempting") if self.leaves_open else StepRecord("step-2", "confirmed", "applied")
        return Receipt(run_id, key, "digest", scene_id, (StepRecord("step-1", "confirmed", "applied", "ok"), last))


class Hub:
    """One hub: a store on disk, a clock, a runner and the saved triggers."""

    def __init__(self, path: Path, now: str, *triggers: Trigger, zone: ZoneInfo = BERLIN, keep: int = 200) -> None:
        self.path = path / "occurrences.db"
        self.zone = zone
        self.clock = Clock(now)
        self.runner = Runner()
        self.triggers = list(triggers)
        self.store = OccurrenceStore(self.path, keep)
        self.scheduler = self.another_scheduler()

    def another_scheduler(self, **changes: Any) -> TriggerScheduler:
        parts: dict[str, Any] = {
            "installation_id": "install-a",
            "zone": lambda: self.zone,
            "triggers": lambda: self.triggers,
            "runner": self.runner,
            "store": self.store,
            "now": self.clock,
            "sleep": _no_sleep,
        }
        return TriggerScheduler(**{**parts, **changes})

    async def tick(self, now: str | None = None) -> None:
        if now:
            self.clock.now = at(now)
        await self.scheduler.tick()
        await self.scheduler.wait_for_runs()

    def states(self, trigger_id: str | None = None) -> list[tuple[str, str]]:
        """The record, oldest first, as (event ID or scheduled time, state)."""
        return [
            (entry.event_id or f"{entry.due_at:%Y-%m-%d %H:%M}", entry.state)
            for entry in reversed(self.store.history(trigger_id))
        ]


async def _no_sleep(seconds: float) -> None:
    raise AssertionError("this test does not sleep")


def trigger(
    when: Any = "button", trigger_id: str = "trig-a", scene_id: str = "scene-a", saved: str = "2026-01-01T00:00Z"
) -> Trigger:
    return Trigger(trigger_id, scene_id, "owner", when, at(saved))


async def until(condition: Callable[[], bool]) -> None:
    """Let the other tasks and their threads work."""
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0)


# --------------------------------------------------------- the expected results


def _saved_trigger(given: dict[str, Any], entry: dict[str, Any]) -> Trigger:
    first = min([at(claim["scheduled_for"]) for claim in given["claimed_occurrences"]] + [at(given["now"])])
    when: Any = entry["kind"]
    if when == "schedule":
        local_time = time.fromisoformat(entry["local_time"])
        if entry["schedule_kind"] == "once":
            when = Once(date.fromisoformat(entry["local_date"]), local_time)
        else:
            when = Weekly(frozenset(WEEKDAYS.index(day) for day in entry["days"]), local_time)
    return Trigger(entry["trigger_id"], entry["scene_id"], entry["principal_id"], when, first - timedelta(days=1))


def _device(step: dict[str, Any]) -> str:
    return (step["destination"] if step["kind"] == "route" else step["output"]).split("/")[0]


def _permission_check(given: dict[str, Any]) -> Callable[[str, ReceiptKey], None]:
    who = given["principal"]
    principal = Principal(who["installation_id"], who["principal_id"], frozenset(who["device_ids"]), who["revoked"])
    kinds = {"route": "route", "set_layout": "output_setting"}

    def check(scene_id: str, key: ReceiptKey) -> None:
        assert key.principal_id == principal.principal_id
        steps = next(scene["steps"] for scene in given["scenes"] if scene["scene_id"] == scene_id)
        effects = tuple(Effect(kinds[step["kind"]], _device(step)) for step in steps)
        decision = check_scene_permission(
            given["installation_id"],
            Authority(given["authority"]["mode"], given["authority"]["epoch"]),
            principal,
            PermissionRequest(key.installation_id, given["authority"]["epoch"], effects),
        )
        if not decision.permitted:
            raise SceneRefusedError(decision.outcome, "no permission", scene_id)

    return check


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
async def test_independent_vectors(case, tmp_path):
    if case["id"] in OPEN_CASES:
        pytest.skip(OPEN_CASES[case["id"]])
    given, expected = case["given"], dict(case["expect"])
    hub = Hub(tmp_path, given["now"], zone=ZONES[given["time_zone"]])
    hub.triggers = [_saved_trigger(given, entry) for entry in given["triggers"]]
    scenes = {scene["scene_id"]: scene["steps"] for scene in given["scenes"]}
    hub.runner.steps = lambda scene_id: [{"device_id": _device(step), "command": step} for step in scenes[scene_id]]

    # What happened before: the same calls, so that the record is a real one.
    gate = asyncio.Event()
    earlier = []
    for receipt in given["existing_receipts"]:
        event_id = receipt["key"]["idempotency_key"]
        hub.runner.run_ids[f"{receipt['trigger_id']}:event:{event_id}"] = receipt["run_id"]
        if not receipt["finished"]:
            hub.runner.gates[receipt["scene_id"]] = gate
        earlier.append(asyncio.create_task(hub.scheduler.deliver(receipt["trigger_id"], event_id)))
        await until(lambda: earlier[-1].done() or len(hub.runner.keys) == len(earlier))
        if receipt["finished"]:
            await earlier[-1]
    for claim in given["claimed_occurrences"]:
        entry = Occurrence(
            claim["trigger_id"],
            "scene-show",
            "missed" if claim["status"] == "missed" else "claimed",
            at(claim["scheduled_for"]),
            due_at=at(claim["scheduled_for"]),
        )
        assert hub.store.add(entry)[1]
        if claim["status"] == "completed":
            hub.store.finish(Occurrence(**{**vars(entry), "state": "finished"}))
    before = len(hub.store.history())
    hub.runner.sends.clear()
    hub.runner.check = _permission_check(given)
    if not given["claim_store_healthy"]:
        hub.path.write_bytes(b"not a database" * 100)

    result: Occurrence | None = None
    outcome = "not_due"
    new = 0
    for step in case["do"]:
        hub.clock.now = at(step["at"])
        if step["action"] in ("press_button", "receive_event"):
            result = await hub.scheduler.deliver(step["trigger_id"], step["event_id"])
            continue
        if step["action"] == "recover_and_tick_scheduler":
            hub.store.recover()
            assert {entry.state for entry in hub.store.history()} == {"interrupted"}
            outcome = "not_rerun"
        scheduler = hub.another_scheduler()
        try:
            started = await scheduler.tick()
        except OccurrenceStoreError:
            outcome = "claim_failed"
            continue
        await scheduler.wait_for_runs()
        new += len(started)
        if started:
            result = hub.store.history()[0]

    if result:
        receipt = result.receipt
        outcome = result.outcome or result.state
        if receipt:
            assert result.state == "finished"
            assert {record.outcome for record in receipt.steps} == {"applied"}
            outcome = "applied"
    assert outcome == expected.pop("outcome")
    assert hub.runner.sends == expected.pop("sends")
    assert len(hub.runner.sends) == expected.pop("send_count")
    if "run_id" in expected:
        assert result.receipt.run_id == expected.pop("run_id")
    if "same_receipt" in expected:
        assert (result.receipt in [task.result().receipt for task in earlier]) is expected.pop("same_receipt")
    if "scheduled_for" in expected:
        assert result.due_at == at(expected.pop("scheduled_for"))
    if "claimed_by_count" in expected:
        assert new == expected.pop("claimed_by_count")
    if expected.pop("refused", False):
        assert result.state == "refused"
    if expected.pop("recorded_missed", False):
        assert result.state == "missed"
    if expected.pop("recorded", False):
        assert len(hub.store.history()) == before + 1
    assert not expected, "an expectation that this test does not check"
    gate.set()
    await asyncio.gather(*earlier)


# ----------------------------------------------------------------- local times


@pytest.mark.parametrize(
    ("zone", "day", "local", "expected"),
    [
        # The skipped hour, its edges, and the minutes around it.
        (BERLIN, "2026-03-29", "01:59", "2026-03-29T00:59Z"),
        (BERLIN, "2026-03-29", "02:00", "2026-03-29T01:00Z"),
        (BERLIN, "2026-03-29", "02:59", "2026-03-29T01:00Z"),
        (BERLIN, "2026-03-29", "03:00", "2026-03-29T01:00Z"),
        (BERLIN, "2026-03-29", "03:01", "2026-03-29T01:01Z"),
        (BERLIN, "2027-03-28", "02:30", "2027-03-28T01:00Z"),
        (DENVER, "2026-03-08", "02:30", "2026-03-08T09:00Z"),
        (DENVER, "2027-03-14", "02:30", "2027-03-14T09:00Z"),
        (DENVER, "2027-03-14", "03:30", "2027-03-14T09:30Z"),
        # The repeated hour runs the first time, and the hour after it exists once.
        (BERLIN, "2026-10-25", "02:00", "2026-10-25T00:00Z"),
        (BERLIN, "2026-10-25", "02:59", "2026-10-25T00:59Z"),
        (BERLIN, "2026-10-25", "03:00", "2026-10-25T02:00Z"),
        (BERLIN, "2027-10-31", "02:30", "2027-10-31T00:30Z"),
        (DENVER, "2026-11-01", "01:30", "2026-11-01T07:30Z"),
        (DENVER, "2027-11-07", "01:30", "2027-11-07T07:30Z"),
        (DENVER, "2027-11-07", "02:00", "2027-11-07T09:00Z"),
    ],
)
def test_clock_changes(zone, day, local, expected):
    once = Once(date.fromisoformat(day), time.fromisoformat(local))
    weekly = Weekly(SUNDAY, once.at)
    just_before = at(expected) - timedelta(seconds=1)
    for schedule in (once, weekly):
        assert next_occurrence(schedule, zone, just_before) == at(expected)
    # Strictly later, so it is not offered again in the second of two equal hours either.
    assert next_occurrence(once, zone, at(expected)) is None
    assert next_occurrence(weekly, zone, at(expected)) > at(expected) + timedelta(days=6)


@pytest.mark.parametrize("zone", [BERLIN, DENVER])
@pytest.mark.parametrize("local", [time(0, 0), time(1, 30), time(2, 30), time(23, 59)])
def test_a_daily_schedule_runs_once_on_every_day_of_two_years(zone, local):
    moment = datetime(2026, 1, 1, tzinfo=zone) - timedelta(seconds=1)
    days = []
    while (moment := next_occurrence(Weekly(DAILY, local), zone, moment)).astimezone(zone).year < 2028:
        days.append(moment.astimezone(zone).date())
    assert days == [date(2026, 1, 1) + timedelta(days=offset) for offset in range(730)]


def test_chosen_days_are_days_in_the_hubs_zone():
    """Monday 00:15 in Berlin is still Sunday in UTC."""
    schedule = Weekly(frozenset({0, 3}), time(0, 15))
    first = next_occurrence(schedule, BERLIN, at("2026-06-06T00:00Z"))
    second = next_occurrence(schedule, BERLIN, first)
    assert [first, second] == [at("2026-06-07T22:15Z"), at("2026-06-10T22:15Z")]


@pytest.mark.parametrize(
    "build",
    [
        lambda: Weekly(frozenset(), time(8)),
        lambda: Weekly(frozenset({7}), time(8)),
        lambda: Weekly(DAILY, time(8, 0, 1)),
        lambda: Once(date(2026, 5, 1), time(8, tzinfo=UTC)),
        lambda: trigger(trigger_id="Trig:A"),
        lambda: trigger(when="hourly"),
        lambda: Trigger("trig-a", "scene-a", "owner", "button", datetime(2026, 1, 1)),
    ],
)
def test_a_trigger_that_cannot_work_is_never_built(build):
    with pytest.raises(ValueError):
        build()


# ----------------------------------------------------------- buttons and events


async def test_the_same_event_during_its_run_waits_for_the_same_receipt(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger("event"))
    gate = hub.runner.gates["scene-a"] = asyncio.Event()
    first = asyncio.create_task(hub.scheduler.deliver("trig-a", "evt-1"))
    await until(lambda: len(hub.runner.keys) == 1)
    second = asyncio.create_task(hub.scheduler.deliver("trig-a", "evt-1"))
    await asyncio.sleep(0)
    assert not second.done()
    gate.set()
    assert (await first).receipt.run_id == "run-1"
    assert await second == await first
    assert hub.runner.sends == ["scene-a"]
    assert hub.states() == [("evt-1", "finished")]


async def test_a_repeated_event_gets_its_receipt_although_everything_changed_since(tmp_path):
    """The hub restarted, the scene can no longer run, and the button is gone. The answer is still the old receipt."""
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())
    first = await hub.scheduler.deliver("trig-a", "evt-1")
    later = Hub(tmp_path, "2026-05-05T10:00Z", trigger(scene_id="scene-b", saved="2026-05-05T00:00Z"))
    assert await later.scheduler.deliver("trig-a", "evt-1") == first
    later.triggers.clear()
    assert await later.scheduler.deliver("trig-a", "evt-1") == first
    assert first.receipt.steps[0] == StepRecord("step-1", "confirmed", "applied", "ok")
    assert later.runner.keys == []


async def test_one_event_can_start_two_triggers(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger("event"), trigger("event", "trig-b", "scene-b"))
    await hub.scheduler.deliver("trig-a", "evt-1")
    await hub.scheduler.deliver("trig-b", "evt-1")
    assert hub.runner.sends == ["scene-a", "scene-b"]
    assert hub.runner.keys == [
        ReceiptKey("install-a", "owner", "trig-a:event:evt-1"),
        ReceiptKey("install-a", "owner", "trig-b:event:evt-1"),
    ]


async def test_a_press_during_a_run_stays_refused_and_the_next_press_runs(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())
    gate = hub.runner.gates["scene-a"] = asyncio.Event()
    first = asyncio.create_task(hub.scheduler.deliver("trig-a", "evt-1"))
    await until(lambda: len(hub.runner.keys) == 1)
    refused = await hub.scheduler.deliver("trig-a", "evt-2")
    assert (refused.state, refused.outcome, refused.receipt) == ("refused", "policy_rejected", None)
    gate.set()
    await first
    assert await hub.scheduler.deliver("trig-a", "evt-2") == refused
    assert (await hub.scheduler.deliver("trig-a", "evt-3")).state == "finished"
    assert hub.runner.sends == ["scene-a", "scene-a"]
    assert hub.states() == [("evt-1", "finished"), ("evt-2", "refused"), ("evt-3", "finished")]


async def test_a_caller_that_hangs_up_does_not_stop_the_run_or_block_the_button(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())
    gate = hub.runner.gates["scene-a"] = asyncio.Event()
    caller = asyncio.create_task(hub.scheduler.deliver("trig-a", "evt-1"))
    await until(lambda: len(hub.runner.keys) == 1)
    caller.cancel()
    gate.set()
    await hub.scheduler.wait_for_runs()
    assert caller.cancelled()
    assert hub.states() == [("evt-1", "finished")]
    assert (await hub.scheduler.deliver("trig-a", "evt-2")).state == "finished"


async def test_a_refusal_of_the_runner_is_reported_and_recorded(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())

    def refuse(scene_id: str, key: ReceiptKey) -> None:
        raise SceneRefusedError("topology_conflict", "a cable changed", scene_id)

    hub.runner.check = refuse
    result = await hub.scheduler.deliver("trig-a", "evt-1")
    assert (result.state, result.outcome, result.detail) == ("refused", "topology_conflict", "a cable changed")
    assert hub.store.history() == (result,)


async def test_a_run_that_breaks_off_claims_nothing_and_leaks_nothing(tmp_path, caplog):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())

    def fail(scene_id: str, key: ReceiptKey) -> None:
        raise ConnectionError("http://admin:secret@192.0.2.7 refused")

    hub.runner.check = fail
    result = await hub.scheduler.deliver("trig-a", "evt-1")
    assert (result.state, result.outcome, result.receipt) == ("interrupted", None, None)
    assert "192.0.2.7" not in caplog.text + repr(hub.store.history())
    assert await hub.scheduler.deliver("trig-a", "evt-1") == result
    hub.runner.check = lambda scene_id, key: None
    assert (await hub.scheduler.deliver("trig-a", "evt-2")).state == "finished"


async def test_an_unfinished_receipt_is_not_recorded_as_finished(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger())
    hub.runner.leaves_open = True
    assert (await hub.scheduler.deliver("trig-a", "evt-1")).state == "interrupted"


@pytest.mark.parametrize(
    ("trigger_id", "event_id"),
    [
        ("trig-x", "evt-1"),
        ("trig-weekly", "evt-1"),
        ("\ud800", "evt-1"),
        ("trig-a", ""),
        ("trig-a", "\ud800"),
        ("trig-a", "e" * 201),
    ],
)
async def test_nothing_runs_without_a_button_and_a_usable_event_id(tmp_path, trigger_id, event_id):
    hub = Hub(tmp_path, "2026-05-04T10:00Z", trigger(), trigger(Weekly(DAILY, time(8)), "trig-weekly"))
    with pytest.raises(SceneRefusedError):
        await hub.scheduler.deliver(trigger_id, event_id)
    assert (hub.runner.keys, hub.states()) == ([], [])


# ------------------------------------------------------------------- schedules


async def test_a_schedule_claims_first_and_its_run_carries_the_occurrence_as_key(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00:10Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-04T05:00Z"))
    seen = []
    # Another connection sees only what is committed.
    hub.runner.check = lambda scene_id, key: seen.append(OccurrenceStore(hub.path).history()[0].state)
    await hub.tick()
    assert seen == ["claimed"]
    assert hub.runner.keys == [ReceiptKey("install-a", "owner", "trig-a:at:2026-05-04T06:00:00+00:00")]
    assert hub.states() == [("2026-05-04 06:00", "finished")]


async def test_after_weeks_without_power_the_misses_are_recorded_and_nothing_runs(tmp_path):
    hub = Hub(tmp_path, "2026-05-03T06:00Z", trigger(Weekly(SUNDAY, time(8)), saved="2026-05-01T00:00Z"))
    await hub.tick()
    await hub.tick("2026-05-20T12:00Z")
    await hub.tick("2026-05-20T12:01Z")
    await hub.tick("2026-05-24T06:00:30Z")
    assert hub.states() == [
        ("2026-05-03 06:00", "finished"),
        ("2026-05-10 06:00", "missed"),
        ("2026-05-17 06:00", "missed"),
        ("2026-05-24 06:00", "finished"),
    ]
    assert len(hub.runner.sends) == 2


async def test_a_long_scene_does_not_delay_another_and_refuses_its_own_next_time(tmp_path):
    hub = Hub(
        tmp_path,
        "2026-05-04T06:00Z",
        trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z"),
        trigger(Weekly(DAILY, time(8, 1)), "trig-b", "scene-b", saved="2026-05-04T00:00Z"),
    )
    gate = hub.runner.gates["scene-a"] = asyncio.Event()
    await hub.scheduler.tick()
    hub.clock.now += MINUTE
    await hub.scheduler.tick()
    await until(lambda: hub.runner.sends == ["scene-b"])
    hub.clock.now = at("2026-05-05T06:00Z")
    await hub.scheduler.tick()
    gate.set()
    await hub.scheduler.wait_for_runs()
    assert hub.runner.sends == ["scene-b", "scene-a"]
    assert hub.states("trig-a") == [("2026-05-04 06:00", "finished"), ("2026-05-05 06:00", "refused")]


async def test_a_clock_that_jumps_back_repeats_nothing(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-01T07:00Z"))
    await hub.tick()
    for again in ("2026-05-04T05:59:50Z", "2026-05-04T06:00Z", "2026-05-03T06:00Z", "2026-05-04T06:00:20Z"):
        await hub.tick(again)
    assert len(hub.runner.sends) == 1
    await hub.tick("2026-05-05T06:00Z")
    assert len(hub.runner.sends) == 2


async def test_the_record_is_limited_and_a_dropped_time_still_cannot_run_again(tmp_path):
    daily = trigger(Weekly(DAILY, time(8)), saved="2026-05-01T00:00Z")
    hub = Hub(tmp_path, "2026-05-01T06:00Z", daily, trigger(trigger_id="trig-b"), keep=3)
    for day in range(1, 8):
        await hub.tick(f"2026-05-0{day}T06:00Z")
        await hub.scheduler.deliver("trig-b", f"evt-{day}")
    assert hub.states("trig-a") == [(f"2026-05-0{day} 06:00", "finished") for day in (5, 6, 7)]
    assert hub.states("trig-b") == [(f"evt-{day}", "finished") for day in (5, 6, 7)]
    sent = len(hub.runner.sends)
    for day in range(1, 8):
        await hub.tick(f"2026-05-0{day}T06:00Z")
    assert len(hub.runner.sends) == sent


async def test_a_dropped_event_never_runs_again_whatever_its_trigger_does_by_then(tmp_path):
    hub = Hub(tmp_path, "2026-05-01T06:00Z", trigger(), keep=2)
    gate = hub.runner.gates["scene-a"] = asyncio.Event()
    first = asyncio.create_task(hub.scheduler.deliver("trig-a", "ran"))
    await until(lambda: len(hub.runner.keys) == 1)
    assert (await hub.scheduler.deliver("trig-a", "refused")).state == "refused"
    gate.set()
    await first
    for number in range(4):
        await hub.scheduler.deliver("trig-a", f"evt-{number}")
    sent = len(hub.runner.sends)
    later = Hub(tmp_path, "2031-05-01T06:00Z", replace(trigger(scene_id="scene-b"), principal_id="guest"), keep=2)
    for event_id in ("ran", "refused", "evt-0"):
        for one in (hub, later):
            answer = await one.scheduler.deliver("trig-a", event_id)
            assert (answer.state, answer.outcome) == ("refused", "idempotency_conflict")
    assert len(hub.runner.sends) == sent and later.runner.keys == []
    assert (await later.scheduler.deliver("trig-a", "new")).state == "finished"


async def test_a_clock_that_was_far_ahead_for_a_moment_does_not_stop_the_schedule(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z"))
    await hub.tick()
    await hub.tick("2031-01-01T12:00Z")
    await hub.tick("2026-05-05T06:00Z")
    assert len(hub.runner.sends) == 2


async def test_an_edited_or_deleted_trigger_never_runs_its_old_time(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00:30Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-01T00:00Z"))
    hub.triggers = [trigger(Weekly(DAILY, time(8)), scene_id="scene-b", saved="2026-05-04T06:00:20Z")]
    await hub.tick()
    hub.triggers = []
    await hub.tick("2026-05-05T06:00Z")
    assert (hub.runner.keys, hub.states()) == ([], [])
    hub.triggers = [trigger(Weekly(DAILY, time(9)), scene_id="scene-b", saved="2026-05-05T06:30Z")]
    await hub.tick("2026-05-05T07:00Z")
    assert hub.runner.sends == ["scene-b"]


class SlowStore(OccurrenceStore):
    """Something happens while the claim is being written."""

    meanwhile: Callable[[], None] = staticmethod(lambda: None)

    def add(self, occurrence: Occurrence, once: str | None = None) -> tuple[Occurrence, bool]:
        stored = super().add(occurrence, once)
        self.meanwhile()
        return stored


@pytest.mark.parametrize("change", ["edited", "deleted", "too late"])
async def test_a_change_during_the_claim_stops_the_run(tmp_path, change):
    schedule = trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z")
    hub = Hub(tmp_path, "2026-05-04T06:00:55Z", schedule)

    def meanwhile() -> None:
        if change == "too late":
            hub.clock.now += timedelta(seconds=10)
        else:
            hub.triggers = [trigger("button", saved="2026-05-04T06:00:55Z")] if change == "edited" else []

    hub.store = SlowStore(hub.path)
    hub.store.meanwhile = meanwhile
    hub.scheduler = hub.another_scheduler()
    await hub.tick()
    assert hub.runner.keys == []
    assert hub.states() == [("2026-05-04 06:00", "missed" if change == "too late" else "refused")]


# --------------------------------------------------- restarts and two schedulers


async def test_a_run_cut_off_by_a_restart_is_not_repeated_and_the_trigger_works_again(tmp_path):
    daily = trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z")
    hub = Hub(tmp_path, "2026-05-04T06:00Z", daily, trigger(trigger_id="trig-b", scene_id="scene-b"))
    hub.runner.gates = {"scene-a": asyncio.Event(), "scene-b": asyncio.Event()}
    await hub.scheduler.tick()
    press = asyncio.create_task(hub.scheduler.deliver("trig-b", "evt-1"))
    await until(lambda: len(hub.runner.keys) == 2)
    press.cancel()
    for task in tuple(hub.scheduler._tasks):  # the process ends here
        task.cancel()
    await hub.scheduler.wait_for_runs()

    after = Hub(tmp_path, "2026-05-04T06:00:40Z", *hub.triggers)
    after.store.recover()
    await after.tick()
    assert (await after.scheduler.deliver("trig-b", "evt-1")).state == "interrupted"
    assert after.runner.keys == []
    assert (await after.scheduler.deliver("trig-b", "evt-2")).state == "finished"
    await after.tick("2026-05-05T06:00Z")
    assert after.runner.sends == ["scene-b", "scene-a"]


async def test_a_look_that_is_cancelled_during_the_claim_still_runs_what_it_claimed(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z"))
    written, go_on = threading.Event(), threading.Event()
    hub.store = SlowStore(hub.path)
    hub.store.meanwhile = lambda: (written.set(), go_on.wait(20)) and None
    hub.scheduler = hub.another_scheduler()
    look = asyncio.create_task(hub.scheduler.tick())
    await asyncio.to_thread(written.wait, 20)
    look.cancel()
    await asyncio.wait({look})
    go_on.set()
    await hub.scheduler.wait_for_runs()
    assert look.cancelled() and hub.states() == [("2026-05-04 06:00", "finished")]
    await hub.tick("2026-05-05T06:00Z")
    assert hub.runner.sends == ["scene-a", "scene-a"]


async def test_two_schedulers_at_the_same_moment_run_everything_once(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(trigger_id="trig-b", scene_id="scene-b"))
    hub.triggers += [trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z")]
    other = hub.another_scheduler(store=OccurrenceStore(hub.path))
    results = await asyncio.gather(
        hub.scheduler.tick(),
        other.tick(),
        hub.scheduler.deliver("trig-b", "evt-1"),
        other.deliver("trig-b", "evt-1"),
    )
    await hub.scheduler.wait_for_runs()
    await other.wait_for_runs()
    assert len(results[0]) + len(results[1]) == 1
    assert sorted(hub.runner.sends) == ["scene-a", "scene-b"]


CLAIM_IN_ANOTHER_PROCESS = """
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from hub.persistence.occurrences import Occurrence, OccurrenceStore
store = OccurrenceStore(Path(sys.argv[1]))
print("ready", flush=True)
sys.stdin.readline()
start = datetime(2026, 5, 4, tzinfo=UTC)
for i in range(40):
    claim = Occurrence(f"trig-{i}", "scene-a", "claimed", start, due_at=start)
    if store.add(claim)[1]:
        print(i, flush=True)
"""


def test_two_processes_never_claim_the_same_occurrence(tmp_path):
    source = str(Path(__file__).parents[1] / "src")
    processes = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", CLAIM_IN_ANOTHER_PROCESS, str(tmp_path / "occurrences.db")],
            env={**os.environ, "PYTHONPATH": source},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        assert [process.stdout.readline() for process in processes] == ["ready\n", "ready\n"]
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        claimed = [int(line) for process in processes for line in process.communicate(timeout=60)[0].split()]
    finally:
        for process in processes:
            process.kill()
            process.wait()
    assert [process.returncode for process in processes] == [0, 0]
    assert sorted(claimed) == list(range(40))


# ------------------------------------------------------------- a failing record


async def test_without_a_record_nothing_runs(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(trigger_id="trig-b"))
    hub.triggers += [trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z")]
    healthy = hub.path.read_bytes()
    hub.path.write_bytes(b"not a database" * 100)
    with pytest.raises(OccurrenceStoreError):
        await hub.scheduler.deliver("trig-b", "evt-1")
    with pytest.raises(OccurrenceStoreError):
        await hub.scheduler.tick()
    assert hub.runner.keys == []
    # Nothing was claimed, so the same press and the same time may still run.
    hub.path.write_bytes(healthy)
    await hub.scheduler.deliver("trig-b", "evt-1")
    await hub.tick("2026-05-04T06:00:30Z")
    assert len(hub.runner.sends) == 2


async def test_a_run_whose_end_cannot_be_recorded_still_answers_with_its_receipt(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger())
    hub.runner.check = lambda scene_id, key: hub.path.write_bytes(b"not a database" * 100) and None
    result = await hub.scheduler.deliver("trig-a", "evt-1")
    assert (result.state, result.receipt.run_id) == ("finished", "run-1")


@pytest.mark.parametrize("next_one", ["event", "schedule"])
async def test_an_end_that_could_not_be_recorded_is_recorded_before_the_next_run(tmp_path, monkeypatch, next_one):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger("event"))
    if next_one == "schedule":
        hub.triggers = [trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z")]

    def locked(occurrence: Occurrence) -> None:
        raise OccurrenceStoreError("locked")

    async def another(event_id: str, now: str) -> None:
        await (hub.tick(now) if next_one == "schedule" else hub.scheduler.deliver("trig-a", event_id))

    with monkeypatch.context() as broken:
        broken.setattr(hub.store, "finish", locked)
        await another("evt-1", "2026-05-04T06:00Z")
        assert [state for _, state in hub.states()] == ["claimed"]
        with pytest.raises(OccurrenceStoreError):  # still broken, so nothing new begins
            await another("evt-2", "2026-05-05T06:00Z")
    await another("evt-2", "2026-05-05T06:00Z")
    assert [state for _, state in hub.states()] == ["finished", "finished"]
    assert hub.store.history()[1].receipt.run_id == "run-1"
    assert hub.runner.sends == ["scene-a", "scene-a"]


async def test_a_new_time_zone_counts_at_once(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T05:00Z", trigger(Weekly(DAILY, time(8)), saved="2026-05-04T00:00Z"))
    await hub.tick()
    hub.zone = DENVER
    await hub.tick("2026-05-04T06:00Z")  # 08:00 in Berlin
    assert hub.runner.sends == []
    await hub.tick("2026-05-04T14:00Z")  # 08:00 in Denver
    assert hub.runner.sends == ["scene-a"]


@pytest.mark.parametrize("missed", [False, True])
async def test_a_single_time_never_comes_again_in_another_time_zone(tmp_path, missed):
    single = trigger(Once(date(2026, 5, 4), time(8)), saved="2026-05-04T00:00Z")
    daily = trigger(Weekly(DAILY, time(8)), trigger_id="trig-b", scene_id="scene-b", saved="2026-05-04T00:00Z")
    hub = Hub(tmp_path, "2026-05-04T06:10Z" if missed else "2026-05-04T06:00Z", single, keep=1)
    await hub.tick()
    hub.triggers.append(daily)
    hub.zone = DENVER
    hub.scheduler = hub.another_scheduler(store=OccurrenceStore(hub.path))
    await hub.tick("2026-05-04T14:00Z")
    assert hub.runner.sends == ([] if missed else ["scene-a"]) + ["scene-b"]
    hub.triggers = [trigger(Once(date(2026, 5, 5), time(8)), saved="2026-05-04T15:00Z")]
    await hub.tick("2026-05-05T14:00Z")
    assert hub.runner.sends[-1] == "scene-a"


@pytest.mark.parametrize("when", [Once(date(2026, 5, 4), time(8)), Weekly(DAILY, time(8))])
async def test_a_new_time_zone_during_the_claim_stops_the_run_but_not_the_right_time(tmp_path, when):
    hub = Hub(tmp_path, "2026-05-04T06:00Z", trigger(when, saved="2026-05-04T00:00Z"))
    hub.store = SlowStore(hub.path)
    hub.store.meanwhile = lambda: setattr(hub, "zone", DENVER)
    hub.scheduler = hub.another_scheduler()
    await hub.tick()
    assert (hub.runner.keys, hub.states()) == ([], [("2026-05-04 06:00", "refused")])
    await hub.tick("2026-05-04T14:00Z")
    assert hub.runner.sends == ["scene-a"]


# ---------------------------------------------------------------- the main loop


class Night:
    """A sleep that moves the clock, and ends the loop at ``end``."""

    def __init__(self, hub: Hub, end: str) -> None:
        self.hub, self.end = hub, at(end)
        self.pauses: list[float] = []
        self.meanwhile: Callable[[], None] = lambda: None

    async def __call__(self, seconds: float) -> None:
        self.pauses.append(seconds)
        await self.hub.scheduler.wait_for_runs()
        self.hub.clock.now += timedelta(seconds=seconds)
        self.meanwhile()
        if self.hub.clock.now > self.end:
            raise asyncio.CancelledError


async def _serve(hub: Hub, night: Night) -> None:
    hub.scheduler = hub.another_scheduler(sleep=night)
    with pytest.raises(asyncio.CancelledError):
        await hub.scheduler.serve()


async def test_the_loop_starts_on_the_minute_through_a_clock_change(tmp_path):
    hub = Hub(
        tmp_path,
        "2026-10-24T23:50:07Z",
        trigger(Weekly(DAILY, time(2, 30)), saved="2026-10-24T12:00Z"),
        trigger(Weekly(DAILY, time(3, 0)), "trig-b", "scene-b", saved="2026-10-24T12:00Z"),
    )
    started = []
    hub.runner.check = lambda scene_id, key: started.append((scene_id, hub.clock.now))
    night = Night(hub, "2026-10-25T02:10Z")
    await _serve(hub, night)
    assert started == [("scene-a", at("2026-10-25T00:30Z")), ("scene-b", at("2026-10-25T02:00Z"))]
    assert max(night.pauses) <= 30


async def test_the_loop_notices_a_new_trigger_and_survives_a_failure(tmp_path):
    hub = Hub(tmp_path, "2026-05-04T05:58Z")
    healthy = hub.path.read_bytes()
    night = Night(hub, "2026-05-04T06:03Z")

    def meanwhile() -> None:
        if hub.clock.now == at("2026-05-04T05:59Z"):
            hub.triggers.append(trigger(Weekly(DAILY, time(8)), saved="2026-05-04T05:59Z"))
            hub.path.write_bytes(b"not a database" * 100)
        elif hub.clock.now == at("2026-05-04T06:00:30Z"):
            hub.path.write_bytes(healthy)

    night.meanwhile = meanwhile
    await _serve(hub, night)
    assert hub.states() == [("2026-05-04 06:00", "finished")]
    assert hub.runner.sends == ["scene-a"]
