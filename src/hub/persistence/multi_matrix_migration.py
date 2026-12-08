"""Isolated generation transaction for the multi-matrix registry v1 (P2.2).

This module implements the publication and recovery rules of
``docs/api/MULTI_MATRIX_REGISTRY_V1.md`` ("Migration publication and
recovery") for one installation, in storage that it owns exclusively. It is not
wired into startup, dispatch or any route, and it never talks to a device.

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
generation and never allocates a replacement ID.

Durability boundary
===================
Each staged file is fsynced, the staging directory is renamed, and the pointer
is replaced through :func:`_file_io.atomic_write_json` (temp file, fsync,
``os.replace``). That makes publication atomic with respect to readers and to
*process interruption*: a reader or a restarted process observes either the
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
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from _file_io import atomic_read_json, atomic_write_json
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
        if not is_identifier(generation_id):
            raise ValueError("generation_id must be an identifier")
        return self.root / GENERATIONS_DIRNAME / generation_id

    # -- reading -------------------------------------------------------------

    def _read_pointer(self) -> dict[str, Any] | None:
        """Return the pointer, None when absent; raise _InconsistentError otherwise."""
        try:
            # Lock-aware on Windows, so a reader never starves the pointer writer.
            pointer = atomic_read_json(self.pointer_path)
        except (OSError, ValueError) as exc:
            raise _InconsistentError("pointer_unreadable") from exc
        if pointer is None:
            return None
        if not isinstance(pointer, dict) or set(pointer) != _POINTER_KEYS or not _is_format(pointer["format"]):
            # Includes an unknown future format: never downgraded or overwritten.
            raise _InconsistentError("pointer_unrecognised")
        if pointer["installation_id"] != self.installation_id:
            raise _InconsistentError("pointer_installation_mismatch")
        previous = pointer["previous_generation_id"]
        if not is_identifier(pointer["generation_id"]) or not (previous is None or is_identifier(previous)):
            raise _InconsistentError("pointer_unrecognised")
        return pointer

    def _read_generation(self, generation_id: str) -> tuple[ActiveGeneration, str | None]:
        """Verify one sealed generation; return it and its recorded base."""
        directory = self.generation_dir(generation_id)
        try:
            seal_bytes = (directory / _SEAL_FILE).read_bytes()
        except OSError as exc:
            raise _InconsistentError("generation_unsealed") from exc
        try:
            seal = json.loads(seal_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _InconsistentError("generation_unsealed") from exc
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
        contents: dict[str, bytes] = {}
        for name in _DATA_FILES:
            try:
                data = (directory / name).read_bytes()
            except OSError as exc:
                raise _InconsistentError("generation_incomplete") from exc
            if _sha256(data) != seal["files"][name]:
                raise _InconsistentError("generation_incomplete")
            contents[name] = data
        try:
            manifest = json.loads(contents[_MANIFEST_FILE].decode("utf-8"))
            digest = source_digest(manifest)
            registry = validate_registry(
                json.loads(contents[_REGISTRY_FILE].decode("utf-8")),
                json.loads(contents[_TARGETS_FILE].decode("utf-8")),
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise _InconsistentError("generation_invalid") from exc
        if (
            digest != seal["source_digest"]
            or registry.installation_id != self.installation_id
            or registry.migration is None
            or registry.migration.generation_id != generation_id
            or registry.migration.source_digest != digest
        ):
            raise _InconsistentError("generation_marker_mismatch")
        targets = parse_target_catalog(json.loads(contents[_TARGETS_FILE].decode("utf-8")))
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

    def _read_active(self) -> ActiveGeneration | None:
        """The verified active generation; raise _InconsistentError if the marker is."""
        pointer = self._read_pointer()
        if pointer is None:
            return None
        try:
            generation, base = self._read_generation(pointer["generation_id"])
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

        Raises :class:`ValueError` when the committed marker is inconsistent.
        """
        try:
            return self._read_active()
        except _InconsistentError as exc:
            raise ValueError(f"active generation is inconsistent: {exc.code}") from exc

    def read_generation(self, generation_id: str) -> ActiveGeneration:
        """Return any verified sealed generation (e.g. a previous one)."""
        try:
            return self._read_generation(generation_id)[0]
        except _InconsistentError as exc:
            raise ValueError(f"generation {generation_id!r} is inconsistent: {exc.code}") from exc

    def _generation_ids(self) -> list[str]:
        directory = self.root / GENERATIONS_DIRNAME
        try:
            return sorted(p.name for p in directory.iterdir() if p.is_dir())
        except FileNotFoundError:
            return []

    def _stale_staging(self) -> tuple[str, ...]:
        directory = self.root / STAGING_DIRNAME
        try:
            return tuple(sorted(p.name for p in directory.iterdir()))
        except FileNotFoundError:
            return ()

    # -- staging ---------------------------------------------------------------

    def stage(self, registry_document: object, targets: object, manifest: object) -> StagedGeneration:
        """Validate and seal one complete inactive candidate generation.

        The candidate's base is the active generation at this moment; it is
        rechecked under the transaction lock by :meth:`activate`. When the active
        generation already commits the same source digest, nothing is written
        and the committed generation is returned with ``replay=True``.
        Raises :class:`StageError`; the active pointer is never touched.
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
        if registry.migration.source_digest != digest:
            raise StageError("marker_mismatch", "registry source_digest is not the canonical manifest digest")
        _check_catalog(registry, catalog)

        try:
            active = self._read_active()
        except _InconsistentError as exc:
            raise StageError("active_inconsistent", exc.code) from exc
        base_id = None if active is None else active.generation_id
        if active is not None:
            if active.source_digest == digest:
                return StagedGeneration(active.generation_id, active.previous_generation_id, digest, replay=True)
            if generation_id == active.generation_id:
                raise StageError("generation_conflict", "a different source cannot reuse the active generation ID")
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
        seal_bytes = _canonical_json(seal)
        final = self.generation_dir(generation_id)
        if final.exists():
            return self._existing_generation(final, seal_bytes, generation_id, base_id, digest)

        staging_root = self.root / STAGING_DIRNAME
        staging_root.mkdir(parents=True, exist_ok=True)
        final.parent.mkdir(parents=True, exist_ok=True)
        staging = staging_root / f"{generation_id}.{secrets.token_hex(8)}"
        staging.mkdir()
        try:
            for name, data in files.items():
                _write_synced(staging / name, data)
            _write_synced(staging / _SEAL_FILE, seal_bytes)  # last: completes the candidate
            _fsync_directory(staging)
            try:
                os.rename(staging, final)
            except OSError:
                if not final.exists():
                    raise
                # A concurrent stager won the rename; compare and drop our copy.
                shutil.rmtree(staging)
                return self._existing_generation(final, seal_bytes, generation_id, base_id, digest)
        except BaseException:
            # Only the directory this call created; a hard crash leaves it for
            # recovery to report rather than deleting anything by guesswork.
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        _fsync_directory(final.parent)
        return StagedGeneration(generation_id, base_id, digest)

    def _existing_generation(
        self, final: Path, seal_bytes: bytes, generation_id: str, base_id: str | None, digest: str
    ) -> StagedGeneration:
        try:
            existing = (final / _SEAL_FILE).read_bytes()
        except OSError:
            existing = b""
        if existing != seal_bytes:
            raise StageError("generation_conflict", f"generation {generation_id!r} already exists with other content")
        return StagedGeneration(generation_id, base_id, digest)

    # -- the transaction -------------------------------------------------------

    def activate(self, generation_id: str, read_source: SourceReader) -> MigrationOutcome:
        """Publish one sealed candidate, or hold; see the module docstring."""
        lock = ProcessLock(self.root / LOCK_NAME)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            lock.acquire()
        except ProcessLockError:
            return self._hold_unlocked(generation_id, "competing_writer")
        try:
            return self._activate_locked(generation_id, read_source)
        finally:
            lock.release()

    def _hold_unlocked(self, generation_id: str | None, reason: str) -> MigrationOutcome:
        # A lock-free view for reporting only; the competing writer decides.
        try:
            pointer = self._read_pointer()
        except _InconsistentError:
            pointer = None
        active_id = None if pointer is None else pointer["generation_id"]
        return MigrationOutcome(MigrationDecision.HOLD_PRIOR_GENERATION, active_id, generation_id, reason)

    def _activate_locked(self, generation_id: str, read_source: SourceReader) -> MigrationOutcome:
        try:
            active = self._read_active()
        except _InconsistentError as exc:
            pointer_id = self._pointer_generation_hint()
            return MigrationOutcome(MigrationDecision.HOLD_FOR_RECONCILIATION, pointer_id, generation_id, exc.code)
        active_id = None if active is None else active.generation_id

        candidate: ActiveGeneration | None
        base: str | None
        try:
            candidate, base = self._read_generation(generation_id)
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
            return MigrationOutcome(
                decision, active_id, generation_id, reason, 0, active.previous_generation_id, self._stale_staging()
            )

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
            return MigrationOutcome(decision, active_id, generation_id, reason, 0, None, self._stale_staging())

        pointer = {
            "format": _FORMAT,
            "installation_id": self.installation_id,
            "generation_id": generation_id,
            "source_digest": candidate.source_digest,
            "seal_sha256": candidate.seal_sha256,
            "previous_generation_id": active_id,
        }
        try:
            atomic_write_json(self.pointer_path, pointer, indent=2, ensure_ascii=True)
        except OSError:
            # The replace may or may not have happened; trust only what is on disk.
            try:
                now = self._read_pointer()
            except _InconsistentError:
                now = None
            if now != pointer:
                return MigrationOutcome(
                    MigrationDecision.HOLD_PRIOR_GENERATION, active_id, generation_id, "publish_failed"
                )
        return MigrationOutcome(
            MigrationDecision.ACTIVATE, generation_id, generation_id, "published", 1, active_id, self._stale_staging()
        )

    def _pointer_generation_hint(self) -> str | None:
        try:
            raw = json.loads(self.pointer_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        value = raw.get("generation_id") if isinstance(raw, dict) else None
        return value if is_identifier(value) else None

    def recover(self, read_source: SourceReader) -> MigrationOutcome:
        """Re-establish the authoritative state after a restart; never publishes.

        Holds the transaction lock so it never observes a half-finished
        activation of this process family; a held lock is a competing writer.
        """
        lock = ProcessLock(self.root / LOCK_NAME)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            lock.acquire()
        except ProcessLockError:
            return self._hold_unlocked(None, "competing_writer")
        try:
            return self._recover_locked(read_source)
        finally:
            lock.release()

    def _recover_locked(self, read_source: SourceReader) -> MigrationOutcome:
        stale = self._stale_staging()
        try:
            active = self._read_active()
        except _InconsistentError as exc:
            decision = decide_recovery(marker=RecoveryMarker.INCONSISTENT, source_digest_matches=False)
            return MigrationOutcome(decision, self._pointer_generation_hint(), None, exc.code, 0, None, stale)
        current = _read_current_digest(read_source)
        active_id = None if active is None else active.generation_id

        if active is not None and active.source_digest == current:
            decision = decide_recovery(marker=RecoveryMarker.COMMITTED, source_digest_matches=True)
            return MigrationOutcome(
                decision, active_id, active_id, "committed_source_replayed", 0, active.previous_generation_id, stale
            )

        pending: list[ActiveGeneration] = []
        for candidate_id in self._generation_ids():
            if candidate_id == active_id:
                continue
            try:
                candidate, base = self._read_generation(candidate_id)
            except (_InconsistentError, ValueError):
                continue  # incomplete or foreign: never a candidate, never deleted
            if base == active_id:
                pending.append(candidate)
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


# =============================================================================
# File helpers
# =============================================================================


def _write_synced(path: Path, data: bytes) -> None:
    with open(path, "xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync on POSIX; Windows has no directory sync."""
    if sys.platform == "win32":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
