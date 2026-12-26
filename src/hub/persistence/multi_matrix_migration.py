"""Isolated generation transaction for the multi-matrix registry v1 (P2.2).

This module implements the publication and recovery rules of
``docs/api/MULTI_MATRIX_REGISTRY_V1.md`` ("Migration publication and
recovery") for one installation, in storage that it owns exclusively. It is not
responsible for dispatch or routes. Startup calls it through installation_registry.

Storage layout under the installation root::

    ACTIVE.json                     the active pointer (the committed marker)
    generations/<generation_id>/    one immutable, sealed candidate generation
        registry.json               validated registry document
        targets.json                versioned target catalog of that generation
        source_manifest.json        canonical non-secret source manifest
        seal.json                   written last: identity, base and file hashes
    staging/<generation_id>.<tok>/  in-progress staging (never read as data)
    transaction.lock                installation-scoped transaction lock

The transaction
===============
1. :meth:`GenerationStore.stage` validates a complete candidate (registry
   schema and semantic rules, target catalog scope and owners, marker against
   the canonical source digest, and preservation of every device, tombstone,
   the original default and every legacy alias of the base generation). It
   writes every file into a private staging directory, seals it, and renames
   that directory into ``generations/`` in one step. A generation is
   immutable: an existing ID is reused only for byte-identical content.
2. :meth:`GenerationStore.activate` holds one installation-scoped transaction
   lock across the authoritative recheck and the publication: it re-reads the
   active pointer and requires it to equal the candidate's recorded base,
   re-reads the source manifest through the caller's reader and requires its
   digest to equal the candidate's, re-verifies the sealed candidate, and then
   replaces ``ACTIVE.json`` atomically. A second writer that finds the lock
   held holds; it never waits for and then overwrites a newer generation.
3. :meth:`GenerationStore.recover` re-reads everything without the publish
   step. Replaying the committed source intent returns the committed
   generation with every allocated ID; changed source or an inconsistent
   marker holds for reconciliation.

Failure never changes the active pointer, never deletes a previous
generation and never allocates a replacement ID. A pointer that is absent
means "nothing published"; a pointer that is present but malformed (including
a JSON ``null``) is an inconsistent marker that holds for reconciliation and is
never overwritten. An existing generation directory is accepted on a staging
replay only after its exact member set, every member hash, its semantic rules
and its marker verify; otherwise staging refuses and writes nothing.

Containment
===========
The store owns only ``root`` and the fixed names under it. Every managed entry
it reads, locks or writes (the root itself, ``ACTIVE.json`` and its
``.ACTIVE.json.lock`` sidecar, ``transaction.lock``, ``generations/``, each
generation directory and its four members, ``staging/`` and the staging
directory this call creates) must be *plain*: inspected without following
links, it is not a symbolic link or Windows reparse point (junction, mount
point, cloud placeholder or other), it is a directory or a regular file as
expected, a regular file has exactly one hard link, it has a non-zero file
identity (filesystems without stable file IDs are refused), it is on the
root's device, and on POSIX every managed directory is owned by the effective user and is not
writable by group or others. Generation IDs that are Windows device names
(``con``, ``nul``, ``com1`` ...) are refused on every platform. A violation is
``unsafe_storage``: staging raises :class:`StageError`, activation and recovery
hold for reconciliation, and readers raise ``ValueError``.

Every operation binds one :class:`_file_io.ConfinedStorage` capability to the
root for its whole lifetime: the root is opened once without following a link,
checked, and every later read, inspection and mutation is made relative to
that open handle, one component at a time, never through a link or reparse
point and never by re-resolving a path. That covers directory creation,
staged file creation, the transaction lock (:class:`_process_lock.ProcessLock`
with ``confinement=``), the staged-generation install, pointer publication
(:func:`_file_io.atomic_write_json` with ``confinement=``: its sidecar lock,
temporary file, replace and cleanup) and every rollback removal. A path
resolved or inspected earlier never authorizes a later mutation by itself:
each mutation re-walks from the bound handle, and renames and removals verify
the entry's identity first (on Windows on the very handle that is renamed or
deleted). A refusal by the capability is ``unsafe_storage``.

The plainness check runs before the first mutation of each operation, so a
refusal creates no directory, lock, temporary or pointer file. Activation and
recovery check again under the transaction lock, check the lock file the lock
created, and recheck immediately before publishing. Concurrent changes are
handled as follows:

* cooperating writers are serialized by the transaction lock;
* every file the store trusts is opened through the capability, then the open
  handle's identity is compared with the inspection of the contained entry
  and its whole directory chain taken before and after the read;
* staged files are only created exclusively (never opening an existing entry,
  link or not) inside the staging directory this call created; each created
  file and the renamed generation are verified by identity afterwards, and the
  published pointer is read back through the capability;
* a lock file or sidecar is checked (regular, one link, not a link) on its
  open handle before anything is truncated or written;
* cleanup removes only files and the directory this call created, after the
  capability re-verifies their identities; nothing is removed recursively.

Limits: the path *above* the root is the caller's trust boundary, and creating
an absent root (with ``mkdir``, before binding) is the only path-based
mutation; an existing root is never created through or followed. On POSIX
the capability is Linux-only and is enforced by the kernel, not by the checks
above: the staged install is ``renameat2(RENAME_NOREPLACE)``, so an existing
generation (even an empty directory) is never replaced; every walk, open and
inspection is ``openat2`` with ``RESOLVE_NO_XDEV`` and ``RESOLVE_NO_SYMLINKS``,
so a mount crossing (a same-device bind mount included) or a link is refused;
and every creation, rename and removal first proves, on the held parent
descriptor, that only the effective user can change that directory, so the
entry verified on a held descriptor is the one removed (a removed file must
then have no link left). Those rules are the guarantee; a hostile process of
the same effective user or root holds the same authority and is outside it.
Windows ACLs are not inspected, so on Windows the root must be writable only
by the owning account; the capability needs a filesystem with stable file IDs
and reparse points (it is exercised on NTFS). Where the platform lacks the
primitives (any POSIX system other than Linux 5.6+ with ``openat2`` permitted
and a C library exporting ``renameat2``) the capability refuses to bind and
nothing is created; a filesystem without ``RENAME_NOREPLACE`` refuses the
install before anything is renamed and the staged copy is discarded.

Durability boundary
===================
Each staged file is fsynced, the staging directory is renamed, and the pointer
is replaced through :func:`_file_io.atomic_write_json` (temp file, fsync,
atomic replace, all through the capability). That makes publication atomic
with respect to readers and to *process interruption*: a reader or a
restarted process observes either the
complete previous pointer or the complete new one. Containing directories are
fsynced on POSIX on a best-effort basis (errors are ignored) and not at all on
Windows, which offers no directory sync. No claim is made here about
*power-loss* durability; that depends on the filesystem and device and is not
proven by these tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from _file_io import ConfinedStorage, ConfinementError, atomic_write_json, is_link_stat, lock_path_for
from _process_lock import ProcessLock, ProcessLockError

from .multi_matrix_registry import (
    Registry,
    RegistryError,
    TargetDescriptor,
    is_identifier,
    parse_target_catalog,
    validate_registry,
)

__all__ = [
    "ACTIVE_POINTER_NAME",
    "GENERATIONS_DIRNAME",
    "LOCK_NAME",
    "STAGING_DIRNAME",
    "ActiveGeneration",
    "GenerationStore",
    "MigrationDecision",
    "MigrationOutcome",
    "RecoveryMarker",
    "StageError",
    "StagedGeneration",
    "canonical_source_manifest",
    "decide_activation",
    "decide_recovery",
    "source_digest",
]

ACTIVE_POINTER_NAME = "ACTIVE.json"
GENERATIONS_DIRNAME = "generations"
STAGING_DIRNAME = "staging"
LOCK_NAME = "transaction.lock"

_FORMAT = 1
_REGISTRY_FILE = "registry.json"
_TARGETS_FILE = "targets.json"
_MANIFEST_FILE = "source_manifest.json"
_SEAL_FILE = "seal.json"
_DATA_FILES = (_MANIFEST_FILE, _REGISTRY_FILE, _TARGETS_FILE)

_POINTER_KEYS = frozenset(
    {"format", "installation_id", "generation_id", "source_digest", "seal_sha256", "previous_generation_id"}
)
_SEAL_KEYS = frozenset({"format", "installation_id", "generation_id", "source_digest", "base_generation_id", "files"})
_MANIFEST_KEYS = frozenset({"installation_id", "records"})
_RECORD_KEYS = frozenset({"name", "revision"})
_GENERATION_MEMBERS = frozenset({*_DATA_FILES, _SEAL_FILE})

#: Largest document the store reads; anything bigger is refused, never parsed.
_MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
#: Windows device names; never used as a directory name on any platform.
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
)
_DIR_MODE = 0o755
_FILE_MODE = 0o644
_SHARING_RETRY_SECONDS = 2.0

#: Reads the authoritative, non-secret source manifest at the time of the call.
SourceReader = Callable[[], Mapping[str, Any]]


# =============================================================================
# Canonical source manifest
# =============================================================================


class StageError(ValueError):
    """A candidate cannot be staged; nothing was published. ``code`` is stable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _closed(value: object, keys: frozenset[str], path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise StageError("source_manifest_invalid", f"{path} must have exactly {', '.join(sorted(keys))}")
    return value


def canonical_source_manifest(manifest: object) -> bytes:
    """Return the canonical bytes of a non-secret source manifest.

    The manifest is closed: ``installation_id`` plus ``records`` of
    ``{"name", "revision"}`` revision references, so no credential value or
    other payload can be carried into the digest. Records are sorted by name
    and keys by ASCII order, then encoded as compact UTF-8 JSON with no
    trailing newline.
    """
    obj = _closed(manifest, _MANIFEST_KEYS, "$")
    if not is_identifier(obj["installation_id"]):
        raise StageError("source_manifest_invalid", "$.installation_id must be an identifier")
    records = obj["records"]
    if not isinstance(records, list):
        raise StageError("source_manifest_invalid", "$.records must be an array")
    canonical_records: list[dict[str, str]] = []
    for index, record in enumerate(records):
        item = _closed(record, _RECORD_KEYS, f"$.records[{index}]")
        name, revision = item["name"], item["revision"]
        if not (isinstance(name, str) and name and isinstance(revision, str) and revision):
            raise StageError("source_manifest_invalid", f"$.records[{index}] needs non-empty string name and revision")
        canonical_records.append({"name": name, "revision": revision})
    names = [r["name"] for r in canonical_records]
    if len(set(names)) != len(names):
        raise StageError("source_manifest_invalid", "$.records names must be unique")
    document = {
        "installation_id": obj["installation_id"],
        "records": sorted(canonical_records, key=lambda r: r["name"]),
    }
    return _canonical_json(document)


def source_digest(manifest: object) -> str:
    """Lowercase SHA-256 of :func:`canonical_source_manifest`."""
    return hashlib.sha256(canonical_source_manifest(manifest)).hexdigest()


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _is_format(value: object) -> bool:
    return type(value) is int and value == _FORMAT


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# =============================================================================
# Pure decisions
# =============================================================================


class MigrationDecision(StrEnum):
    ACTIVATE = "activate"
    HOLD_PRIOR_GENERATION = "hold_prior_generation"
    REUSE_EXACT_GENERATION = "reuse_exact_generation"
    HOLD_FOR_RECONCILIATION = "hold_for_reconciliation"


class RecoveryMarker(StrEnum):
    """What recovery found, in the vocabulary of the contract vectors."""

    NONE = "none"  # no committed pointer and no pending candidate
    INACTIVE = "inactive"  # a staged candidate that was never published
    COMMITTED = "committed"  # a consistent committed pointer
    INCONSISTENT = "inconsistent"  # a pointer that does not match its generation


def decide_activation(
    *,
    staged_complete: bool,
    expected_previous_matches: bool,
    source_digest_matches: bool,
    active_consistent: bool = True,
    replays_committed_source: bool = False,
) -> MigrationDecision:
    """Decide one activation from the facts rechecked under the lock.

    ``replays_committed_source`` means the active generation already commits the
    candidate's source digest: the same intent is never published twice.
    """
    if not active_consistent:
        return MigrationDecision.HOLD_FOR_RECONCILIATION
    if replays_committed_source:
        if source_digest_matches:
            return MigrationDecision.REUSE_EXACT_GENERATION
        return MigrationDecision.HOLD_FOR_RECONCILIATION
    if staged_complete and expected_previous_matches and source_digest_matches:
        return MigrationDecision.ACTIVATE
    return MigrationDecision.HOLD_PRIOR_GENERATION


def decide_recovery(*, marker: RecoveryMarker | str, source_digest_matches: bool) -> MigrationDecision:
    """Decide recovery; it never publishes, so it never returns ``activate``."""
    marker = RecoveryMarker(marker)
    if marker is RecoveryMarker.COMMITTED:
        if source_digest_matches:
            return MigrationDecision.REUSE_EXACT_GENERATION
        return MigrationDecision.HOLD_FOR_RECONCILIATION
    if marker is RecoveryMarker.INCONSISTENT:
        return MigrationDecision.HOLD_FOR_RECONCILIATION
    # An unpublished candidate (or none): the old generation stays authoritative.
    return MigrationDecision.HOLD_PRIOR_GENERATION


# =============================================================================
# Results
# =============================================================================


@dataclass(frozen=True)
class MigrationOutcome:
    """Result of one activation or recovery.

    ``active_generation_id`` is what the pointer names after the call (None
    when nothing was ever published). ``allocated_new_ids`` counts generation
    IDs this call made authoritative: 1 for ``activate``, otherwise 0.
    ``reason`` is a stable machine-readable code for the decision.
    """

    decision: MigrationDecision
    active_generation_id: str | None
    candidate_generation_id: str | None
    reason: str
    allocated_new_ids: int = 0
    previous_generation_id: str | None = None
    stale_staging: tuple[str, ...] = ()


@dataclass(frozen=True)
class StagedGeneration:
    """A sealed, inactive candidate; ``replay`` = the active one already commits it."""

    generation_id: str
    base_generation_id: str | None
    source_digest: str
    replay: bool = False


@dataclass(frozen=True)
class ActiveGeneration:
    """A verified generation read back from storage."""

    generation_id: str
    source_digest: str
    previous_generation_id: str | None
    registry: Registry
    targets: tuple[TargetDescriptor, ...]
    seal_sha256: str


class _InconsistentError(Exception):
    """Internal: stored state does not verify; never repaired in place."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _UnsafeStorageError(_InconsistentError):
    """Internal: a managed entry is not plain (see "Containment"); fail closed."""

    def __init__(self, detail: str) -> None:
        super().__init__("unsafe_storage")
        self.detail = detail


#: (st_dev, st_ino) of a managed entry, or None where the chain ends (absent).
_Identity = tuple[int, int]


def _identity(st: os.stat_result) -> _Identity:
    return (st.st_dev, st.st_ino)


def _unsafe_reason(st: os.stat_result, kind: str, *, root_dev: int | None, owner_uid: int | None) -> str | None:
    """Why a no-follow ``lstat`` result is not a plain managed entry, or None.

    Pure, so the POSIX ownership rule is checkable on any platform.
    """
    if is_link_stat(st):
        return "is a link or reparse point"
    if kind == "dir":
        if not stat.S_ISDIR(st.st_mode):
            return "is not a directory"
    elif not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    elif st.st_nlink != 1:
        return "has other hard links"
    if st.st_ino == 0:
        return "has no stable file identity"
    if root_dev is not None and st.st_dev != root_dev:
        return "is on another device or mount"
    if owner_uid is not None and kind == "dir":
        if st.st_uid != owner_uid:
            return "is owned by another account"
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return "is writable by group or others"
    return None


def _owner_uid() -> int | None:
    geteuid = getattr(os, "geteuid", None)
    return None if geteuid is None else geteuid()


def _storage_name_ok(generation_id: str) -> bool:
    return is_identifier(generation_id) and generation_id not in _RESERVED_NAMES


def _present(identities: tuple[_Identity | None, ...], parts: tuple[str, ...]) -> bool:
    """True when :meth:`GenerationStore._chain` reached and found the last part."""
    return len(identities) == len(parts) + 1 and identities[-1] is not None


def _load_json(data: bytes, code: str) -> Any:
    """Parse one stored document; any malformation is inconsistent state."""
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _InconsistentError(code) from exc


def _open_for_read(storage: ConfinedStorage, parts: tuple[str, ...]) -> int:
    """Open one contained regular file through the capability (never following a link).

    A Windows sharing violation (a writer's replace or a scanner) is retried
    briefly; anything else, including a :class:`ConfinementError`, is raised.
    """
    deadline = time.monotonic() + _SHARING_RETRY_SECONDS
    delay = 0.002
    while True:
        try:
            return storage.open_file(parts, "read")
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


@contextmanager
def _guard() -> Iterator[None]:
    """Report a capability refusal as unsafe storage, never as an ordinary I/O error."""
    try:
        yield
    except ConfinementError as exc:
        raise _UnsafeStorageError(str(exc)) from exc


# =============================================================================
# Storage
# =============================================================================


class GenerationStore:
    """Generation storage owned by exactly one installation at ``root``."""

    def __init__(self, root: Path | str, installation_id: str) -> None:
        if not is_identifier(installation_id):
            raise ValueError("installation_id must be an identifier")
        self.root = Path(root)
        self.installation_id = installation_id

    # -- paths ---------------------------------------------------------------

    @property
    def pointer_path(self) -> Path:
        return self.root / ACTIVE_POINTER_NAME

    def generation_dir(self, generation_id: str) -> Path:
        if not _storage_name_ok(generation_id):
            raise ValueError("generation_id must be an identifier that is not a reserved device name")
        return self.root / GENERATIONS_DIRNAME / generation_id

    # -- containment (see the module docstring) --------------------------------

    @contextmanager
    def _session(self, *, create: bool) -> Iterator[ConfinedStorage | None]:
        """Bind the storage capability to the root for one operation.

        Yields None when the root is absent and ``create`` is false. Raises
        :class:`_UnsafeStorageError` when the root cannot be bound safely.
        """
        storage = ConfinedStorage(self.root, create=create, mode=_DIR_MODE)
        bound: ConfinedStorage | None
        try:
            bound = storage.open()
        except FileNotFoundError:
            if create:
                raise _UnsafeStorageError("root vanished while it was created") from None
            bound = None
        except ConfinementError as exc:
            raise _UnsafeStorageError(exc.reason) from exc
        except OSError as exc:
            raise _UnsafeStorageError(f"root cannot be bound ({type(exc).__name__})") from exc
        try:
            yield bound
        finally:
            storage.close()

    def _stat(self, storage: ConfinedStorage, parts: tuple[str, ...], label: str) -> os.stat_result | None:
        try:
            return storage.lstat(parts)
        except ConfinementError as exc:
            raise _UnsafeStorageError(f"{label}: {exc.reason}") from exc
        except OSError as exc:
            raise _UnsafeStorageError(f"{label} cannot be inspected ({type(exc).__name__})") from exc

    def _chain(
        self, storage: ConfinedStorage | None, parts: tuple[str, ...], kind: str
    ) -> tuple[_Identity | None, ...]:
        """Inspect the bound root and each of ``parts`` below it without following links.

        Every entry but the last must be a plain directory and the last a plain
        ``kind``. Returns one identity per inspected entry; the tuple ends with
        None at the first absent entry (or is ``(None,)`` with no root). Raises
        :class:`_UnsafeStorageError`.
        """
        if storage is None:
            return (None,)
        owner = _owner_uid()
        st = self._stat(storage, (), "root")
        assert st is not None
        reason = _unsafe_reason(st, "dir", root_dev=None, owner_uid=owner)
        if reason is not None:
            raise _UnsafeStorageError(f"root {reason}")
        identities: list[_Identity | None] = [_identity(st)]
        for index in range(len(parts)):
            prefix = parts[: index + 1]
            label = "/".join(prefix)
            entry = self._stat(storage, prefix, label)
            if entry is None:
                identities.append(None)
                break
            entry_kind = kind if index == len(parts) - 1 else "dir"
            reason = _unsafe_reason(entry, entry_kind, root_dev=st.st_dev, owner_uid=owner)
            if reason is not None:
                raise _UnsafeStorageError(f"{label} {reason}")
            identities.append(_identity(entry))
        return tuple(identities)

    def _read_file(self, storage: ConfinedStorage | None, parts: tuple[str, ...]) -> bytes | None:
        """Read one contained regular file; None when it is absent.

        The handle is opened through the capability, must be the entry
        inspected before the open, and the whole chain must be unchanged after
        the read. Raises :class:`_UnsafeStorageError`, or :class:`OSError` if
        it cannot be read.
        """
        label = "/".join(parts)
        before = self._chain(storage, parts, "file")
        if not _present(before, parts):
            return None
        assert storage is not None
        try:
            fd = _open_for_read(storage, parts)
        except ConfinementError as exc:
            raise _UnsafeStorageError(f"{label}: {exc.reason}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or _identity(st) != before[-1]:
                raise _UnsafeStorageError(f"{label} changed while it was opened")
            if st.st_size > _MAX_DOCUMENT_BYTES:
                raise _UnsafeStorageError(f"{label} exceeds {_MAX_DOCUMENT_BYTES} bytes")
            chunks: list[bytes] = []
            remaining = _MAX_DOCUMENT_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(remaining, 1 << 20))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            if remaining <= 0:
                raise _UnsafeStorageError(f"{label} exceeds {_MAX_DOCUMENT_BYTES} bytes")
            if self._chain(storage, parts, "file") != before:
                raise _UnsafeStorageError(f"{label} changed while it was read")
        finally:
            os.close(fd)
        return b"".join(chunks)

    def _list_dir(self, storage: ConfinedStorage | None, parts: tuple[str, ...]) -> tuple[list[str], int] | None:
        """Names in one contained directory and the root device; None if absent."""
        before = self._chain(storage, parts, "dir")
        if not _present(before, parts):
            return None
        assert storage is not None
        with _guard():
            names = storage.listdir(parts)
        if self._chain(storage, parts, "dir") != before:
            raise _UnsafeStorageError(f"{'/'.join(parts)} changed while it was listed")
        root = before[0]
        assert root is not None
        return sorted(names), root[0]

    def _ensure_dir(self, storage: ConfinedStorage, parts: tuple[str, ...]) -> tuple[_Identity | None, ...]:
        identities = self._chain(storage, parts, "dir")
        if not _present(identities, parts):
            if len(identities) != len(parts) + 1:
                raise _UnsafeStorageError(f"the parent of {'/'.join(parts)} vanished")
            try:
                with _guard():
                    storage.mkdir(parts, _DIR_MODE)
            except FileExistsError:
                pass
            identities = self._chain(storage, parts, "dir")
            if not _present(identities, parts):
                raise _UnsafeStorageError(f"{'/'.join(parts)} vanished while it was created")
        return identities

    def _create_file(self, storage: ConfinedStorage, parts: tuple[str, ...], data: bytes) -> _Identity:
        """Exclusively create, write and fsync one file through the capability; verify it by identity."""
        directory = self._chain(storage, parts[:-1], "dir")
        if not _present(directory, parts[:-1]):
            raise _UnsafeStorageError(f"the directory of {'/'.join(parts)} vanished")
        with _guard():
            fd = storage.open_file(parts, "create", mode=_FILE_MODE)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
            created = _identity(os.fstat(fd))
            after = self._chain(storage, parts, "file")
            if after[:-1] != directory or after[-1] != created:
                raise _UnsafeStorageError(f"{'/'.join(parts)} is not the file this call created")
        finally:
            os.close(fd)
        return created

    def _discard(self, storage: ConfinedStorage, created: Mapping[tuple[str, ...], _Identity]) -> None:
        """Remove only entries this call created, each re-verified by identity by the capability.

        Files go first, then their directory; anything that no longer verifies
        is left for recovery to report. Nothing is removed recursively.
        """
        for parts, identity in sorted(created.items(), key=lambda item: -len(item[0])):
            remove = storage.unlink if len(parts) > 2 else storage.rmdir
            try:
                remove(parts, expect=identity)
            except OSError:  # includes a ConfinementError: no longer ours to remove
                continue

    def _preflight(self, storage: ConfinedStorage | None) -> None:
        """Check every fixed managed entry (absent is fine) before a mutation."""
        for name, kind in (
            (LOCK_NAME, "file"),
            (ACTIVE_POINTER_NAME, "file"),
            (lock_path_for(ACTIVE_POINTER_NAME).name, "file"),
            (GENERATIONS_DIRNAME, "dir"),
            (STAGING_DIRNAME, "dir"),
        ):
            self._chain(storage, (name,), kind)

    # -- reading -------------------------------------------------------------

    def _read_pointer(self, storage: ConfinedStorage | None) -> dict[str, Any] | None:
        """Return the pointer, None only when absent; raise _InconsistentError otherwise.

        A present pointer that is not the exact closed object -- empty, not
        JSON, JSON ``null`` or any other value -- is inconsistent, never absent.
        """
        try:
            data = self._read_file(storage, (ACTIVE_POINTER_NAME,))
        except OSError as exc:
            raise _InconsistentError("pointer_unreadable") from exc
        if data is None:
            return None
        pointer = _load_json(data, "pointer_unreadable")
        if not isinstance(pointer, dict) or set(pointer) != _POINTER_KEYS or not _is_format(pointer["format"]):
            # Includes null and an unknown future format: never downgraded or overwritten.
            raise _InconsistentError("pointer_unrecognised")
        if pointer["installation_id"] != self.installation_id:
            raise _InconsistentError("pointer_installation_mismatch")
        previous = pointer["previous_generation_id"]
        if not is_identifier(pointer["generation_id"]) or not (previous is None or is_identifier(previous)):
            raise _InconsistentError("pointer_unrecognised")
        return pointer

    def _read_generation(
        self, storage: ConfinedStorage | None, generation_id: str
    ) -> tuple[ActiveGeneration, str | None]:
        """Verify one sealed generation completely; return it and its recorded base.

        Exactly the four members, every member hash, the registry's schema and
        semantic rules, its target catalog and its marker must all verify.
        """
        self.generation_dir(generation_id)  # refuses unusable names (ValueError)
        parts = (GENERATIONS_DIRNAME, generation_id)
        try:
            seal_bytes = self._read_file(storage, (*parts, _SEAL_FILE))
        except OSError as exc:
            raise _InconsistentError("generation_unsealed") from exc
        if seal_bytes is None:
            raise _InconsistentError("generation_unsealed")
        seal = _load_json(seal_bytes, "generation_unsealed")
        if (
            not isinstance(seal, dict)
            or set(seal) != _SEAL_KEYS
            or not _is_format(seal["format"])
            or not (seal["base_generation_id"] is None or is_identifier(seal["base_generation_id"]))
            or seal["generation_id"] != generation_id
            or seal["installation_id"] != self.installation_id
            or not isinstance(seal["files"], dict)
            or set(seal["files"]) != set(_DATA_FILES)
        ):
            raise _InconsistentError("generation_seal_invalid")
        try:
            listing = self._list_dir(storage, parts)
        except OSError as exc:
            raise _InconsistentError("generation_incomplete") from exc
        members = set() if listing is None else set(listing[0])
        if not members >= _GENERATION_MEMBERS:
            raise _InconsistentError("generation_incomplete")
        if members != _GENERATION_MEMBERS:
            raise _InconsistentError("generation_members_invalid")
        contents: dict[str, bytes] = {}
        for name in _DATA_FILES:
            try:
                data = self._read_file(storage, (*parts, name))
            except OSError as exc:
                raise _InconsistentError("generation_incomplete") from exc
            if data is None or _sha256(data) != seal["files"][name]:
                raise _InconsistentError("generation_incomplete")
            contents[name] = data
        try:
            digest = source_digest(_load_json(contents[_MANIFEST_FILE], "generation_invalid"))
            targets_document = _load_json(contents[_TARGETS_FILE], "generation_invalid")
            registry = validate_registry(_load_json(contents[_REGISTRY_FILE], "generation_invalid"), targets_document)
            targets = parse_target_catalog(targets_document)
            _check_catalog(registry, targets)
        except ValueError as exc:  # RegistryError and StageError included
            raise _InconsistentError("generation_invalid") from exc
        if (
            digest != seal["source_digest"]
            or registry.installation_id != self.installation_id
            or registry.migration is None
            or registry.migration.generation_id != generation_id
            or registry.migration.source_digest != digest
        ):
            raise _InconsistentError("generation_marker_mismatch")
        base = seal["base_generation_id"]
        generation = ActiveGeneration(
            generation_id=generation_id,
            source_digest=digest,
            previous_generation_id=base,
            registry=registry,
            targets=targets,
            seal_sha256=_sha256(seal_bytes),
        )
        return generation, base

    def _read_active(self, storage: ConfinedStorage | None) -> ActiveGeneration | None:
        """The verified active generation; raise _InconsistentError if the marker is."""
        pointer = self._read_pointer(storage)
        if pointer is None:
            return None
        try:
            generation, base = self._read_generation(storage, pointer["generation_id"])
        except ValueError as exc:
            raise _InconsistentError("pointer_unrecognised") from exc
        if (
            generation.seal_sha256 != pointer["seal_sha256"]
            or generation.source_digest != pointer["source_digest"]
            or base != pointer["previous_generation_id"]
        ):
            raise _InconsistentError("committed_marker_mismatch")
        return generation

    def read_active(self) -> ActiveGeneration | None:
        """Return the verified active generation, or None if none was published.

        Raises :class:`ValueError` when the committed marker is inconsistent
        or the storage is unsafe (``unsafe_storage``).
        """
        try:
            with self._session(create=False) as storage:
                return self._read_active(storage)
        except _InconsistentError as exc:
            raise ValueError(f"active generation is inconsistent: {exc.code}") from exc

    def read_generation(self, generation_id: str) -> ActiveGeneration:
        """Return any verified sealed generation (e.g. a previous one)."""
        self.generation_dir(generation_id)  # refuses unusable names (ValueError)
        try:
            with self._session(create=False) as storage:
                return self._read_generation(storage, generation_id)[0]
        except _InconsistentError as exc:
            raise ValueError(f"generation {generation_id!r} is inconsistent: {exc.code}") from exc

    def _generation_ids(self, storage: ConfinedStorage) -> list[str]:
        """Plain generation directories; a link or reparse point is unsafe."""
        listing = self._list_dir(storage, (GENERATIONS_DIRNAME,))
        if listing is None:
            return []
        names, root_dev = listing
        owner = _owner_uid()
        result: list[str] = []
        for name in names:
            label = f"{GENERATIONS_DIRNAME}/{name}"
            entry = self._stat(storage, (GENERATIONS_DIRNAME, name), label)
            if entry is None:
                continue
            if is_link_stat(entry) or stat.S_ISDIR(entry.st_mode):  # other plain entries are ignored
                reason = _unsafe_reason(entry, "dir", root_dev=root_dev, owner_uid=owner)
                if reason is not None:
                    raise _UnsafeStorageError(f"{label} {reason}")
                result.append(name)
        return result

    def _stale_staging(self, storage: ConfinedStorage) -> tuple[str, ...]:
        """Names left in ``staging/``; reported only, never read or followed."""
        try:
            listing = self._list_dir(storage, (STAGING_DIRNAME,))
        except (OSError, _InconsistentError):
            return ()
        return () if listing is None else tuple(listing[0])

    # -- staging ---------------------------------------------------------------

    def stage(self, registry_document: object, targets: object, manifest: object) -> StagedGeneration:
        """Validate and seal one complete inactive candidate generation.

        The candidate's base is the active generation at this moment; it is
        rechecked under the transaction lock by :meth:`activate`. When the active
        generation already commits the same source digest, nothing is written
        and the committed generation is returned with ``replay=True``. An
        existing generation with this ID is accepted only if it is complete and
        byte-identical. Raises :class:`StageError`; the active pointer is never
        touched.
        """
        manifest_bytes = canonical_source_manifest(manifest)
        digest = _sha256(manifest_bytes)
        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
        if manifest_obj["installation_id"] != self.installation_id:
            raise StageError("installation_mismatch", "source manifest belongs to another installation")
        try:
            registry = validate_registry(registry_document, targets)
            catalog = parse_target_catalog(targets)
        except RegistryError as exc:
            raise StageError("registry_invalid", f"{exc.code}: {exc.detail}") from exc
        if registry.installation_id != self.installation_id:
            raise StageError("installation_mismatch", "registry belongs to another installation")
        if registry.migration is None:
            raise StageError("marker_missing", "a candidate generation needs a non-null migration marker")
        generation_id = registry.migration.generation_id
        if not _storage_name_ok(generation_id):
            raise StageError("unsafe_storage", f"generation ID {generation_id!r} is a reserved device name")
        if registry.migration.source_digest != digest:
            raise StageError("marker_mismatch", "registry source_digest is not the canonical manifest digest")
        _check_catalog(registry, catalog)

        try:
            with self._session(create=False) as storage:
                try:
                    active = self._read_active(storage)
                except _UnsafeStorageError:
                    raise
                except _InconsistentError as exc:
                    raise StageError("active_inconsistent", exc.code) from exc
                base_id = None if active is None else active.generation_id
                if active is not None:
                    if active.source_digest == digest:
                        return StagedGeneration(
                            active.generation_id, active.previous_generation_id, digest, replay=True
                        )
                    if generation_id == active.generation_id:
                        raise StageError(
                            "generation_conflict", "a different source cannot reuse the active generation ID"
                        )
                    _check_preserved(active.registry, registry)

                files = {
                    _MANIFEST_FILE: manifest_bytes,
                    _REGISTRY_FILE: _canonical_json(registry_document),
                    _TARGETS_FILE: _canonical_json(_catalog_document(catalog)),
                }
                seal = {
                    "format": _FORMAT,
                    "installation_id": self.installation_id,
                    "generation_id": generation_id,
                    "source_digest": digest,
                    "base_generation_id": base_id,
                    "files": {name: _sha256(data) for name, data in files.items()},
                }
                if storage is not None:
                    return self._stage_files(storage, generation_id, base_id, digest, files, _canonical_json(seal))
            # No root yet: create it, then bind the capability to what was created.
            with self._session(create=True) as storage:
                assert storage is not None
                return self._stage_files(storage, generation_id, base_id, digest, files, _canonical_json(seal))
        except _UnsafeStorageError as exc:
            raise StageError("unsafe_storage", exc.detail) from exc

    def _stage_files(
        self,
        storage: ConfinedStorage,
        generation_id: str,
        base_id: str | None,
        digest: str,
        files: Mapping[str, bytes],
        seal_bytes: bytes,
    ) -> StagedGeneration:
        final_parts = (GENERATIONS_DIRNAME, generation_id)
        # Every check before the first mutation: a refusal creates nothing.
        self._chain(storage, (STAGING_DIRNAME,), "dir")
        if _present(self._chain(storage, final_parts, "dir"), final_parts):
            return self._existing_generation(storage, seal_bytes, generation_id, base_id, digest)

        generations = self._ensure_dir(storage, (GENERATIONS_DIRNAME,))
        self._ensure_dir(storage, (STAGING_DIRNAME,))
        staging_parts = (STAGING_DIRNAME, f"{generation_id}.{secrets.token_hex(8)}")
        with _guard():
            storage.mkdir(staging_parts, _DIR_MODE)
        created: dict[tuple[str, ...], _Identity] = {}
        try:
            staged = self._chain(storage, staging_parts, "dir")
            if not _present(staged, staging_parts):
                raise _UnsafeStorageError(f"{'/'.join(staging_parts)} vanished while it was created")
            staged_dir = staged[-1]
            assert staged_dir is not None
            created[staging_parts] = staged_dir
            for name, data in (*files.items(), (_SEAL_FILE, seal_bytes)):  # the seal last completes it
                created[(*staging_parts, name)] = self._create_file(storage, (*staging_parts, name), data)
            with _guard():
                storage.fsync_dir(staging_parts)
            try:
                with _guard():
                    storage.rename(staging_parts, final_parts, expect=staged_dir)
            except OSError:
                if not _present(self._chain(storage, final_parts, "dir"), final_parts):
                    raise
                # A concurrent stager won the rename; drop our copy and verify theirs.
                self._discard(storage, created)
                created = {}
                return self._existing_generation(storage, seal_bytes, generation_id, base_id, digest)
            renamed = created
            created = {}  # renamed into generations/: never removed by this call
            published = self._chain(storage, final_parts, "dir")
            if published[:-1] != generations or published[-1] != renamed[staging_parts]:
                raise _UnsafeStorageError(f"{'/'.join(final_parts)} is not the directory this call staged")
        except BaseException:
            # Only what this call created and can still identify; a hard crash
            # leaves it for recovery to report rather than deleting by guesswork.
            self._discard(storage, created)
            raise
        with _guard():
            storage.fsync_dir((GENERATIONS_DIRNAME,))
        return StagedGeneration(generation_id, base_id, digest)

    def _existing_generation(
        self, storage: ConfinedStorage, seal_bytes: bytes, generation_id: str, base_id: str | None, digest: str
    ) -> StagedGeneration:
        """Accept an existing generation only after complete verification; never repair it."""
        parts = (GENERATIONS_DIRNAME, generation_id, _SEAL_FILE)
        try:
            existing = self._read_file(storage, parts)
        except OSError:
            existing = None
        if existing is None:
            raise StageError(
                "generation_inconsistent", f"generation {generation_id!r} exists unsealed; it is left unrepaired"
            )
        if existing != seal_bytes:
            raise StageError("generation_conflict", f"generation {generation_id!r} already exists with other content")
        try:
            generation, base = self._read_generation(storage, generation_id)
        except _UnsafeStorageError:
            raise
        except _InconsistentError as exc:
            raise StageError(
                "generation_inconsistent",
                f"generation {generation_id!r} failed verification ({exc.code}); it is left unrepaired",
            ) from exc
        if (generation.source_digest, base, generation.seal_sha256) != (digest, base_id, _sha256(seal_bytes)):
            raise StageError("generation_inconsistent", f"generation {generation_id!r} does not match its seal")
        return StagedGeneration(generation_id, base_id, digest)

    # -- the transaction -------------------------------------------------------

    def activate(self, generation_id: str, read_source: SourceReader) -> MigrationOutcome:
        """Publish one sealed candidate, or hold; see the module docstring."""
        return self._locked(generation_id, lambda storage: self._activate_locked(generation_id, read_source, storage))

    def _locked(
        self, candidate_id: str | None, body: Callable[[ConfinedStorage], MigrationOutcome]
    ) -> MigrationOutcome:
        """Bind the capability, check containment, then run ``body`` under the transaction lock."""
        try:
            with self._session(create=True) as storage:
                assert storage is not None
                try:
                    self._preflight(storage)  # before the lock file is created
                    lock = ProcessLock(LOCK_NAME, confinement=storage)
                    try:
                        with _guard():
                            lock.acquire()
                    except ProcessLockError:
                        return self._hold_unlocked(storage, candidate_id, "competing_writer")
                    try:
                        if not _present(self._chain(storage, (LOCK_NAME,), "file"), (LOCK_NAME,)):
                            raise _UnsafeStorageError(f"{LOCK_NAME} vanished while it was held")
                        self._preflight(storage)
                        return body(storage)
                    finally:
                        lock.release()
                except _UnsafeStorageError as exc:
                    return self._unsafe_outcome(storage, candidate_id, exc)
        except _UnsafeStorageError as exc:  # the root itself could not be bound
            return self._unsafe_outcome(None, candidate_id, exc)

    def _unsafe_outcome(
        self, storage: ConfinedStorage | None, candidate_id: str | None, exc: _InconsistentError
    ) -> MigrationOutcome:
        return MigrationOutcome(
            MigrationDecision.HOLD_FOR_RECONCILIATION, self._pointer_generation_hint(storage), candidate_id, exc.code
        )

    def _hold_unlocked(self, storage: ConfinedStorage, generation_id: str | None, reason: str) -> MigrationOutcome:
        # A lock-free view for reporting only; the competing writer decides.
        try:
            pointer = self._read_pointer(storage)
        except _InconsistentError:
            pointer = None
        active_id = None if pointer is None else pointer["generation_id"]
        return MigrationOutcome(MigrationDecision.HOLD_PRIOR_GENERATION, active_id, generation_id, reason)

    def _activate_locked(
        self, generation_id: str, read_source: SourceReader, storage: ConfinedStorage
    ) -> MigrationOutcome:
        try:
            active = self._read_active(storage)
        except _InconsistentError as exc:
            pointer_id = self._pointer_generation_hint(storage)
            return MigrationOutcome(MigrationDecision.HOLD_FOR_RECONCILIATION, pointer_id, generation_id, exc.code)
        active_id = None if active is None else active.generation_id

        candidate: ActiveGeneration | None
        base: str | None
        try:
            candidate, base = self._read_generation(storage, generation_id)
        except _UnsafeStorageError as exc:
            return MigrationOutcome(MigrationDecision.HOLD_FOR_RECONCILIATION, active_id, generation_id, exc.code)
        except (_InconsistentError, ValueError):
            candidate, base = None, None

        current = _read_current_digest(read_source)
        if active is not None and (
            active.generation_id == generation_id
            or (candidate is not None and candidate.source_digest == active.source_digest)
        ):
            # Same committed source intent: never publish it twice.
            decision = decide_activation(
                staged_complete=True,
                expected_previous_matches=True,
                source_digest_matches=current == active.source_digest,
                replays_committed_source=True,
            )
            reason = (
                "committed_source_replayed"
                if decision is MigrationDecision.REUSE_EXACT_GENERATION
                else "committed_source_changed"
            )
            stale = self._stale_staging(storage)
            return MigrationOutcome(decision, active_id, generation_id, reason, 0, active.previous_generation_id, stale)

        staged_complete = candidate is not None
        expected_previous_matches = candidate is not None and base == active_id
        source_matches = candidate is not None and current is not None and candidate.source_digest == current
        reason = "candidate_incomplete"
        if candidate is not None and expected_previous_matches and active is not None:
            # Defence in depth: the base is unchanged, but re-prove preservation.
            try:
                _check_preserved(active.registry, candidate.registry)
            except StageError:
                staged_complete = False
                reason = "preservation_violation"
        decision = decide_activation(
            staged_complete=staged_complete,
            expected_previous_matches=expected_previous_matches,
            source_digest_matches=source_matches,
        )
        if decision is not MigrationDecision.ACTIVATE or candidate is None:
            if staged_complete:
                reason = "expected_previous_changed" if not expected_previous_matches else "source_changed"
            return MigrationOutcome(decision, active_id, generation_id, reason, 0, None, self._stale_staging(storage))

        pointer = {
            "format": _FORMAT,
            "installation_id": self.installation_id,
            "generation_id": generation_id,
            "source_digest": candidate.source_digest,
            "seal_sha256": candidate.seal_sha256,
            "previous_generation_id": active_id,
        }
        try:
            self._preflight(storage)  # immediately before the publish step
        except _UnsafeStorageError as exc:
            return MigrationOutcome(MigrationDecision.HOLD_FOR_RECONCILIATION, active_id, generation_id, exc.code)
        try:
            # Sidecar lock, temporary file, replace and cleanup: all through the capability.
            atomic_write_json(ACTIVE_POINTER_NAME, pointer, indent=2, ensure_ascii=True, confinement=storage)
        except ConfinementError:
            return MigrationOutcome(
                MigrationDecision.HOLD_FOR_RECONCILIATION,
                self._pointer_generation_hint(storage),
                generation_id,
                "unsafe_storage",
            )
        except OSError:
            # The replace may or may not have happened; trust only what is on disk.
            try:
                now = self._read_pointer(storage)
            except _InconsistentError:
                now = None
            if now != pointer:
                return MigrationOutcome(
                    MigrationDecision.HOLD_PRIOR_GENERATION, active_id, generation_id, "publish_failed"
                )
        try:
            published = self._read_pointer(storage)
        except _InconsistentError:
            published = None
        if published != pointer:
            # Written, but the contained pointer does not read back as written.
            return MigrationOutcome(
                MigrationDecision.HOLD_FOR_RECONCILIATION,
                self._pointer_generation_hint(storage),
                generation_id,
                "publish_unverified",
            )
        return MigrationOutcome(
            MigrationDecision.ACTIVATE,
            generation_id,
            generation_id,
            "published",
            1,
            active_id,
            self._stale_staging(storage),
        )

    def _pointer_generation_hint(self, storage: ConfinedStorage | None) -> str | None:
        try:
            data = self._read_file(storage, (ACTIVE_POINTER_NAME,))
            raw = None if data is None else _load_json(data, "pointer_unreadable")
        except (OSError, _InconsistentError):
            return None
        value = raw.get("generation_id") if isinstance(raw, dict) else None
        return value if is_identifier(value) else None

    def recover(self, read_source: SourceReader) -> MigrationOutcome:
        """Re-establish the authoritative state after a restart; never publishes.

        Holds the transaction lock so it never observes a half-finished
        activation of this process family; a held lock is a competing writer.
        """
        return self._locked(None, lambda storage: self._recover_locked(read_source, storage))

    def _recover_locked(self, read_source: SourceReader, storage: ConfinedStorage) -> MigrationOutcome:
        stale = self._stale_staging(storage)
        try:
            active = self._read_active(storage)
        except _InconsistentError as exc:
            decision = decide_recovery(marker=RecoveryMarker.INCONSISTENT, source_digest_matches=False)
            return MigrationOutcome(decision, self._pointer_generation_hint(storage), None, exc.code, 0, None, stale)
        current = _read_current_digest(read_source)
        active_id = None if active is None else active.generation_id

        if active is not None and active.source_digest == current:
            decision = decide_recovery(marker=RecoveryMarker.COMMITTED, source_digest_matches=True)
            return MigrationOutcome(
                decision, active_id, active_id, "committed_source_replayed", 0, active.previous_generation_id, stale
            )

        pending: list[ActiveGeneration] = []
        try:
            for candidate_id in self._generation_ids(storage):
                if candidate_id == active_id:
                    continue
                try:
                    candidate, base = self._read_generation(storage, candidate_id)
                except _UnsafeStorageError:
                    raise
                except (_InconsistentError, ValueError):
                    continue  # incomplete or foreign: never a candidate, never deleted
                if base == active_id:
                    pending.append(candidate)
        except _UnsafeStorageError as exc:
            decision = decide_recovery(marker=RecoveryMarker.INCONSISTENT, source_digest_matches=False)
            return MigrationOutcome(decision, active_id, None, exc.code, 0, None, stale)
        matching = [c for c in pending if c.source_digest == current]
        if matching:
            decision = decide_recovery(marker=RecoveryMarker.INACTIVE, source_digest_matches=True)
            return MigrationOutcome(
                decision, active_id, matching[0].generation_id, "candidate_not_published", 0, None, stale
            )
        if active is not None:
            decision = decide_recovery(marker=RecoveryMarker.COMMITTED, source_digest_matches=False)
            return MigrationOutcome(
                decision, active_id, None, "committed_source_changed", 0, active.previous_generation_id, stale
            )
        marker = RecoveryMarker.INACTIVE if pending else RecoveryMarker.NONE
        decision = decide_recovery(marker=marker, source_digest_matches=False)
        return MigrationOutcome(decision, None, None, "no_active_generation", 0, None, stale)


# =============================================================================
# Validation helpers
# =============================================================================


def _read_current_digest(read_source: SourceReader) -> str | None:
    """Digest of the authoritative source now; None if it cannot be read."""
    try:
        return source_digest(read_source())
    except (OSError, ValueError):
        return None


def _catalog_document(catalog: tuple[TargetDescriptor, ...]) -> list[dict[str, str | None]]:
    return [
        {
            "namespace": t.namespace,
            "target_id": t.target_id,
            "installation_id": t.installation_id,
            "generation_id": t.generation_id,
            "device_id": t.device_id,
        }
        for t in sorted(catalog, key=lambda t: (t.namespace, t.target_id))
    ]


def _check_catalog(registry: Registry, catalog: tuple[TargetDescriptor, ...]) -> None:
    """The stored catalog is this generation's own versioned references."""
    keys: set[tuple[str, str]] = set()
    devices = {d.device_id for d in registry.devices}
    for target in catalog:
        if target.installation_id != registry.installation_id or target.generation_id != registry.generation_id:
            raise StageError(
                "catalog_scope", f"target {target.namespace}/{target.target_id} is outside this generation"
            )
        key = (target.namespace, target.target_id)
        if key in keys:
            raise StageError("catalog_scope", f"target {target.namespace}/{target.target_id} is repeated")
        keys.add(key)
        if target.device_id is not None and target.device_id not in devices:
            raise StageError(
                "catalog_reference", f"target {target.namespace}/{target.target_id} names an unknown device"
            )


def _check_preserved(base: Registry, candidate: Registry) -> None:
    """Every identity, tombstone, the default and every alias carry forward."""
    if base.installation_id != candidate.installation_id:
        raise StageError("installation_mismatch", "candidate belongs to another installation")
    for device in base.devices:
        successor = candidate.device(device.device_id)
        if successor is None:
            raise StageError("preservation_violation", f"device {device.device_id!r} was dropped")
        if successor.model_id != device.model_id:
            raise StageError("preservation_violation", f"device {device.device_id!r} changed model")
        if device.tombstoned and not successor.tombstoned:
            raise StageError("preservation_violation", f"tombstone {device.device_id!r} was reused")
    if candidate.default_device_id != base.default_device_id:
        raise StageError("preservation_violation", "the original default device changed")
    for alias in base.legacy_aliases:
        successor_alias = candidate.legacy_alias(alias.namespace, alias.external_id)
        if successor_alias != alias:
            raise StageError(
                "preservation_violation", f"legacy alias {alias.namespace}/{alias.external_id!r} changed or vanished"
            )
