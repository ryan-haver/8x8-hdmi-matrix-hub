"""Buttons, external events and schedules: when a saved scene runs, and that it runs once.

This decides only when. The ``SceneRunner`` plans, checks the permission of the
trigger's principal at that moment, and sends. Every run is claimed in the
``OccurrenceStore`` first, and without a claim nothing runs.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``, section "Triggers".
Nothing in the running hub uses this yet.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Literal, TypeVar

from hub.persistence.multi_matrix_registry import is_identifier
from hub.persistence.occurrences import Occurrence, OccurrenceStore, OccurrenceStoreError

from .scene_types import ReceiptKey, SceneRefusedError, SceneRunner

_LOG = logging.getLogger(__name__)
T = TypeVar("T")

#: A run that is later than this is recorded as missed.
LATEST_START = timedelta(seconds=60)
#: The scheduler looks at least this often, because triggers and the clock can change while it sleeps.
POLL_SECONDS = 30.0
#: How many missed times of one trigger are recorded at once after a long time off, the latest ones.
MISSED_AT_ONCE = 50


@dataclass(frozen=True)
class Once:
    """One local date and time, in the hub's time zone."""

    day: date
    at: time

    def __post_init__(self) -> None:
        _check_local_time(self.at)

    def in_utc(self, zone: tzinfo) -> datetime:
        return _in_utc(self.day, self.at, zone)

    @property
    def local_time(self) -> str:
        """What tells one single run from another. It stays the same in another time zone."""
        return datetime.combine(self.day, self.at).isoformat(timespec="minutes")


@dataclass(frozen=True)
class Weekly:
    """Chosen days at one local time. Monday is 0, as in ``date.weekday``."""

    days: frozenset[int]
    at: time

    def __post_init__(self) -> None:
        _check_local_time(self.at)
        if not self.days or not self.days <= set(range(7)):
            raise ValueError("a weekly schedule names days from 0 (Monday) to 6 (Sunday)")


def _check_local_time(at: time) -> None:
    if at.tzinfo is not None or at.fold or at.second or at.microsecond:
        raise ValueError("a schedule has a local time in whole minutes")


@dataclass(frozen=True)
class Trigger:
    """What starts a scene, and for whom."""

    trigger_id: str
    scene_id: str
    principal_id: str
    when: Literal["button", "event"] | Once | Weekly
    #: When this version was saved. Its schedule begins after it, so an edit never runs an older time.
    saved_at: datetime

    def __post_init__(self) -> None:
        if not is_identifier(self.trigger_id):
            raise ValueError("a trigger ID has 1 to 64 lowercase letters, digits, hyphens or underscores")
        if not isinstance(self.when, Once | Weekly) and self.when not in ("button", "event"):
            raise ValueError("a trigger is a button, an event or a schedule")
        if self.saved_at.utcoffset() is None:
            raise ValueError("saved_at needs a time zone")


# ------------------------------------------------------------- local times


def next_occurrence(when: Once | Weekly, zone: tzinfo, after: datetime) -> datetime | None:
    """The first scheduled time later than ``after``, in UTC, or None when there is none left."""
    if isinstance(when, Once):
        # Keep an out-of-range legacy entry editable without blocking other schedules.
        try:
            moment = when.in_utc(zone)
        except OverflowError:
            return None
        return moment if moment > after else None
    yesterday = after.astimezone(zone).date() - timedelta(days=1)
    for offset in range(10):  # the same weekday comes back within these days
        day = yesterday + timedelta(days=offset)
        if day.weekday() in when.days:
            moment = _in_utc(day, when.at, zone)
            if moment > after:
                return moment
    return None


def _in_utc(day: date, at: time, zone: tzinfo) -> datetime:
    """The first moment with this local time, or the first valid minute after it if the clock skips it."""
    local = datetime.combine(day, at, tzinfo=zone)  # fold=0 is the first of two equal local times
    while True:
        moment = local.astimezone(UTC)
        if moment.astimezone(zone).replace(tzinfo=None, fold=0) == local.replace(tzinfo=None):
            return moment
        local += timedelta(minutes=1)


def _times_between(when: Once | Weekly, zone: tzinfo, after: datetime, until: datetime) -> Iterator[datetime]:
    moment = next_occurrence(when, zone, after)
    while moment and moment <= until:
        yield moment
        moment = next_occurrence(when, zone, moment)


# --------------------------------------------------------------- scheduler


class TriggerScheduler:
    """Runs scenes for buttons, events and schedules.

    ``triggers`` and ``zone`` return what is saved now, and are asked again every time. Call
    ``OccurrenceStore.recover`` once before the first use.
    """

    def __init__(
        self,
        installation_id: str,
        zone: Callable[[], tzinfo],
        triggers: Callable[[], Iterable[Trigger]],
        runner: SceneRunner,
        store: OccurrenceStore,
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._installation_id = installation_id
        self._zone = zone
        self._triggers = triggers
        self._runner = runner
        self._store = store
        self._now = now
        self._sleep = sleep
        self._tasks: set[asyncio.Task[Any]] = set()
        #: Runs that are over, but whose end the store did not take. Until it does, it takes them for running.
        self._unrecorded: dict[tuple[str, str], Occurrence] = {}
        self._deliveries: dict[tuple[str, str], asyncio.Task[Occurrence]] = {}

    async def deliver(
        self, trigger_id: str, event_id: str, pressed_by: str | None = None, expected_digest: str | None = None
    ) -> Occurrence:
        """Run the scene of a button or event, and return how it ended.

        The same event ID again waits for that run, or returns its record. A caller that goes away does not stop
        the run. The scene acts for the owner of the trigger, but not on devices that ``pressed_by`` may not use, and
        with ``expected_digest`` only as in that preview. ``OccurrenceStoreError`` means that nothing was claimed and nothing ran.
        """
        delivery = (trigger_id, event_id)
        task = self._deliveries.get(delivery)
        if task is None:
            task = self._start(self._deliver(trigger_id, event_id, pressed_by, expected_digest))
            self._deliveries[delivery] = task
            task.add_done_callback(lambda _: self._deliveries.pop(delivery))
        return await asyncio.shield(task)

    async def tick(self) -> tuple[Occurrence, ...]:
        """Claim and start what is due now, note what was missed, and return both. Runs go on by themselves."""
        await self._record_ends()
        now = self._now()
        zone = self._zone()
        recorded = []
        for trigger in tuple(self._triggers()):
            if not isinstance(trigger.when, Once | Weekly):
                continue
            latest = await asyncio.to_thread(self._store.latest_due, trigger.trigger_id, now)
            after = max(trigger.saved_at, latest) if latest else trigger.saved_at
            for due_at in deque(_times_between(trigger.when, zone, after, now), maxlen=MISSED_AT_ONCE):
                occurrence = Occurrence(
                    trigger_id=trigger.trigger_id,
                    scene_id=trigger.scene_id,
                    state="missed" if now - due_at > LATEST_START else "claimed",
                    recorded_at=now,
                    due_at=due_at,
                )
                # On its own, so that a claim gets its run even when this look is cancelled meanwhile.
                occurrence, new = await asyncio.shield(self._start(self._claim(trigger, occurrence)))
                if new:
                    recorded.append(occurrence)
        return tuple(recorded)

    async def _claim(self, trigger: Trigger, occurrence: Occurrence) -> tuple[Occurrence, bool]:
        once = trigger.when.local_time if isinstance(trigger.when, Once) else None
        occurrence, new = await asyncio.to_thread(self._store.add, occurrence, once)
        if new and occurrence.state == "claimed":
            self._start(self._run(trigger, occurrence))
        return occurrence, new

    async def serve(self) -> None:
        """Watch the schedules until it is cancelled. A failure is logged and the next look tries again."""
        while True:
            pause = POLL_SECONDS
            now = self._now()
            try:
                await self.tick()
                for trigger in self._triggers():
                    if isinstance(trigger.when, Once | Weekly):
                        due_at = next_occurrence(trigger.when, self._zone(), now)
                        if due_at:
                            pause = min(pause, max(0.0, (due_at - self._now()).total_seconds()))
            except Exception as error:
                _LOG.error("The schedules could not be checked: %s", type(error).__name__)
            await self._sleep(pause)

    async def wait_for_runs(self) -> None:
        """Return when every run that has started is over."""
        while self._tasks:
            await asyncio.wait(self._tasks)

    def _start(self, work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _deliver(
        self, trigger_id: str, event_id: str, pressed_by: str | None, expected_digest: str | None
    ) -> Occurrence:
        if not is_identifier(trigger_id) or not 1 <= len(event_id) <= 200 or not event_id.isprintable():
            raise SceneRefusedError("policy_rejected", "not a valid trigger ID and event ID")
        await self._record_ends()
        trigger = next((trigger for trigger in self._triggers() if trigger.trigger_id == trigger_id), None)
        if trigger is None or isinstance(trigger.when, Once | Weekly):
            known = await asyncio.to_thread(self._store.event, trigger_id, event_id)
            if known:
                return known
            raise SceneRefusedError("policy_rejected", "no such button or event", trigger_id)
        occurrence, new = await asyncio.to_thread(
            self._store.add,
            Occurrence(
                trigger_id=trigger_id,
                scene_id=trigger.scene_id,
                state="claimed",
                recorded_at=self._now(),
                event_id=event_id,
            ),
        )
        if new and occurrence.state == "claimed":
            return await self._run(trigger, occurrence, pressed_by, expected_digest)
        return occurrence

    async def _run(
        self, trigger: Trigger, claimed: Occurrence, pressed_by: str | None = None, expected_digest: str | None = None
    ) -> Occurrence:
        """Run a claimed occurrence and record its end. If the hub stops meanwhile, the claim stays."""
        ended = await self._outcome_of(trigger, claimed, pressed_by, expected_digest)
        try:
            await asyncio.to_thread(self._store.finish, ended)
        except OccurrenceStoreError as error:  # the run is over all the same, so its caller gets the receipt
            self._unrecorded[ended.trigger_id, ended.source] = ended
            _LOG.error("The end of a run of trigger %s was not recorded: %s", trigger.trigger_id, error)
        return ended

    async def _record_ends(self) -> None:
        """Before the next claim: write the ends that could not be written. Nothing runs again."""
        for key, ended in tuple(self._unrecorded.items()):
            await asyncio.to_thread(self._store.finish, ended)
            self._unrecorded.pop(key, None)

    async def _outcome_of(
        self, trigger: Trigger, claimed: Occurrence, pressed_by: str | None, expected_digest: str | None
    ) -> Occurrence:
        try:
            # The claim took time: the trigger may have been edited since, or it may be too late by now.
            if trigger not in self._triggers():
                raise SceneRefusedError("policy_rejected", "the trigger was changed or deleted", trigger.trigger_id)
            if claimed.due_at and isinstance(trigger.when, Once | Weekly):
                just_before = claimed.due_at - timedelta(seconds=1)
                if next_occurrence(trigger.when, self._zone(), just_before) != claimed.due_at:
                    raise SceneRefusedError("policy_rejected", "the time zone was changed", trigger.trigger_id)
            if claimed.due_at and self._now() - claimed.due_at > LATEST_START:
                return replace(claimed, state="missed")
            key = ReceiptKey(self._installation_id, trigger.principal_id, claimed.idempotency_key)
            receipt = await self._runner.run(
                trigger.scene_id, key, pressed_by=pressed_by, expected_digest=expected_digest
            )
        except SceneRefusedError as refusal:
            return replace(claimed, state="refused", outcome=refusal.outcome, detail=refusal.detail)
        except Exception as error:
            _LOG.error("A run of trigger %s broke off: %s", trigger.trigger_id, type(error).__name__)
            return replace(claimed, state="interrupted", detail=f"the run broke off: {type(error).__name__}")
        return replace(claimed, state="finished" if receipt.finished else "interrupted", receipt=receipt)
