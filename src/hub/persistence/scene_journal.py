"""Durable receipts, intents and fences of scene runs (3B). It never sends anything.

The store is one SQLite file. Accepting a key, or ending a step together with its
fence, is a read, a check and several writes that must land together, also for two
processes; SQLite gives that, while ``atomic_write_json`` locks only the write and
would rewrite every receipt for every step. SQLite also undoes a half-written change
when the file is next opened.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from ..domain.scene_types import (
    STATE_OF_OUTCOME,
    Fence,
    Outcome,
    PortRef,
    Receipt,
    ReceiptKey,
    RequestBasis,
    SceneJournal,
    ScenePlan,
    SceneRefusedError,
    StepRecord,
    StepState,
)

_T = TypeVar("_T")

STORE_VERSION = 1
#: Finished receipts without a fence that are kept. The oldest runs beyond this are dropped.
KEPT_RECEIPTS = 1000
#: How long the key of a dropped receipt stays refused, counted from the drop.
DROPPED_KEY_REFUSED_FOR = timedelta(days=90)

#: Marks the file as ours in the SQLite header, so that another database is never taken for a journal.
_APPLICATION_ID = 0x53434A4E
_BUSY_SECONDS = 10.0
_TABLES = (
    """CREATE TABLE runs (
        seq INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE,
        installation_id TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        basis_digest TEXT NOT NULL,
        scene_id TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
        UNIQUE (installation_id, principal_id, idempotency_key)
    ) STRICT""",
    """CREATE TABLE steps (
        run_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        step_id TEXT NOT NULL,
        planned TEXT NOT NULL,
        device_id TEXT,
        port_id TEXT,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN
            ('pending', 'attempting', 'confirmed', 'failed', 'skipped', 'cancelled', 'unknown')),
        claimed INTEGER NOT NULL DEFAULT 0 CHECK (claimed IN (0, 1)),
        outcome TEXT,
        detail TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (run_id, step_id)
    ) STRICT""",
    """CREATE TABLE fences (
        run_id TEXT NOT NULL,
        step_id TEXT NOT NULL,
        device_id TEXT NOT NULL,
        port_id TEXT NOT NULL,
        released_by TEXT,
        release_reason TEXT,
        released_at INTEGER,
        PRIMARY KEY (run_id, step_id)
    ) STRICT""",
    """CREATE TABLE dropped_keys (
        installation_id TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        dropped_at INTEGER NOT NULL,
        PRIMARY KEY (installation_id, principal_id, idempotency_key)
    ) STRICT""",
)

#: How a step may end, by its state and whether it sends. A send needs an intent before it can be
#: confirmed or unknown, and once begun it can no longer be cancelled. A wait has nothing to prove.
_ENDINGS: dict[tuple[str, bool], frozenset[StepState]] = {
    ("pending", True): frozenset({"failed", "skipped", "cancelled"}),
    ("attempting", True): frozenset({"confirmed", "failed", "skipped", "unknown"}),
    ("pending", False): frozenset({"confirmed", "failed", "skipped", "cancelled"}),
    ("attempting", False): frozenset({"confirmed", "failed", "skipped", "cancelled", "unknown"}),
}


class SceneJournalError(Exception):
    """The store cannot be used, or the change is not allowed. The caller must not send."""


class FileSceneJournal(SceneJournal):
    """A scene journal in one file. Create it with :meth:`open`, which checks the store first."""

    def __init__(self, path: Path, now: Callable[[], datetime]) -> None:
        self._path = path
        self._now = now
        # One worker keeps the caller's order, even when a waiting caller is cancelled.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scene-journal")

    @classmethod
    async def open(cls, path: Path | str, now: Callable[[], datetime], *, allow_create: bool = True) -> FileSceneJournal:
        """Check the store, or create it if there is none. Its directory must exist.

        A store that is damaged, newer or unreadable raises :class:`SceneJournalError` and stays as it is.
        """
        journal = cls(Path(path).absolute(), now)
        await journal._in_worker(lambda: _open_store(journal._path, allow_create=allow_create))
        return journal

    async def accept(self, key: ReceiptKey, plan: ScenePlan) -> tuple[Receipt, bool]:
        if key.installation_id != plan.installation_id:
            raise SceneRefusedError("installation_mismatch", "the key and the plan name different installations")
        if key.principal_id != plan.principal_id:
            raise SceneRefusedError("policy_rejected", "the key and the plan name different callers")
        now = self._seconds()
        return await self._change(lambda db: _accept(db, key, plan, now))

    async def begin_attempt(self, run_id: str, step_id: str) -> None:
        """Also refused once the run is cancelled, so that a late caller cannot send any more."""
        await self._change(lambda db: _begin(db, run_id, step_id))

    async def finish_step(
        self, run_id: str, step_id: str, state: StepState, outcome: Outcome | None, detail: str = ""
    ) -> Receipt:
        return await self._change(lambda db: _finish(db, run_id, step_id, state, outcome, detail))

    async def request_cancel(self, run_id: str) -> Receipt:
        """Only records the wish; the executor ends the steps. A finished run stays as it is."""
        return await self._change(lambda db: _request_cancel(db, run_id))

    async def receipt(self, run_id: str) -> Receipt | None:
        return await self._change(lambda db: _load(db, run_id))

    async def find(self, key: ReceiptKey, basis: RequestBasis | None) -> Receipt | None:
        return await self._change(lambda db: _find(db, key, basis))

    async def is_attempting(self, run_id: str, step_id: str) -> bool:
        query = "SELECT 1 FROM steps WHERE run_id = ? AND step_id = ? AND state = 'attempting'"
        return await self._change(lambda db: db.execute(query, (run_id, step_id)).fetchone() is not None)

    async def claim_send(self, run_id: str, step_id: str, request_digest: str) -> bool:
        """Only a True that was returned allows the send. An error does not, even if the claim was stored."""
        return await self._change(lambda db: _claim(db, run_id, step_id, request_digest))

    async def recover(self) -> tuple[Receipt, ...]:
        """Call it once after a start, before the first run. Returns the receipts it changed."""
        return await self._change(_recover)

    async def fences(self) -> frozenset[Fence]:
        query = "SELECT device_id, port_id, run_id, step_id FROM fences WHERE released_at IS NULL"
        return await self._change(
            lambda db: frozenset(
                Fence(PortRef(device_id, port_id), run_id, step_id)
                for device_id, port_id, run_id, step_id in db.execute(query)
            )
        )

    async def release_fence(self, fence: Fence, principal_id: str, reason: str) -> None:
        """Whether this caller may release it is decided before this call; here it is only recorded."""
        if not principal_id.strip() or not reason.strip():
            raise SceneJournalError("releasing a fence needs a caller and a reason")
        now = self._seconds()
        await self._change(lambda db: _release(db, fence, principal_id, reason, now))

    def _seconds(self) -> int:
        now = self._now()
        if now.utcoffset() != timedelta(0):
            raise ValueError("the journal needs timezone-aware UTC times")
        return int(now.timestamp())

    async def _change(self, work: Callable[[sqlite3.Connection], _T]) -> _T:
        def in_transaction() -> _T:
            with _transaction(self._path) as db:
                return work(db)

        return await self._in_worker(in_transaction)

    async def _in_worker(self, work: Callable[[], _T]) -> _T:
        try:
            return await asyncio.get_running_loop().run_in_executor(self._worker, work)
        except (sqlite3.Error, OSError) as exc:
            raise SceneJournalError(f"the scene journal {self._path.name} cannot be used") from exc


# --------------------------------------------------------------------- the store


@contextmanager
def _transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """Everything in the block becomes durable together, or nothing does.

    A connection for each change notices a store that was removed while the hub runs; an open one
    would keep writing into the deleted file. ``mode=rw`` never creates a file.
    """
    with closing(_connect(f"{path.as_uri()}?mode=rw")) as db:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.execute("COMMIT")


def _connect(uri: str) -> sqlite3.Connection:
    db = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
    try:
        # EXTRA also syncs the directory after the rollback journal is deleted. Without that,
        # a power cut could bring the journal back and undo a change already reported as durable.
        db.execute("PRAGMA journal_mode = DELETE")
        db.execute("PRAGMA synchronous = EXTRA")
    except BaseException:
        db.close()
        raise
    return db


def _open_store(path: Path, *, allow_create: bool = True) -> None:
    if not path.exists():
        if not allow_create:
            raise SceneJournalError(f"{path.name} disappeared during startup")
        if path.with_name(f"{path.name}-journal").exists():
            raise SceneJournalError(f"{path.name} is missing, but its rollback journal is there")
        _create_store(path)
    # The header is read as bytes, because SQLite may already write to a store when it opens it.
    with path.open("rb") as file:
        header = file.read(100)
    if len(header) < 100 or header[:16] != b"SQLite format 3\0":
        raise SceneJournalError(f"{path.name} is damaged or not a scene journal")
    if int.from_bytes(header[68:72], "big") != _APPLICATION_ID:
        raise SceneJournalError(f"{path.name} is not a scene journal")
    version = int.from_bytes(header[60:64], "big")
    if version != STORE_VERSION:
        raise SceneJournalError(f"{path.name} has version {version}; this hub knows version {STORE_VERSION}")
    with _transaction(path) as db:
        intact = db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        tables = tuple(sql for (sql,) in db.execute("SELECT sql FROM sqlite_master WHERE sql NOT NULL ORDER BY rowid"))
        if not intact or tables != _TABLES:
            raise SceneJournalError(f"{path.name} is damaged")


def _create_store(path: Path) -> None:
    """Build the store under another name first: an empty file at ``path`` always means damage."""
    draft = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with closing(_connect(f"{draft.as_uri()}?mode=rwc")) as db:
            db.execute("BEGIN IMMEDIATE")
            for table in _TABLES:
                db.execute(table)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {STORE_VERSION}")
            db.execute("COMMIT")
        # A link never replaces a store that another process has just created. The first change
        # syncs the directory, so the name is durable before anything depends on it.
        with suppress(FileExistsError):
            try:
                os.link(draft, path)
            except FileExistsError:
                raise
            except OSError as exc:
                raise SceneJournalError(
                    f"{path.name} cannot be created, because the disk of the data folder has no hard links "
                    "(FAT, exFAT and some network folders). Use another disk for it"
                ) from exc
    finally:
        with suppress(OSError):
            draft.unlink(missing_ok=True)


# ------------------------------------------------------------------- the changes


def _accept(db: sqlite3.Connection, key: ReceiptKey, plan: ScenePlan, now: int) -> tuple[Receipt, bool]:
    digest = plan.request_digest
    names = (key.installation_id, key.principal_id, key.idempotency_key)
    same_key = "WHERE installation_id = ? AND principal_id = ? AND idempotency_key = ?"
    known = db.execute(f"SELECT run_id, basis_digest FROM runs {same_key}", names).fetchone()
    if known is not None:
        if known[1] != plan.basis.digest:  # the same request may need other steps by now
            raise SceneRefusedError("idempotency_conflict", "this key was used for another request")
        return _existing(db, known[0]), False

    db.execute("DELETE FROM dropped_keys WHERE dropped_at <= ?", (now - int(DROPPED_KEY_REFUSED_FOR.total_seconds()),))
    if db.execute(f"SELECT 1 FROM dropped_keys {same_key}", names).fetchone() is not None:
        raise SceneRefusedError("idempotency_conflict", "this key was used for a run whose receipt is no longer kept")

    run_id = uuid4().hex
    db.execute(
        "INSERT INTO runs"
        " (run_id, installation_id, principal_id, idempotency_key, request_digest, basis_digest, scene_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, *names, digest, plan.basis.digest, plan.scene_id),
    )
    for position, step in enumerate(plan.steps):
        output = step.command.output if step.command else None
        db.execute(
            "INSERT INTO steps (run_id, position, step_id, planned, device_id, port_id) VALUES (?, ?, ?, ?, ?, ?)",
            (
                run_id,
                position,
                step.step_id,
                json.dumps(step.projection(), sort_keys=True),
                output.device_id if output else None,
                output.port_id if output else None,
            ),
        )
    _drop_old_receipts(db, now)
    return _existing(db, run_id), True


def _drop_old_receipts(db: sqlite3.Connection, now: int) -> None:
    old = db.execute(
        "SELECT run_id FROM runs"
        " WHERE NOT EXISTS (SELECT 1 FROM steps"
        "   WHERE steps.run_id = runs.run_id AND state IN ('pending', 'attempting'))"
        " AND NOT EXISTS (SELECT 1 FROM fences WHERE fences.run_id = runs.run_id AND released_at IS NULL)"
        " ORDER BY seq DESC LIMIT -1 OFFSET ?",
        (KEPT_RECEIPTS,),
    ).fetchall()
    # A clock that fell back, as on a board without a battery, must not make a key look old.
    dropped_at = max(now, db.execute("SELECT coalesce(max(dropped_at), 0) FROM dropped_keys").fetchone()[0])
    for (run_id,) in old:
        db.execute(
            "INSERT INTO dropped_keys SELECT installation_id, principal_id, idempotency_key, ?"
            " FROM runs WHERE run_id = ?",
            (dropped_at, run_id),
        )
        db.execute("DELETE FROM steps WHERE run_id = ?", (run_id,))
        db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))


def _begin(db: sqlite3.Connection, run_id: str, step_id: str) -> None:
    receipt = _existing(db, run_id)
    state, _ = _step(db, run_id, step_id)
    if state != "pending":
        raise SceneJournalError(f"step {step_id} is {state} and cannot begin")
    if receipt.cancel_requested:
        raise SceneJournalError(f"step {step_id} cannot begin, because its run is cancelled")
    db.execute("UPDATE steps SET state = 'attempting' WHERE run_id = ? AND step_id = ?", (run_id, step_id))


def _claim(db: sqlite3.Connection, run_id: str, step_id: str, request_digest: str) -> bool:
    """One statement checks and claims. A wait is never claimed, because it sends nothing."""
    claimed = db.execute(
        "UPDATE steps SET claimed = 1"
        " WHERE run_id = ? AND step_id = ? AND state = 'attempting' AND claimed = 0 AND device_id IS NOT NULL"
        " AND EXISTS (SELECT 1 FROM runs WHERE runs.run_id = steps.run_id AND request_digest = ?)",
        (run_id, step_id, request_digest),
    )
    return claimed.rowcount == 1


def _finish(
    db: sqlite3.Connection, run_id: str, step_id: str, state: StepState, outcome: Outcome | None, detail: str
) -> Receipt:
    before, output = _step(db, run_id, step_id)
    if state not in _ENDINGS.get((before, output is not None), frozenset()):
        raise SceneJournalError(f"step {step_id} is {before} and cannot become {state}")
    if outcome is not None and STATE_OF_OUTCOME.get(outcome) != state:
        raise SceneJournalError(f"step {step_id} cannot be {state} with the outcome {outcome}")
    if outcome is None and output is not None and before == "attempting" and state in ("confirmed", "skipped"):
        raise SceneJournalError(f"step {step_id} was begun and cannot be {state} without an outcome")
    _end(db, run_id, step_id, output, state, outcome, detail)
    return _existing(db, run_id)


def _end(
    db: sqlite3.Connection,
    run_id: str,
    step_id: str,
    output: PortRef | None,
    state: StepState,
    outcome: Outcome | None,
    detail: str,
) -> None:
    """The one place that ends a step, so that no unknown send is ever without its fence."""
    db.execute(
        "UPDATE steps SET state = ?, outcome = ?, detail = ? WHERE run_id = ? AND step_id = ?",
        (state, outcome, detail, run_id, step_id),
    )
    if state == "unknown" and output is not None:
        db.execute(
            "INSERT INTO fences (run_id, step_id, device_id, port_id) VALUES (?, ?, ?, ?)",
            (run_id, step_id, output.device_id, output.port_id),
        )


def _request_cancel(db: sqlite3.Connection, run_id: str) -> Receipt:
    receipt = _existing(db, run_id)
    if receipt.finished:
        return receipt
    db.execute("UPDATE runs SET cancel_requested = 1 WHERE run_id = ?", (run_id,))
    return _existing(db, run_id)


def _recover(db: sqlite3.Connection) -> tuple[Receipt, ...]:
    open_steps = db.execute(
        "SELECT run_id, step_id FROM steps JOIN runs USING (run_id)"
        " WHERE state IN ('pending', 'attempting') ORDER BY seq, position"
    ).fetchall()
    for run_id, step_id in open_steps:
        state, output = _step(db, run_id, step_id)
        if state == "pending":
            _end(db, run_id, step_id, output, "cancelled", None, "the hub stopped before this step began")
        else:
            outcome: Outcome | None = "delivery_unknown" if output else None
            _end(db, run_id, step_id, output, "unknown", outcome, "the hub stopped during this step")
    return tuple(_existing(db, run_id) for run_id in dict.fromkeys(run_id for run_id, _ in open_steps))


def _release(db: sqlite3.Connection, fence: Fence, principal_id: str, reason: str, now: int) -> None:
    released = db.execute(
        "UPDATE fences SET released_by = ?, release_reason = ?, released_at = ?"
        " WHERE run_id = ? AND step_id = ? AND device_id = ? AND port_id = ? AND released_at IS NULL",
        (principal_id, reason, now, fence.run_id, fence.step_id, fence.output.device_id, fence.output.port_id),
    )
    if released.rowcount != 1:
        raise SceneJournalError(f"there is no such fence for step {fence.step_id}")


# ------------------------------------------------------------------------ reading


def _load(db: sqlite3.Connection, run_id: str) -> Receipt | None:
    run = db.execute(
        "SELECT installation_id, principal_id, idempotency_key, request_digest, scene_id, cancel_requested"
        " FROM runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if run is None:
        return None
    steps = db.execute(
        "SELECT step_id, state, outcome, detail FROM steps WHERE run_id = ? ORDER BY position", (run_id,)
    )
    return Receipt(
        run_id=run_id,
        key=ReceiptKey(*run[:3]),
        request_digest=run[3],
        scene_id=run[4],
        steps=tuple(StepRecord(*step) for step in steps),
        cancel_requested=bool(run[5]),
    )


def _find(db: sqlite3.Connection, key: ReceiptKey, basis: RequestBasis | None) -> Receipt | None:
    run = db.execute(
        "SELECT run_id, basis_digest FROM runs"
        " WHERE installation_id = ? AND principal_id = ? AND idempotency_key = ?",
        (key.installation_id, key.principal_id, key.idempotency_key),
    ).fetchone()
    if run is None:
        return None
    if basis is None or run[1] != basis.digest:
        raise SceneRefusedError("idempotency_conflict", "this key was used for another request")
    return _load(db, run[0])


def _existing(db: sqlite3.Connection, run_id: str) -> Receipt:
    receipt = _load(db, run_id)
    if receipt is None:
        raise SceneJournalError(f"there is no run {run_id}")
    return receipt


def _step(db: sqlite3.Connection, run_id: str, step_id: str) -> tuple[StepState, PortRef | None]:
    """The step's state and the output it sets; a wait sets none."""
    row = db.execute(
        "SELECT state, device_id, port_id FROM steps WHERE run_id = ? AND step_id = ?", (run_id, step_id)
    ).fetchone()
    if row is None:
        raise SceneJournalError(f"run {run_id} has no step {step_id}")
    return row[0], PortRef(row[1], row[2]) if row[1] is not None else None
