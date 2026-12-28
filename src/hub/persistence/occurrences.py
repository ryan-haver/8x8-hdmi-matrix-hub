"""The durable record of what buttons, events and schedules have started.

A row is written before its run starts, so nothing runs twice: not with two
schedulers, not after a crash and not when the clock jumps backwards. SQLite
decides between processes; ``_file_io`` replaces whole files and cannot.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``, section "Triggers".
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from hub.domain.scene_types import Outcome, Receipt, ReceiptKey, StepRecord

#: "claimed" is a run that has not finished. "refused" sent nothing. "missed" was too late to run.
#: "interrupted" was claimed, but nobody saw it finish; the journal knows what was sent.
OccurrenceState = Literal["claimed", "finished", "refused", "missed", "interrupted"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS occurrences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id TEXT NOT NULL,
    source TEXT NOT NULL,
    scene_id TEXT NOT NULL,
    state TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    event_id TEXT,
    due_at TEXT,
    outcome TEXT,
    detail TEXT NOT NULL,
    receipt TEXT,
    UNIQUE (trigger_id, source)
);
CREATE TABLE IF NOT EXISTS forgotten (trigger_id TEXT PRIMARY KEY, through TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS forgotten_events (
    trigger_id TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY (trigger_id, event_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS used_once (
    trigger_id TEXT NOT NULL, local_time TEXT NOT NULL, due_at TEXT NOT NULL, PRIMARY KEY (trigger_id, local_time)
) WITHOUT ROWID;
"""
_COLUMNS = "trigger_id, scene_id, state, recorded_at, event_id, due_at, outcome, detail, receipt"
_TABLES = tuple(statement.strip().replace(" IF NOT EXISTS", "") for statement in _SCHEMA.split(";") if statement.strip())


class OccurrenceStoreError(Exception):
    """The record could not be read or written, so nothing may run."""


@dataclass(frozen=True)
class Occurrence:
    """One press or event (``event_id``), or one scheduled time (``due_at``), of one trigger."""

    trigger_id: str
    scene_id: str
    state: OccurrenceState
    recorded_at: datetime
    event_id: str | None = None
    due_at: datetime | None = None
    outcome: Outcome | None = None
    detail: str = ""
    receipt: Receipt | None = None

    def __post_init__(self) -> None:
        if (self.event_id is None) == (self.due_at is None):
            raise ValueError("an occurrence has an event ID or a scheduled time")

    @property
    def source(self) -> str:
        """What tells this occurrence from the others of its trigger."""
        return f"at:{_text(self.due_at)}" if self.due_at else f"event:{self.event_id}"

    @property
    def idempotency_key(self) -> str:
        """Names the trigger too, because one event may start several triggers."""
        # A trigger can itself be named "api". Keep its events distinct from direct API runs
        # without renaming any other existing journal keys.
        prefix = "trigger:api" if self.trigger_id == "api" else self.trigger_id
        return f"{prefix}:{self.source}"


class OccurrenceStore:
    """Occurrences in one SQLite file. Every method blocks for a moment, so call it from a thread.

    ``keep`` limits the scheduled times and, separately, the events kept per trigger, so a busy trigger
    cannot push out the history of another. Unfinished runs are always kept, and so are the IDs of dropped
    events, without a time limit: an old event never runs again, whatever its trigger does by then.
    """

    def __init__(self, path: Path, keep: int = 200, *, allow_create: bool = True) -> None:
        if keep < 1:
            raise ValueError("keep at least one occurrence")
        self._path = path.absolute()
        self._keep = keep
        if allow_create and not self._path.exists():
            self._create()
        with self._transaction() as db:
            tables = tuple(sql for (sql,) in db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            ))
            if tables != _TABLES or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise OccurrenceStoreError(f"{path.name} is damaged or not an occurrence store")

    def _create(self) -> None:
        """Only publish a complete store. A second scheduler may have created it first."""
        path = self._path
        draft = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            if any(path.with_name(path.name + suffix).exists() for suffix in ("-journal", "-wal")):
                raise OccurrenceStoreError(f"{path.name} is missing but its journal remains")
            with closing(sqlite3.connect(draft, isolation_level=None)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for table in _TABLES:
                    db.execute(table)
            with suppress(FileExistsError):
                os.link(draft, path)
        except (sqlite3.Error, OSError) as error:
            raise OccurrenceStoreError(f"cannot create {path.name}") from error
        finally:
            with suppress(OSError):
                draft.unlink(missing_ok=True)

    def add(self, occurrence: Occurrence, once: str | None = None) -> tuple[Occurrence, bool]:
        """Record a new occurrence and return it as stored, or the known one and False.

        A claim is stored as refused while another run of the same trigger is unfinished. False also comes back
        for a scheduled time so old that its record may have been dropped, and for a dropped event, as refused.

        ``once`` is the local time of a schedule that runs only once. It is used up unless the run is refused,
        also when another time zone gives it another ``due_at``, and without a time limit.
        """
        with self._transaction() as db:
            known = _find(db, occurrence.trigger_id, occurrence.source)
            if known:
                return known, False
            if occurrence.due_at:
                mark = db.execute("SELECT through FROM forgotten WHERE trigger_id = ?", (occurrence.trigger_id,))
                through = mark.fetchone()
                if through and _text(occurrence.due_at) <= through[0]:
                    return occurrence, False
                if once and (occurrence.trigger_id, once) in _used_once(db):
                    return occurrence, False
            elif db.execute(
                "SELECT 1 FROM forgotten_events WHERE trigger_id = ? AND event_id = ?",
                (occurrence.trigger_id, occurrence.event_id),
            ).fetchone():
                return replace(
                    occurrence,
                    state="refused",
                    outcome="idempotency_conflict",
                    detail="this event was handled before, and its record is no longer kept",
                ), False
            if occurrence.state == "claimed" and _is_running(db, occurrence.trigger_id):
                occurrence = replace(
                    occurrence,
                    state="refused",
                    outcome="policy_rejected",
                    detail="the previous run of this trigger is not finished",
                )
            db.execute(
                f"INSERT INTO occurrences (source, {_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    occurrence.source,
                    occurrence.trigger_id,
                    occurrence.scene_id,
                    occurrence.state,
                    occurrence.recorded_at.isoformat(),
                    occurrence.event_id,
                    _text(occurrence.due_at) if occurrence.due_at else None,
                    occurrence.outcome,
                    occurrence.detail,
                    None,
                ),
            )
            if once and occurrence.due_at and occurrence.state != "refused":
                db.execute("INSERT INTO used_once VALUES (?, ?, ?)",
                           (occurrence.trigger_id, once, _text(occurrence.due_at)))
            self._drop_oldest(db, occurrence.trigger_id)
            return occurrence, True

    def finish(self, occurrence: Occurrence) -> None:
        """Record how a claimed occurrence ended."""
        with self._transaction() as db:
            db.execute(
                "UPDATE occurrences SET state = ?, outcome = ?, detail = ?, receipt = ?"
                " WHERE trigger_id = ? AND source = ? AND state = 'claimed'",
                (
                    occurrence.state,
                    occurrence.outcome,
                    occurrence.detail,
                    json.dumps(asdict(occurrence.receipt)) if occurrence.receipt else None,
                    occurrence.trigger_id,
                    occurrence.source,
                ),
            )
            if occurrence.due_at and occurrence.state == "refused":
                db.execute("DELETE FROM used_once WHERE trigger_id = ? AND due_at = ?",
                           (occurrence.trigger_id, _text(occurrence.due_at)))
            self._drop_oldest(db, occurrence.trigger_id)

    def recover(self) -> None:
        """Give up claims that a restart cut off. Call it once at the start, never while a run is going."""
        with self._transaction() as db:
            db.execute(
                "UPDATE occurrences SET state = 'interrupted', detail = 'the hub stopped before the run finished'"
                " WHERE state = 'claimed'"
            )

    def event(self, trigger_id: str, event_id: str) -> Occurrence | None:
        with self._transaction() as db:
            return _find(db, trigger_id, f"event:{event_id}")

    def used_once(self) -> frozenset[tuple[str, str]]:
        """Trigger ID and local time of every schedule that ran its only time, or missed it."""
        with self._transaction() as db:
            return _used_once(db)

    def latest_due(self, trigger_id: str, now: datetime) -> datetime | None:
        """The last scheduled time up to now that is on record."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT max(due_at) FROM occurrences WHERE trigger_id = ? AND due_at <= ?", (trigger_id, _text(now))
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row[0] else None

    def history(self, trigger_id: str | None = None) -> tuple[Occurrence, ...]:
        """What is on record, the newest entry first."""
        with self._transaction() as db:
            rows = db.execute(
                f"SELECT {_COLUMNS} FROM occurrences WHERE trigger_id = coalesce(?, trigger_id) ORDER BY id DESC",
                (trigger_id,),
            ).fetchall()
        return tuple(_occurrence(row) for row in rows)

    def _drop_oldest(self, db: sqlite3.Connection, trigger_id: str) -> None:
        """Keep the limit. The newest dropped time and every dropped event are remembered, so none can repeat."""
        old_times = db.execute(
            "SELECT id, due_at FROM occurrences WHERE trigger_id = ? AND due_at IS NOT NULL AND state != 'claimed'"
            " ORDER BY due_at DESC LIMIT -1 OFFSET ?",
            (trigger_id, self._keep),
        ).fetchall()
        old_events = db.execute(
            "SELECT id, event_id FROM occurrences WHERE trigger_id = ? AND due_at IS NULL AND state != 'claimed'"
            " ORDER BY id DESC LIMIT -1 OFFSET ?",
            (trigger_id, self._keep),
        ).fetchall()
        if old_times:
            db.execute(
                "INSERT INTO forgotten VALUES (?, ?)"
                " ON CONFLICT (trigger_id) DO UPDATE SET through = max(through, excluded.through)",
                (trigger_id, old_times[0][1]),
            )
        db.executemany("INSERT INTO forgotten_events VALUES (?, ?)", [(trigger_id, row[1]) for row in old_events])
        db.executemany("DELETE FROM occurrences WHERE id = ?", [(row[0],) for row in old_times + old_events])

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One writer at a time, across processes. It returns only once the change would survive a power cut."""
        try:
            # Never let a history read or a scheduler tick replace a lost database.
            uri = f"{self._path.as_uri()}?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)) as db:
                # FULL, the default, does not sync the directory: a power cut could bring back the state before.
                db.execute("PRAGMA synchronous = EXTRA")
                db.execute("BEGIN IMMEDIATE")
                with db:
                    yield db
        except (sqlite3.Error, OSError) as error:
            raise OccurrenceStoreError(f"the occurrences are not available: {type(error).__name__}") from error


def _text(moment: datetime) -> str:
    """UTC in one fixed form, so that the order of the texts is the order of the times."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _used_once(db: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    return frozenset(db.execute("SELECT trigger_id, local_time FROM used_once"))


def _is_running(db: sqlite3.Connection, trigger_id: str) -> bool:
    row = db.execute("SELECT 1 FROM occurrences WHERE trigger_id = ? AND state = 'claimed'", (trigger_id,)).fetchone()
    return row is not None


def _find(db: sqlite3.Connection, trigger_id: str, source: str) -> Occurrence | None:
    row = db.execute(
        f"SELECT {_COLUMNS} FROM occurrences WHERE trigger_id = ? AND source = ?", (trigger_id, source)
    ).fetchone()
    return _occurrence(row) if row else None


def _occurrence(row: tuple) -> Occurrence:
    trigger_id, scene_id, state, recorded_at, event_id, due_at, outcome, detail, receipt = row
    return Occurrence(
        trigger_id=trigger_id,
        scene_id=scene_id,
        state=state,
        recorded_at=datetime.fromisoformat(recorded_at),
        event_id=event_id,
        due_at=datetime.fromisoformat(due_at) if due_at else None,
        outcome=outcome,
        detail=detail,
        receipt=_receipt(json.loads(receipt)) if receipt else None,
    )


def _receipt(fields: dict) -> Receipt:
    steps = tuple(StepRecord(**step) for step in fields["steps"])
    return Receipt(**{**fields, "key": ReceiptKey(**fields["key"]), "steps": steps})
