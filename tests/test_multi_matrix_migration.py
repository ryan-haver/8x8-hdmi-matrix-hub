"""Registry generation transaction (P2.2) against the published P0 vectors.

The fixture ``tests/fixtures/multi_matrix/registry_contract_v1.json`` is a
read-only input. Every storage check runs in a fresh ``tmp_path`` root with
synthetic data; nothing touches production storage, a network or a device.

Durability scope: these tests simulate *process interruption* (an exception
that unwinds before or after the atomic pointer replacement) and *write
failure*. They do not and cannot prove power-loss durability.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import collections
import copy
import ctypes
import errno
import hashlib
import io
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import _file_io
from _file_io import ConfinedStorage, ConfinementError, atomic_read_json, atomic_write_json, file_identity
from _process_lock import ProcessLock, ProcessLockError, read_holder_pid
from hub.persistence import multi_matrix_migration as mm
from hub.persistence.multi_matrix_migration import (
    ACTIVE_POINTER_NAME,
    GENERATIONS_DIRNAME,
    LOCK_NAME,
    STAGING_DIRNAME,
    GenerationStore,
    MigrationDecision,
    RecoveryMarker,
    StageError,
    canonical_source_manifest,
    decide_activation,
    decide_recovery,
    source_digest,
)

pytestmark = pytest.mark.mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "multi_matrix" / "registry_contract_v1.json"
MODULE_PATH = ROOT / "src" / "hub" / "persistence" / "multi_matrix_migration.py"

FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
MIGRATION_CASES = FIXTURE["migration_cases"]
REGISTRY_CASES = {case["id"]: case for case in FIXTURE["registry_cases"]}
MANIFEST = FIXTURE["synthetic_source_manifest"]
INSTALLATION = MANIFEST["installation_id"]


class SimulatedCrash(BaseException):
    """Unwinds like a killed process: no ``except Exception`` handler sees it."""


# =============================================================================
# Zero device actions
# =============================================================================


@pytest.fixture(autouse=True)
def device_guard(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record and refuse every outbound connection attempt during a test."""
    attempts: list[str] = []

    def refuse(name: str) -> Callable[..., Any]:
        def _refuse(*args: Any, **kwargs: Any) -> Any:
            attempts.append(name)
            raise AssertionError(f"device/network action attempted via {name}")

        return _refuse

    monkeypatch.setattr(socket.socket, "connect", refuse("socket.connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refuse("socket.connect_ex"))
    monkeypatch.setattr(socket.socket, "sendto", refuse("socket.sendto"))
    monkeypatch.setattr(socket, "create_connection", refuse("socket.create_connection"))
    monkeypatch.setattr(asyncio, "open_connection", refuse("asyncio.open_connection"))
    yield attempts
    assert attempts == [], f"device actions attempted: {attempts}"


def test_module_imports_no_network_or_device_code() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
    allowed = {
        "__future__",
        "collections",
        "contextlib",
        "dataclasses",
        "enum",
        "hashlib",
        "json",
        "os",
        "pathlib",
        "secrets",
        "stat",
        "sys",
        "time",
        "typing",
        "collections.abc",
        "_file_io",
        "_process_lock",
        ".multi_matrix_registry",
    }
    assert imported <= allowed, imported - allowed


# =============================================================================
# Synthetic generations
# =============================================================================


def manifest(**revisions: str) -> dict[str, Any]:
    """The fixture manifest with selected revision references changed."""
    doc = copy.deepcopy(MANIFEST)
    for record in doc["records"]:
        if record["name"] in revisions:
            record["revision"] = revisions[record["name"]]
    return doc


M0 = manifest(config="rev-config-0")
M1 = copy.deepcopy(MANIFEST)  # the published synthetic manifest
M2 = manifest(scenes="rev-scenes-9")
M_CHANGED = manifest(shortcuts="rev-shortcuts-4")


def candidate(generation_id: str, source: dict[str, Any], *, extra_device: bool = False) -> tuple[dict, list]:
    """Registry document and target catalog for one generation of bench-a."""
    base = REGISTRY_CASES["preserved_legacy_alias_spelling"]
    registry = copy.deepcopy(base["registry"])
    targets = copy.deepcopy(base["targets"])
    registry["migration"] = {"generation_id": generation_id, "source_digest": source_digest(source)}
    if extra_device:
        registry["devices"].append(
            {
                "device_id": "matrix-c",
                "model_id": "bk808",
                "lifecycle": "registered",
                "binding": None,
            }
        )
    for target in targets:
        target["generation_id"] = generation_id
    return registry, targets


def stage(store: GenerationStore, generation_id: str, source: dict[str, Any], **kw: Any) -> mm.StagedGeneration:
    registry, targets = candidate(generation_id, source, **kw)
    return store.stage(registry, targets, copy.deepcopy(source))


def reader(source: dict[str, Any]) -> Callable[[], dict[str, Any]]:
    return lambda: copy.deepcopy(source)


def publish(store: GenerationStore, generation_id: str, source: dict[str, Any], **kw: Any) -> mm.MigrationOutcome:
    stage(store, generation_id, source, **kw)
    outcome = store.activate(generation_id, reader(source))
    assert outcome.decision is MigrationDecision.ACTIVATE, outcome
    return outcome


def snapshot(root: Path) -> dict[str, str]:
    """SHA-256 of every file under the root (lock sidecars excluded)."""
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.name.endswith(".lock"):
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def pointer_bytes(store: GenerationStore) -> bytes:
    return store.pointer_path.read_bytes()


def identities(store: GenerationStore) -> tuple[Any, ...]:
    active = store.read_active()
    assert active is not None
    registry = active.registry
    return (
        registry.default_device_id,
        tuple((d.device_id, d.model_id, d.lifecycle) for d in registry.devices),
        registry.legacy_aliases,
        tuple((t.namespace, t.target_id, t.device_id) for t in active.targets),
    )


@pytest.fixture
def store(tmp_path: Path) -> GenerationStore:
    return GenerationStore(tmp_path / "installation", INSTALLATION)


# =============================================================================
# Canonical manifest
# =============================================================================


def test_canonical_manifest_matches_published_digest() -> None:
    assert source_digest(MANIFEST) == FIXTURE["synthetic_source_manifest_sha256"]
    shuffled = copy.deepcopy(MANIFEST)
    shuffled["records"].reverse()
    assert canonical_source_manifest(shuffled) == canonical_source_manifest(MANIFEST)
    assert not canonical_source_manifest(MANIFEST).endswith(b"\n")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["records"][0].update(secret="x"),
        lambda d: d.update(credentials={"password": "x"}),
        lambda d: d["records"].append(copy.deepcopy(d["records"][0])),
        lambda d: d["records"][0].update(revision=""),
        lambda d: d.update(installation_id="Bench A"),
        lambda d: d.update(records={}),
    ],
)
def test_manifest_is_closed_and_non_secret(mutate: Callable[[dict], None]) -> None:
    doc = copy.deepcopy(MANIFEST)
    mutate(doc)
    with pytest.raises(StageError) as info:
        source_digest(doc)
    assert info.value.code == "source_manifest_invalid"


# =============================================================================
# The seven published migration rows
# =============================================================================


def _row_ids() -> list[str]:
    return [case["id"] for case in MIGRATION_CASES]


def test_fixture_has_exactly_the_seven_published_rows() -> None:
    assert len(MIGRATION_CASES) == 7
    assert hashlib.sha1(b"blob %d\0" % FIXTURE_PATH.stat().st_size + FIXTURE_PATH.read_bytes()).hexdigest() == (
        "ead253c56bdf9d7f5c7aba6a267414a5359e2e16"
    )


@pytest.mark.parametrize("case", MIGRATION_CASES, ids=_row_ids())
def test_pure_decision_matches_row(case: dict[str, Any]) -> None:
    if case["event"] == "activate":
        decision = decide_activation(
            staged_complete=case["staged_complete"],
            expected_previous_matches=case["expected_previous_matches"],
            source_digest_matches=case["source_digest_matches"],
        )
    else:
        decision = decide_recovery(marker=case["marker"], source_digest_matches=case["source_digest_matches"])
    assert decision.value == case["expected"]["decision"]


def _run_row(case: dict[str, Any], store: GenerationStore) -> mm.MigrationOutcome:
    """Drive real temp-root storage into the row's state, then run its event."""
    active_id = case["active_generation_id"]
    candidate_id = case["candidate_generation_id"]
    if case["event"] == "activate":
        publish(store, "generation-0", M0)
        stage(store, candidate_id, M1, extra_device=True)
        if not case["expected_previous_matches"]:
            # Another writer publishes its own generation after we staged.
            publish(store, active_id, M2)
        if not case["staged_complete"]:
            (store.generation_dir(candidate_id) / "targets.json").unlink()
        assert store.read_active().generation_id == active_id
        source = M1 if case["source_digest_matches"] else M_CHANGED
        return store.activate(candidate_id, reader(source))

    if case["marker"] == "inactive":
        publish(store, active_id, M0)
        stage(store, candidate_id, M1, extra_device=True)
    else:
        publish(store, "generation-0", M0)
        publish(store, candidate_id, M1, extra_device=True)
    assert store.read_active().generation_id == active_id
    source = M1 if case["source_digest_matches"] else M_CHANGED
    return store.recover(reader(source))


@pytest.mark.parametrize("case", MIGRATION_CASES, ids=_row_ids())
def test_storage_transaction_matches_row(case: dict[str, Any], store: GenerationStore, device_guard: list[str]) -> None:
    outcome = _run_row(case, store)
    expected = case["expected"]
    assert outcome.decision.value == expected["decision"]
    assert outcome.active_generation_id == expected["active_generation_id"]
    active = store.read_active()
    assert active is not None and active.generation_id == expected["active_generation_id"]
    if "allocated_new_ids" in expected:
        assert outcome.allocated_new_ids == expected["allocated_new_ids"]
    assert len(device_guard) == expected["device_sends"] == 0


HELD_ROWS = [case for case in MIGRATION_CASES if case["expected"]["decision"] != "activate"]


@pytest.mark.parametrize("case", HELD_ROWS, ids=[case["id"] for case in HELD_ROWS])
def test_held_rows_never_change_the_active_install(case: dict[str, Any], store: GenerationStore) -> None:
    # Snapshot the root immediately before each event; the last one is the row's.
    before: dict[str, str] = {}

    def capture(method: Callable[..., mm.MigrationOutcome]) -> Callable[..., mm.MigrationOutcome]:
        def wrapper(*args: Any, **kwargs: Any) -> mm.MigrationOutcome:
            before.clear()
            before.update(snapshot(store.root))
            return method(*args, **kwargs)

        return wrapper

    store.activate = capture(store.activate)  # type: ignore[method-assign]
    store.recover = capture(store.recover)  # type: ignore[method-assign]
    _run_row(case, store)
    assert snapshot(store.root) == before


# =============================================================================
# Publication, preservation and the previous generation
# =============================================================================


def test_first_publication_and_successor_keep_previous_recoverable(store: GenerationStore) -> None:
    assert store.read_active() is None
    first = publish(store, "generation-0", M0)
    assert (first.active_generation_id, first.previous_generation_id, first.allocated_new_ids) == (
        "generation-0",
        None,
        1,
    )
    gen0_files = {k: v for k, v in snapshot(store.root).items() if k.startswith("generations/generation-0/")}
    before_ids = identities(store)

    second = publish(store, "generation-1", M1, extra_device=True)
    assert second.previous_generation_id == "generation-0"
    after = store.read_active()
    assert after is not None and after.previous_generation_id == "generation-0"
    # Previous generation: byte-identical and still verifiable.
    assert {k: v for k, v in snapshot(store.root).items() if k.startswith("generations/generation-0/")} == gen0_files
    previous = store.read_generation("generation-0")
    assert previous.source_digest == source_digest(M0)
    # Default, aliases and references are carried over unchanged.
    default, devices, aliases, targets = identities(store)
    assert (default, aliases, targets) == (before_ids[0], before_ids[2], before_ids[3])
    assert set(before_ids[1]) < set(devices)
    assert [a.external_id for a in aliases] == ["Scene_OLD.7", "user.AB09"]


def test_pointer_is_the_committed_marker(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    pointer = json.loads(pointer_bytes(store))
    assert pointer["generation_id"] == "generation-0"
    assert pointer["source_digest"] == source_digest(M0)
    active = store.read_active()
    assert active is not None and active.registry.migration.generation_id == "generation-0"
    assert active.registry.migration.source_digest == pointer["source_digest"]


def _with_registry(
    generation_id: str, source: dict[str, Any], edit: Callable[[dict, list], object]
) -> tuple[dict, list]:
    registry, targets = candidate(generation_id, source)
    edit(registry, targets)
    return registry, targets


def _retarget_alias(registry: dict, targets: list) -> None:
    # A valid catalog, but the original alias now names a different target.
    registry["legacy_aliases"][0].update(target_id="scene-8")
    targets.append({**targets[0], "target_id": "scene-8"})


PRESERVATION_EDITS: dict[str, Callable[[dict, list], object]] = {
    "default_changed": lambda r, t: r.update(default_device_id="matrix-b"),
    "default_cleared": lambda r, t: r.update(default_device_id=None),
    "device_dropped": lambda r, t: r["devices"].pop(1),
    "model_changed": lambda r, t: r["devices"][1].update(model_id="bk808"),
    "alias_dropped": lambda r, t: r["legacy_aliases"].pop(1),
    "alias_retargeted": _retarget_alias,
    "alias_spelling_folded": lambda r, t: r["legacy_aliases"][0].update(external_id="scene_old.7"),
}


@pytest.mark.parametrize("name", sorted(PRESERVATION_EDITS))
def test_preservation_violations_are_never_staged(store: GenerationStore, name: str) -> None:
    publish(store, "generation-0", M0)
    before = snapshot(store.root)
    registry, targets = _with_registry("generation-1", M1, PRESERVATION_EDITS[name])
    with pytest.raises(StageError) as info:
        store.stage(registry, targets, copy.deepcopy(M1))
    assert info.value.code == "preservation_violation"
    assert snapshot(store.root) == before


def test_tombstone_is_never_resurrected(store: GenerationStore) -> None:
    base = REGISTRY_CASES["tombstone_keeps_default_and_aliases"]
    registry = copy.deepcopy(base["registry"])
    targets = copy.deepcopy(base["targets"])
    installation = registry["installation_id"]
    store = GenerationStore(store.root, installation)
    src0 = {**copy.deepcopy(M0), "installation_id": installation}
    registry["migration"] = {"generation_id": "generation-0", "source_digest": source_digest(src0)}
    for target in targets:
        target["generation_id"] = "generation-0"
    store.stage(copy.deepcopy(registry), copy.deepcopy(targets), src0)
    assert store.activate("generation-0", reader(src0)).decision is MigrationDecision.ACTIVATE

    tomb = next(d for d in registry["devices"] if d["lifecycle"] == "tombstoned")
    src1 = {**copy.deepcopy(M1), "installation_id": installation}
    registry["migration"] = {"generation_id": "generation-1", "source_digest": source_digest(src1)}
    tomb.update(lifecycle="registered", binding={"kind": "operator", "evidence_id": "replacement-evidence"})
    for target in targets:
        target["generation_id"] = "generation-1"
    with pytest.raises(StageError) as info:
        store.stage(registry, targets, src1)
    assert info.value.code == "preservation_violation"


@pytest.mark.parametrize(
    ("edit", "code"),
    [
        (lambda r, t, s: r["devices"].append(copy.deepcopy(r["devices"][0])), "registry_invalid"),
        (lambda r, t, s: r["migration"].update(source_digest="0" * 64), "marker_mismatch"),
        (
            lambda r, t, s: (r.update(migration=None), [x.update(generation_id=None) for x in t]),
            "marker_missing",
        ),
        (lambda r, t, s: t[0].update(generation_id="generation-0"), "registry_invalid"),
        (lambda r, t, s: t.append({**t[0], "target_id": "orphan", "generation_id": "generation-9"}), "catalog_scope"),
        (lambda r, t, s: t.append({**t[0], "target_id": "orphan", "device_id": "matrix-z"}), "catalog_reference"),
        (lambda r, t, s: s.update(installation_id="bench-b"), "installation_mismatch"),
    ],
    ids=[
        "duplicate_device",
        "marker_digest",
        "marker_missing",
        "alias_target_other_generation",
        "catalog_other_generation",
        "catalog_unknown_owner",
        "manifest_other_installation",
    ],
)
def test_invalid_candidates_are_refused_before_any_write(
    store: GenerationStore, edit: Callable[[dict, list, dict], None], code: str
) -> None:
    publish(store, "generation-0", M0)
    before = snapshot(store.root)
    registry, targets = candidate("generation-1", M1)
    source = copy.deepcopy(M1)
    edit(registry, targets, source)
    with pytest.raises(StageError) as info:
        store.stage(registry, targets, source)
    assert info.value.code == code
    assert snapshot(store.root) == before


def test_generation_ids_are_immutable(store: GenerationStore) -> None:
    stage(store, "generation-0", M0)
    again = stage(store, "generation-0", M0)  # identical content is idempotent
    assert again.generation_id == "generation-0"
    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0, extra_device=True)
    assert info.value.code == "generation_conflict"


# =============================================================================
# Crash, lost acknowledgement and pointer-write failure
# =============================================================================


def _fail_replace_once(monkeypatch: pytest.MonkeyPatch, *, after: bool, exc: BaseException) -> None:
    """Fail the pointer's confined replace once, before or after it really happens."""
    real_rename = _file_io.ConfinedStorage.rename

    def fake_rename(self: _file_io.ConfinedStorage, src: Any, dst: Any, **kwargs: Any) -> Any:
        if not kwargs.get("replace") or _file_io.member_parts(dst)[-1] != ACTIVE_POINTER_NAME:
            return real_rename(self, src, dst, **kwargs)
        monkeypatch.setattr(_file_io.ConfinedStorage, "rename", real_rename)
        if after:
            real_rename(self, src, dst, **kwargs)
        raise exc

    monkeypatch.setattr(_file_io.ConfinedStorage, "rename", fake_rename)


def test_crash_before_publish_keeps_old_generation(store: GenerationStore, monkeypatch: pytest.MonkeyPatch) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1, extra_device=True)
    before_pointer = pointer_bytes(store)
    _fail_replace_once(monkeypatch, after=False, exc=SimulatedCrash())
    with pytest.raises(SimulatedCrash):
        store.activate("generation-1", reader(M1))
    assert pointer_bytes(store) == before_pointer
    assert not [p for p in store.root.iterdir() if p.name.endswith(".tmp")]

    # "Restart": recovery holds the old generation and never auto-publishes.
    outcome = store.recover(reader(M1))
    assert (outcome.decision, outcome.active_generation_id, outcome.candidate_generation_id) == (
        MigrationDecision.HOLD_PRIOR_GENERATION,
        "generation-0",
        "generation-1",
    )
    assert pointer_bytes(store) == before_pointer
    # A fresh, explicit activation of the same sealed candidate then succeeds.
    assert store.activate("generation-1", reader(M1)).decision is MigrationDecision.ACTIVATE


def test_crash_during_source_recheck_keeps_old_generation(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before = snapshot(store.root)

    def crash() -> dict[str, Any]:
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        store.activate("generation-1", crash)
    assert snapshot(store.root) == before
    # The lock was released with the "process".
    assert store.activate("generation-1", reader(M1)).decision is MigrationDecision.ACTIVATE


def test_lost_ack_after_publish_replays_exact_generation(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1, extra_device=True)
    _fail_replace_once(monkeypatch, after=True, exc=SimulatedCrash())
    with pytest.raises(SimulatedCrash):
        store.activate("generation-1", reader(M1))  # published, acknowledgement lost
    committed = identities(store)
    committed_files = snapshot(store.root)

    recovered = store.recover(reader(M1))
    assert (recovered.decision, recovered.active_generation_id, recovered.allocated_new_ids) == (
        MigrationDecision.REUSE_EXACT_GENERATION,
        "generation-1",
        0,
    )
    assert recovered.previous_generation_id == "generation-0"

    # Replaying the activation itself returns the same generation.
    replay = store.activate("generation-1", reader(M1))
    assert (replay.decision, replay.active_generation_id, replay.allocated_new_ids) == (
        MigrationDecision.REUSE_EXACT_GENERATION,
        "generation-1",
        0,
    )
    # Re-running the planner for the same source with a fresh ID allocates nothing.
    rerun = stage(store, "generation-3", M1, extra_device=True)
    assert rerun.replay and rerun.generation_id == "generation-1"
    assert store.activate(rerun.generation_id, reader(M1)).decision is MigrationDecision.REUSE_EXACT_GENERATION
    assert not store.generation_dir("generation-3").exists()
    assert identities(store) == committed
    assert snapshot(store.root) == committed_files


@pytest.mark.parametrize("error", [errno.EIO, errno.ENOSPC])
def test_pointer_write_failure_holds_prior_generation(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before = snapshot(store.root)
    _fail_replace_once(monkeypatch, after=False, exc=OSError(error, os.strerror(error)))
    outcome = store.activate("generation-1", reader(M1))
    assert (outcome.decision, outcome.active_generation_id, outcome.reason) == (
        MigrationDecision.HOLD_PRIOR_GENERATION,
        "generation-0",
        "publish_failed",
    )
    assert snapshot(store.root) == before
    assert store.read_active().generation_id == "generation-0"


def test_failure_reported_after_successful_replace_trusts_disk(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    _fail_replace_once(monkeypatch, after=True, exc=OSError(errno.EIO, "late error"))
    outcome = store.activate("generation-1", reader(M1))
    assert (outcome.decision, outcome.active_generation_id) == (MigrationDecision.ACTIVATE, "generation-1")


def test_interrupted_staging_is_never_read_and_is_reported(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    leftover = store.root / STAGING_DIRNAME / "generation-1.deadbeefdeadbeef"
    leftover.mkdir(parents=True)
    (leftover / "registry.json").write_bytes(b"{")
    outcome = store.recover(reader(M0))
    assert outcome.decision is MigrationDecision.REUSE_EXACT_GENERATION
    assert outcome.stale_staging == ("generation-1.deadbeefdeadbeef",)
    assert leftover.exists()  # never deleted by guesswork
    assert store.activate("generation-1", reader(M1)).reason == "candidate_incomplete"


@pytest.mark.parametrize("damage", ["seal", "registry", "targets_bytes"])
def test_incomplete_candidate_holds(store: GenerationStore, damage: str) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    directory = store.generation_dir("generation-1")
    if damage == "seal":
        (directory / "seal.json").unlink()
    elif damage == "registry":
        (directory / "registry.json").unlink()
    else:
        (directory / "targets.json").write_bytes(b"[]")
    before = snapshot(store.root)
    outcome = store.activate("generation-1", reader(M1))
    assert (outcome.decision, outcome.reason) == (MigrationDecision.HOLD_PRIOR_GENERATION, "candidate_incomplete")
    assert snapshot(store.root) == before


# =============================================================================
# Inconsistent committed marker
# =============================================================================


@pytest.mark.parametrize(
    "tamper",
    ["pointer_digest", "pointer_previous", "generation_bytes", "future_format", "foreign_installation", "garbage"],
)
def test_inconsistent_committed_marker_holds_for_reconciliation(store: GenerationStore, tamper: str) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    pointer = json.loads(pointer_bytes(store))
    if tamper == "pointer_digest":
        pointer["source_digest"] = source_digest(M1)
    elif tamper == "pointer_previous":
        pointer["previous_generation_id"] = "generation-9"
    elif tamper == "future_format":
        pointer["format"] = 2
    elif tamper == "foreign_installation":
        pointer["installation_id"] = "bench-b"
    if tamper == "generation_bytes":
        (store.generation_dir("generation-0") / "registry.json").write_bytes(b'{"tampered": true}')
    elif tamper == "garbage":
        store.pointer_path.write_bytes(b"\xff not json")
    else:
        store.pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
    before = snapshot(store.root)

    recovered = store.recover(reader(M0))
    assert recovered.decision is MigrationDecision.HOLD_FOR_RECONCILIATION
    activated = store.activate("generation-1", reader(M1))
    assert activated.decision is MigrationDecision.HOLD_FOR_RECONCILIATION
    assert activated.allocated_new_ids == 0
    assert snapshot(store.root) == before  # never repaired or overwritten in place
    with pytest.raises(ValueError):
        store.read_active()
    with pytest.raises(StageError) as info:
        stage(store, "generation-2", M2)
    assert info.value.code == "active_inconsistent"


def test_committed_source_changed_activation_holds_for_reconciliation(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    outcome = store.activate("generation-0", reader(M_CHANGED))
    assert (outcome.decision, outcome.allocated_new_ids) == (MigrationDecision.HOLD_FOR_RECONCILIATION, 0)


def test_recovery_with_nothing_published(store: GenerationStore) -> None:
    outcome = store.recover(reader(M1))
    assert (outcome.decision, outcome.active_generation_id) == (MigrationDecision.HOLD_PRIOR_GENERATION, None)
    stage(store, "generation-0", M0)
    outcome = store.recover(reader(M1))
    assert (outcome.decision, outcome.reason) == (MigrationDecision.HOLD_PRIOR_GENERATION, "no_active_generation")
    assert not store.pointer_path.exists()


# =============================================================================
# Competing writers
# =============================================================================


def test_competing_writer_during_recheck_holds(store: GenerationStore) -> None:
    """Writer B arrives while A holds the lock inside its authoritative recheck."""
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    stage(store, "generation-2", M2)
    other = GenerationStore(store.root, INSTALLATION)
    inner: list[mm.MigrationOutcome] = []

    def source_for_a() -> dict[str, Any]:
        inner.append(other.activate("generation-2", reader(M2)))
        inner.append(other.recover(reader(M2)))
        return copy.deepcopy(M1)

    outcome = store.activate("generation-1", source_for_a)
    assert outcome.decision is MigrationDecision.ACTIVATE
    assert [(o.decision, o.reason, o.active_generation_id) for o in inner] == [
        (MigrationDecision.HOLD_PRIOR_GENERATION, "competing_writer", "generation-0"),
        (MigrationDecision.HOLD_PRIOR_GENERATION, "competing_writer", "generation-0"),
    ]
    # B's later attempt sees that its expected previous generation moved.
    late = other.activate("generation-2", reader(M2))
    assert (late.decision, late.reason, late.active_generation_id) == (
        MigrationDecision.HOLD_PRIOR_GENERATION,
        "expected_previous_changed",
        "generation-1",
    )


def test_concurrent_activations_publish_exactly_one(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    stage(store, "generation-2", M2)
    barrier = threading.Barrier(2)
    results: dict[str, mm.MigrationOutcome] = {}
    errors: list[BaseException] = []

    def run(generation_id: str, source: dict[str, Any]) -> None:
        try:
            writer = GenerationStore(store.root, INSTALLATION)
            barrier.wait(timeout=10)
            results[generation_id] = writer.activate(generation_id, reader(source))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=("generation-1", M1)),
        threading.Thread(target=run, args=("generation-2", M2)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    decisions = sorted(o.decision.value for o in results.values())
    assert decisions == ["activate", "hold_prior_generation"]
    winner = next(g for g, o in results.items() if o.decision is MigrationDecision.ACTIVATE)
    loser = next(o for o in results.values() if o.decision is not MigrationDecision.ACTIVATE)
    assert loser.reason in {"competing_writer", "expected_previous_changed"}
    assert store.read_active().generation_id == winner
    assert store.read_active().previous_generation_id == "generation-0"


def test_store_never_writes_outside_its_root(tmp_path: Path, store: GenerationStore) -> None:
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    publish(store, "generation-0", M0)
    publish(store, "generation-1", M1)
    store.recover(reader(M1))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["installation", "sibling"]
    assert not any(sibling.iterdir())
    names = {p.name for p in store.root.iterdir()}
    assert names <= {
        ACTIVE_POINTER_NAME,
        f".{ACTIVE_POINTER_NAME}.lock",
        GENERATIONS_DIRNAME,
        STAGING_DIRNAME,
        LOCK_NAME,
    }


def test_recovery_marker_vocabulary_covers_rows() -> None:
    assert {c["marker"] for c in MIGRATION_CASES if c["event"] == "recover"} <= {m.value for m in RecoveryMarker}


# =============================================================================
# A present pointer is never "absent"
# =============================================================================


@pytest.mark.parametrize(
    "content",
    [b"null", b" null\n", b"", b"[]", b"{}", b'"generation-0"', b"0", b"\xef\xbb\xbfnull", b"[" * 100_000],
    ids=["null", "null_whitespace", "empty", "array", "empty_object", "string", "number", "bom_null", "deep"],
)
@pytest.mark.parametrize("published", [True, False], ids=["after_publish", "never_published"])
def test_present_malformed_pointer_holds_and_preserves_everything(
    store: GenerationStore, content: bytes, published: bool
) -> None:
    if published:
        publish(store, "generation-0", M0)
        stage(store, "generation-1", M1)
        candidate_id = "generation-1"
    else:
        stage(store, "generation-0", M0)  # base None: a "missing" pointer would publish it
        candidate_id = "generation-0"
    store.pointer_path.write_bytes(content)
    before = tree(store.root)

    activated = store.activate(candidate_id, reader(M1 if published else M0))
    assert (activated.decision, activated.allocated_new_ids) == (MigrationDecision.HOLD_FOR_RECONCILIATION, 0)
    assert activated.reason in {"pointer_unreadable", "pointer_unrecognised"}
    recovered = store.recover(reader(M0))
    assert recovered.decision is MigrationDecision.HOLD_FOR_RECONCILIATION
    with pytest.raises(StageError) as info:
        stage(store, "generation-2", M2)
    assert info.value.code == "active_inconsistent"
    with pytest.raises(ValueError):
        store.read_active()
    assert store.pointer_path.read_bytes() == content  # never overwritten or repaired
    assert tree(store.root) == before


def test_absent_pointer_still_means_nothing_published(store: GenerationStore) -> None:
    stage(store, "generation-0", M0)
    assert not store.pointer_path.exists()
    assert store.read_active() is None
    assert store.activate("generation-0", reader(M0)).decision is MigrationDecision.ACTIVATE


# =============================================================================
# Containment: links, reparse points and lock paths
# =============================================================================

WITNESS_BYTES = b"synthetic confinement witness; must never change\n"


def is_link(st: os.stat_result) -> bool:
    """Independent of the module under test: a symlink or any Windows reparse point."""
    return stat.S_ISLNK(st.st_mode) or bool((getattr(st, "st_file_attributes", 0) or 0) & 0x400)


def tree(root: Path) -> dict[str, str]:
    """Every entry under ``root`` without following links: file hash, "dir" or "link"."""
    result: dict[str, str] = {}

    def walk(directory: Path, prefix: str) -> None:
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            st = os.lstat(entry.path)
            name = prefix + entry.name
            if is_link(st):
                result[name] = "link"
            elif stat.S_ISDIR(st.st_mode):
                result[name] = "dir"
                walk(Path(entry.path), name + "/")
            else:
                result[name] = hashlib.sha256(Path(entry.path).read_bytes()).hexdigest()

    if root.is_dir() and not is_link(os.lstat(root)):
        walk(root, "")
    return result


@pytest.fixture
def witness(tmp_path: Path) -> Path:
    """A synthetic directory outside the store that no operation may touch."""
    directory = tmp_path / "witness"
    directory.mkdir()
    (directory / "keep.txt").write_bytes(WITNESS_BYTES)
    return directory


@pytest.fixture
def links() -> Iterator[Callable[[Path, Path], None]]:
    """Create a directory link (junction on Windows); removed, never followed, at teardown."""
    made: list[Path] = []

    def make(link: Path, target: Path) -> None:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
        made.append(link)

    yield make
    for link in reversed(made):
        if os.path.lexists(link):
            (os.rmdir if sys.platform == "win32" else os.unlink)(link)


def file_symlink_or_skip(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:  # Windows without the symlink privilege
        pytest.skip(f"file symlinks unavailable here: {exc}")


def assert_held_unsafe(outcome: mm.MigrationOutcome) -> None:
    assert (outcome.decision, outcome.reason, outcome.allocated_new_ids) == (
        MigrationDecision.HOLD_FOR_RECONCILIATION,
        "unsafe_storage",
        0,
    )


@pytest.mark.parametrize("name", [LOCK_NAME, f".{ACTIVE_POINTER_NAME}.lock", ACTIVE_POINTER_NAME])
def test_hard_linked_lock_or_pointer_path_is_refused_before_mutation(
    store: GenerationStore, witness: Path, name: str
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    target = witness / "keep.txt"
    managed = store.root / name
    if managed.exists():
        managed.unlink()
    os.link(target, managed)  # the lock would truncate and rewrite this file
    before_root, before_witness = tree(store.root), tree(witness)

    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    assert_held_unsafe(store.recover(reader(M1)))
    assert target.read_bytes() == WITNESS_BYTES
    assert tree(witness) == before_witness
    assert tree(store.root) == before_root


@pytest.mark.parametrize("name", [LOCK_NAME, ACTIVE_POINTER_NAME])
def test_symlinked_lock_or_pointer_path_is_refused_before_mutation(
    store: GenerationStore, witness: Path, name: str
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    managed = store.root / name
    if managed.exists():
        managed.unlink()
    file_symlink_or_skip(managed, witness / "keep.txt")
    before_root, before_witness = tree(store.root), tree(witness)

    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    assert_held_unsafe(store.recover(reader(M1)))
    assert tree(witness) == before_witness
    assert tree(store.root) == before_root


@pytest.mark.parametrize("linked", ["root", GENERATIONS_DIRNAME, STAGING_DIRNAME])
def test_linked_store_directory_is_refused_before_mutation(
    tmp_path: Path, witness: Path, links: Callable[[Path, Path], None], linked: str
) -> None:
    store = GenerationStore(tmp_path / "installation", INSTALLATION)
    if linked == "root":
        links(store.root, witness)
    else:
        store.root.mkdir()
        links(store.root / linked, witness)
    before_witness = tree(witness)
    before_root = tree(store.root)

    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0)
    assert info.value.code == "unsafe_storage"
    assert_held_unsafe(store.activate("generation-0", reader(M0)))
    assert_held_unsafe(store.recover(reader(M0)))
    if linked == "root":
        with pytest.raises(ValueError, match="unsafe_storage"):
            store.read_active()
    else:
        assert store.read_active() is None  # no pointer: nothing is read through the link
    assert tree(witness) == before_witness  # nothing created, locked or written through the link
    assert tree(store.root) == before_root


def test_linked_generation_is_never_read_or_published(
    tmp_path: Path, store: GenerationStore, witness: Path, links: Callable[[Path, Path], None]
) -> None:
    # A byte-identical, valid generation that lives outside the store.
    foreign = GenerationStore(tmp_path / "foreign", INSTALLATION)
    publish(foreign, "generation-0", M0)
    stage(foreign, "generation-1", M1)
    publish(store, "generation-0", M0)
    links(store.root / GENERATIONS_DIRNAME / "generation-1", foreign.generation_dir("generation-1"))
    before_root, before_foreign = tree(store.root), tree(foreign.root)

    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    recovered = store.recover(reader(M1))
    assert (recovered.decision, recovered.reason) == (MigrationDecision.HOLD_FOR_RECONCILIATION, "unsafe_storage")
    with pytest.raises(ValueError, match="unsafe_storage"):
        store.read_generation("generation-1")
    with pytest.raises(StageError) as info:
        stage(store, "generation-1", M1)
    assert info.value.code == "unsafe_storage"
    assert store.read_active().generation_id == "generation-0"
    assert tree(store.root) == before_root
    assert tree(foreign.root) == before_foreign


def test_hard_linked_member_makes_the_active_generation_unsafe(store: GenerationStore, witness: Path) -> None:
    publish(store, "generation-0", M0)
    member = store.generation_dir("generation-0") / "registry.json"
    os.link(member, witness / "alias.json")  # now the member has a second name outside the store
    before_root, before_witness = tree(store.root), tree(witness)
    with pytest.raises(ValueError, match="unsafe_storage"):
        store.read_active()
    assert_held_unsafe(store.recover(reader(M0)))
    assert tree(store.root) == before_root
    assert tree(witness) == before_witness


def test_link_swapped_in_during_a_read_is_detected(
    tmp_path: Path, store: GenerationStore, links: Callable[[Path, Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A swap between the no-follow check and the open is refused by the capability's walk."""
    foreign = GenerationStore(tmp_path / "foreign", INSTALLATION)
    publish(foreign, "generation-0", M0)
    stage(foreign, "generation-1", M1)  # byte-identical to the store's own candidate
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before_pointer, before_foreign = pointer_bytes(store), tree(foreign.root)
    real_open = mm._open_for_read
    aside = tmp_path / "aside"

    def swapping_open(storage: _file_io.ConfinedStorage, parts: tuple[str, ...]) -> int:
        if not aside.exists() and parts == (GENERATIONS_DIRNAME, "generation-1", "seal.json"):
            os.rename(store.generation_dir("generation-1"), aside)
            links(store.generation_dir("generation-1"), foreign.generation_dir("generation-1"))
        return real_open(storage, parts)

    monkeypatch.setattr(mm, "_open_for_read", swapping_open)
    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    assert aside.exists()
    assert pointer_bytes(store) == before_pointer
    assert tree(foreign.root) == before_foreign


@pytest.mark.parametrize("generation_id", ["nul", "con", "com1", "lpt9"])
def test_device_name_generation_ids_are_refused(store: GenerationStore, generation_id: str) -> None:
    with pytest.raises(StageError) as info:
        stage(store, generation_id, M0)
    assert info.value.code == "unsafe_storage"
    assert not store.root.exists()
    with pytest.raises(ValueError):
        store.generation_dir(generation_id)


def _stat(mode: int, *, ino: int = 7, dev: int = 3, nlink: int = 1, uid: int = 1000) -> os.stat_result:
    return os.stat_result((mode, ino, dev, nlink, uid, 1000, 0, 0, 0, 0))


@pytest.mark.parametrize(
    ("st", "kind", "expected"),
    [
        (_stat(stat.S_IFDIR | 0o755), "dir", None),
        (_stat(stat.S_IFREG | 0o644), "file", None),
        (_stat(stat.S_IFLNK | 0o777), "dir", "is a link or reparse point"),
        (_stat(stat.S_IFREG | 0o644), "dir", "is not a directory"),
        (_stat(stat.S_IFIFO | 0o644), "file", "is not a regular file"),
        (_stat(stat.S_IFREG | 0o644, nlink=2), "file", "has other hard links"),
        (_stat(stat.S_IFDIR | 0o755, ino=0), "dir", "has no stable file identity"),
        (_stat(stat.S_IFDIR | 0o755, dev=4), "dir", "is on another device or mount"),
        (_stat(stat.S_IFDIR | 0o755, uid=0), "dir", "is owned by another account"),
        (_stat(stat.S_IFDIR | 0o775), "dir", "is writable by group or others"),
        (_stat(stat.S_IFDIR | 0o757), "dir", "is writable by group or others"),
    ],
)
def test_plain_entry_rule(st: os.stat_result, kind: str, expected: str | None) -> None:
    assert mm._unsafe_reason(st, kind, root_dev=3, owner_uid=1000) == expected


# =============================================================================
# An existing inactive generation is replayed only after complete verification
# =============================================================================


def _damage(directory: Path, damage: str) -> None:
    if damage == "registry_missing":
        (directory / "registry.json").unlink()
    elif damage == "manifest_missing":
        (directory / "source_manifest.json").unlink()
    elif damage == "targets_tampered":
        (directory / "targets.json").write_bytes(b"[]")
    elif damage == "registry_tampered":
        (directory / "registry.json").write_bytes((directory / "registry.json").read_bytes() + b" ")
    elif damage == "extra_member":
        (directory / "notes.txt").write_bytes(b"synthetic extra member")
    elif damage == "extra_directory":
        (directory / "nested").mkdir()
    elif damage == "seal_missing":
        (directory / "seal.json").unlink()
    else:  # pragma: no cover
        raise AssertionError(damage)


@pytest.mark.parametrize(
    "damage",
    [
        "registry_missing",
        "manifest_missing",
        "targets_tampered",
        "registry_tampered",
        "extra_member",
        "extra_directory",
        "seal_missing",
    ],
)
def test_existing_generation_replay_requires_complete_verification(store: GenerationStore, damage: str) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1, extra_device=True)
    _damage(store.generation_dir("generation-1"), damage)
    before = tree(store.root)

    with pytest.raises(StageError) as info:
        stage(store, "generation-1", M1, extra_device=True)  # the identical intent, replayed
    assert info.value.code == "generation_inconsistent"
    assert tree(store.root) == before  # no repair, no staging copy, no write
    outcome = store.activate("generation-1", reader(M1))
    assert (outcome.decision, outcome.reason) == (MigrationDecision.HOLD_PRIOR_GENERATION, "candidate_incomplete")
    assert store.read_active().generation_id == "generation-0"
    assert tree(store.root) == before


def test_self_consistent_but_semantically_invalid_generation_is_never_published(store: GenerationStore) -> None:
    """Hashes and seal agree, but the stored catalog breaks the generation's semantic rules."""
    publish(store, "generation-0", M0)
    registry, targets = candidate("generation-1", M1)
    targets.append({**targets[0], "target_id": "orphan", "generation_id": "generation-9"})
    files = {
        "source_manifest.json": canonical_source_manifest(M1),
        "registry.json": mm._canonical_json(registry),
        "targets.json": mm._canonical_json(targets),
    }
    seal = {
        "format": 1,
        "installation_id": INSTALLATION,
        "generation_id": "generation-1",
        "source_digest": source_digest(M1),
        "base_generation_id": "generation-0",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    }
    directory = store.generation_dir("generation-1")
    directory.mkdir()
    for name, data in {**files, "seal.json": mm._canonical_json(seal)}.items():
        (directory / name).write_bytes(data)
    before = tree(store.root)

    with pytest.raises(ValueError, match="generation_invalid"):
        store.read_generation("generation-1")
    outcome = store.activate("generation-1", reader(M1))
    assert (outcome.decision, outcome.reason) == (MigrationDecision.HOLD_PRIOR_GENERATION, "candidate_incomplete")
    recovered = store.recover(reader(M1))
    assert (recovered.decision, recovered.reason, recovered.candidate_generation_id) == (
        MigrationDecision.HOLD_FOR_RECONCILIATION,
        "committed_source_changed",
        None,
    )
    assert store.read_active().generation_id == "generation-0"
    assert tree(store.root) == before


def test_verified_existing_generation_replay_still_succeeds(store: GenerationStore) -> None:
    publish(store, "generation-0", M0)
    first = stage(store, "generation-1", M1, extra_device=True)
    before = tree(store.root)
    again = stage(store, "generation-1", M1, extra_device=True)
    assert again == first and not again.replay
    assert tree(store.root) == before


# =============================================================================
# One confinement capability for every migration mutation (_file_io.ConfinedStorage)
# =============================================================================
#
# Every fixture below is synthetic and lives under pytest's ``tmp_path``. The
# "witness" directory stands for anything outside the store: no refused
# operation may create, write, lock or remove anything in it.


@pytest.fixture
def bound(tmp_path: Path) -> Iterator[ConfinedStorage]:
    # 0o755: on Linux every mutation needs a directory only the user can change.
    with ConfinedStorage(tmp_path / "bound", create=True, mode=0o755) as storage:
        yield storage


def _guard_path_mutations(m: pytest.MonkeyPatch, root: Path) -> list[str]:
    """Refuse every path-based mutation that is not made relative to an open directory handle.

    Allowed: the creation of the store root itself (the capability's binding
    step), read-only opens, wrapping an already-open descriptor, and POSIX
    ``*at`` calls (``dir_fd``/``src_dir_fd``).
    On Windows the capability makes none of these calls for members at all.
    """
    violations: list[str] = []
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def has_dir_fd(args: tuple, kwargs: dict) -> bool:
        return kwargs.get("dir_fd") is not None

    rules: dict[tuple[Any, str], Callable[[tuple, dict], bool]] = {
        (os, "mkdir"): lambda a, k: has_dir_fd(a, k) or os.fspath(a[0]) == os.fspath(root),
        (os, "makedirs"): lambda a, k: False,
        (os, "rename"): lambda a, k: k.get("src_dir_fd") is not None and k.get("dst_dir_fd") is not None,
        (os, "replace"): lambda a, k: k.get("src_dir_fd") is not None and k.get("dst_dir_fd") is not None,
        (os, "unlink"): has_dir_fd,
        (os, "remove"): has_dir_fd,
        (os, "rmdir"): has_dir_fd,
        (os, "link"): lambda a, k: False,
        (os, "symlink"): lambda a, k: False,
        (os, "open"): lambda a, k: has_dir_fd(a, k) or not ((a[1] if len(a) > 1 else k.get("flags", 0)) & write_flags),
        (builtins, "open"): lambda a, k: (
            isinstance(a[0], int) or not set(str(a[1] if len(a) > 1 else "r")) & set("wax+")
        ),
        (io, "open"): lambda a, k: isinstance(a[0], int) or not set(str(a[1] if len(a) > 1 else "r")) & set("wax+"),
        (tempfile, "mkstemp"): lambda a, k: False,
        (shutil, "rmtree"): lambda a, k: False,
    }
    # The capability asks the OS whether a call supports dir_fd by function identity
    # (``os.mkdir in os.supports_dir_fd``); a wrapper never is. Each wrapper below is
    # given exactly the real function's membership, read from the real sets, so the
    # capability's own check still decides and still refuses where the OS lacks it.
    capability_sets = ("supports_dir_fd", "supports_fd", "supports_follow_symlinks")
    capabilities = {attr: set(getattr(os, attr)) for attr in capability_sets}
    mirrored = {attr: set(real_set) for attr, real_set in capabilities.items()}
    for (owner, name), allow in rules.items():
        real = getattr(owner, name)

        def wrapper(*args: Any, _real: Any = real, _allow: Any = allow, _name: str = name, **kwargs: Any) -> Any:
            if not _allow(args, kwargs):
                violations.append(f"{_name}{args!r}")
                raise AssertionError(f"path-based mutation outside the capability: {_name}{args!r}")
            return _real(*args, **kwargs)

        m.setattr(owner, name, wrapper)
        for attr, real_set in capabilities.items():
            if real in real_set:
                mirrored[attr].add(wrapper)
    for attr, capability in mirrored.items():
        m.setattr(os, attr, capability)
    return violations


def test_every_migration_mutation_goes_through_the_capability(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directory/file/lock creation, staged install, publication and cleanup all use one capability."""
    used: collections.Counter[str] = collections.Counter()
    with monkeypatch.context() as m:
        for name in ("_os_open_file", "_os_mkdir", "_os_rename", "_os_remove"):
            real = getattr(_file_io, name)

            def counted(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
                used[_name] += 1
                return _real(*args, **kwargs)

            m.setattr(_file_io, name, counted)
        violations = _guard_path_mutations(m, store.root)

        publish(store, "generation-0", M0)  # creates the root, directories, files, lock, pointer
        publish(store, "generation-1", M1)  # a successor
        assert store.recover(reader(M1)).decision is MigrationDecision.REUSE_EXACT_GENERATION
        stage(store, "generation-2", M2)
        assert store.activate("generation-2", reader(M1)).reason == "source_changed"

        # Rollback/cleanup: the staged install fails after every staged file was written.
        real_rename = _file_io.ConfinedStorage.rename

        def failing_install(self: ConfinedStorage, src: Any, dst: Any, **kwargs: Any) -> Any:
            if _file_io.member_parts(src)[0] == STAGING_DIRNAME:
                raise SimulatedCrash()
            return real_rename(self, src, dst, **kwargs)

        m.setattr(_file_io.ConfinedStorage, "rename", failing_install)
        registry, targets = candidate("generation-3", M_CHANGED, extra_device=True)
        with pytest.raises(SimulatedCrash):
            store.stage(registry, targets, copy.deepcopy(M_CHANGED))

    assert violations == []
    assert used["_os_open_file"] and used["_os_mkdir"] and used["_os_rename"] and used["_os_remove"], used
    assert sorted(os.listdir(store.root / STAGING_DIRNAME)) == []  # the failed staging was removed
    assert not (store.root / GENERATIONS_DIRNAME / "generation-3").exists()
    assert store.read_active().generation_id == "generation-1"


def test_capability_stays_bound_to_the_verified_root(
    tmp_path: Path, witness: Path, links: Callable[[Path, Path], None]
) -> None:
    """A path inspected earlier authorizes nothing: after the root's path is swapped, writes stay in the bound root."""
    root, aside = tmp_path / "bound", tmp_path / "aside"
    before_witness = tree(witness)
    with ConfinedStorage(root, create=True) as storage:
        identity = storage.identity
        storage.mkdir("before")
        os.rename(root, aside)
        links(root, witness)  # the root's path now names a directory outside the store
        storage.makedirs("after/nested")
        atomic_write_json("after/data.json", {"n": 1}, confinement=storage)
        lock = ProcessLock("after/run.lock", confinement=storage)
        lock.acquire()
        lock.release()
        assert sorted(storage.listdir()) == ["after", "before"]
        assert file_identity(storage.lstat()) == identity
    assert json.loads((aside / "after" / "data.json").read_text(encoding="utf-8")) == {"n": 1}
    assert tree(witness) == before_witness
    with pytest.raises(ConfinementError):  # a new binding refuses the link now at the path
        ConfinedStorage(root).open()


def test_capability_refuses_a_linked_directory_for_every_operation(
    bound: ConfinedStorage, witness: Path, links: Callable[[Path, Path], None]
) -> None:
    links(bound.root / "linked", witness)
    bound.mkdir("real")
    os.close(bound.open_file("real/file.json", "create"))
    created = file_identity(bound.lstat("real/file.json"))
    before_witness, before_root = tree(witness), tree(bound.root)
    operations: dict[str, Callable[[], Any]] = {
        "open read through": lambda: bound.open_file("linked/keep.txt", "read"),
        "create through": lambda: bound.open_file("linked/new.txt", "create"),
        "lock through": lambda: bound.open_file("linked/new.lock", "lock"),
        "lock the link itself": lambda: bound.open_file("linked", "lock"),
        "read the link itself": lambda: bound.open_file("linked", "read"),
        "lstat through": lambda: bound.lstat("linked/keep.txt"),
        "mkdir through": lambda: bound.mkdir("linked/new"),
        "makedirs through": lambda: bound.makedirs("linked/a/b"),
        "listdir": lambda: bound.listdir("linked"),
        "fsync": lambda: bound.fsync_dir("linked"),
        "rename into": lambda: bound.rename("real/file.json", "linked/moved.json", expect=created),
        "rename out of": lambda: bound.rename("linked/keep.txt", "real/stolen.txt"),
        "rename the link": lambda: bound.rename("linked", "renamed"),
        "unlink through": lambda: bound.unlink("linked/keep.txt"),
        "unlink the link": lambda: bound.unlink("linked"),
        "rmdir the link": lambda: bound.rmdir("linked"),
        "atomic write through": lambda: atomic_write_json("linked/p.json", {"n": 1}, confinement=bound),
        "process lock through": lambda: ProcessLock("linked/run.lock", confinement=bound).acquire(),
    }
    refused = []
    for name, operation in operations.items():
        with pytest.raises(ConfinementError):
            operation()
        refused.append(name)
    assert refused == list(operations)
    assert tree(witness) == before_witness
    assert tree(bound.root) == before_root


def test_capability_refuses_hard_linked_files_before_writing(bound: ConfinedStorage, witness: Path) -> None:
    target = witness / "keep.txt"
    for name in ("run.lock", ".data.json.lock", "data.json"):
        os.link(target, bound.root / name)
    before_root = tree(bound.root)

    with pytest.raises(ConfinementError, match="hard links"):
        ProcessLock("run.lock", confinement=bound).acquire()  # would truncate and write a PID
    with pytest.raises(ConfinementError, match="hard links"):
        atomic_write_json("data.json", {"n": 1}, confinement=bound)  # refused at its sidecar lock
    with pytest.raises(ConfinementError, match="hard links"):
        bound.open_file("data.json", "read")
    assert target.read_bytes() == WITNESS_BYTES
    assert tree(bound.root) == before_root  # no temporary file, nothing replaced


def test_capability_refuses_an_entry_other_than_the_one_verified(bound: ConfinedStorage) -> None:
    for name in ("a.json", "b.json"):
        fd = bound.open_file(name, "create")
        os.write(fd, name.encode())
        os.close(fd)
    bound.mkdir("dir-a")
    bound.mkdir("dir-b")
    file_a, dir_a = file_identity(bound.lstat("a.json")), file_identity(bound.lstat("dir-a"))
    before = tree(bound.root)
    with pytest.raises(ConfinementError, match="not the entry"):
        bound.rename("b.json", "c.json", expect=file_a)
    with pytest.raises(ConfinementError, match="not the entry"):
        bound.unlink("b.json", expect=file_a)
    with pytest.raises(ConfinementError, match="not the entry"):
        bound.rmdir("dir-b", expect=dir_a)
    with pytest.raises(ConfinementError, match="not a regular file"):
        bound.unlink("dir-a")
    with pytest.raises(FileExistsError):
        bound.rename("b.json", "a.json")  # no replace unless asked
    assert tree(bound.root) == before


@pytest.mark.parametrize(
    "member",
    [
        "../escape",
        "a/../../escape",
        "/absolute",
        "C:/absolute",
        "a\\b",
        "data.json:stream",
        "nul",
        "CON.txt",
        "lpt1",
        "trailing.",
        "trailing ",
        "",
        ".",
        "a//b",
        "a/./b",
        "nul\x00byte",
        "tab\tname",
        Path("/absolute"),
        ("a", ".."),
        ("a/b",),
    ],
    ids=lambda m: repr(m),
)
def test_capability_refuses_uncontained_member_paths(tmp_path: Path, bound: ConfinedStorage, member: Any) -> None:
    before_root, before_parent = tree(bound.root), sorted(p.name for p in tmp_path.iterdir())
    operations = [
        lambda: bound.mkdir(member),
        lambda: bound.makedirs(member) if member not in ("", ".") else bound.mkdir(member),
        lambda: bound.open_file(member, "create"),
        lambda: bound.open_file(member, "lock"),
        lambda: bound.unlink(member),
        lambda: atomic_write_json(member, {"n": 1}, confinement=bound),
        lambda: ProcessLock(member, confinement=bound),
    ]
    for operation in operations:
        with pytest.raises(ConfinementError):
            operation()
    assert tree(bound.root) == before_root
    assert sorted(p.name for p in tmp_path.iterdir()) == before_parent


def test_capability_refuses_a_root_that_is_not_a_plain_directory(
    tmp_path: Path, witness: Path, links: Callable[[Path, Path], None]
) -> None:
    before = tree(witness)
    links(tmp_path / "linked-root", witness)
    (tmp_path / "file-root").write_bytes(b"synthetic")
    for root in ("linked-root", "file-root"):
        with pytest.raises(ConfinementError, match="root"):
            ConfinedStorage(tmp_path / root, create=True).open()
    unbound = ConfinedStorage(tmp_path / "never-opened")
    with pytest.raises(ConfinementError, match="not bound"):
        atomic_write_json("data.json", {"n": 1}, confinement=unbound)
    with pytest.raises(ConfinementError, match="not bound"):
        ProcessLock("run.lock", confinement=unbound).acquire()
    assert tree(witness) == before
    assert not (tmp_path / "never-opened").exists()


def test_unprovable_containment_is_refused_before_any_mutation(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the platform cannot provide handle-relative operations, nothing is created at all."""
    monkeypatch.setattr(_file_io, "_confinement_unavailable", lambda: "simulated: no handle-relative operations")
    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0)
    assert info.value.code == "unsafe_storage"
    assert_held_unsafe(store.activate("generation-0", reader(M0)))
    assert_held_unsafe(store.recover(reader(M0)))
    with pytest.raises(ValueError, match="unsafe_storage"):
        store.read_active()
    assert not store.root.exists()


def test_unprovable_containment_preserves_an_existing_store(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before = tree(store.root)
    monkeypatch.setattr(_file_io, "_confinement_unavailable", lambda: "simulated: no handle-relative operations")
    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    assert_held_unsafe(store.recover(reader(M1)))
    assert tree(store.root) == before


@pytest.mark.parametrize("ensure_ascii", [True, False])
def test_confined_atomic_write_matches_the_unconfined_helper(
    tmp_path: Path, bound: ConfinedStorage, ensure_ascii: bool
) -> None:
    data = {"generation_id": "generation-1", "text": "synthetic ünïcode", "values": [1, 2, None]}
    atomic_write_json(tmp_path / "plain" / "data.json", data, ensure_ascii=ensure_ascii)
    atomic_write_json("nested/data.json", data, ensure_ascii=ensure_ascii, confinement=bound)
    assert (bound.root / "nested" / "data.json").read_bytes() == (tmp_path / "plain" / "data.json").read_bytes()
    atomic_write_json("nested/data.json", {"n": 2}, confinement=bound)
    assert atomic_read_json(bound.root / "nested" / "data.json") == {"n": 2}
    assert sorted(bound.listdir("nested")) == [".data.json.lock", "data.json"]  # no temporary left


def test_confined_process_lock_interoperates_with_the_unconfined_lock(bound: ConfinedStorage) -> None:
    path = bound.root / "locks" / "run.lock"
    lock = ProcessLock("locks/run.lock", confinement=bound)
    lock.acquire()
    assert lock.held and lock.path == path
    assert read_holder_pid(path) == os.getpid()
    with pytest.raises(ProcessLockError):
        ProcessLock(path).acquire()
    with pytest.raises(ProcessLockError):
        ProcessLock("locks/run.lock", confinement=bound).acquire()
    lock.release()
    assert bound.lstat("locks/run.lock") is None

    plain = ProcessLock(path)
    plain.acquire()
    with pytest.raises(ProcessLockError):
        ProcessLock("locks/run.lock", confinement=bound).acquire()
    plain.release()


@pytest.mark.parametrize(
    ("name", "after_check"),
    [(LOCK_NAME, 1), (f".{ACTIVE_POINTER_NAME}.lock", 3)],
    ids=["transaction_lock_before_acquire", "pointer_sidecar_before_publish"],
)
def test_link_swapped_in_after_the_last_check_is_refused_by_the_capability(
    store: GenerationStore, witness: Path, monkeypatch: pytest.MonkeyPatch, name: str, after_check: int
) -> None:
    """A check that passed earlier authorizes nothing: the open handle itself is verified before any write."""
    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before_pointer = pointer_bytes(store)
    target, managed = witness / "keep.txt", store.root / name
    real_preflight = GenerationStore._preflight
    calls = 0

    def preflight_then_swap(self: GenerationStore, storage: Any) -> None:
        nonlocal calls
        real_preflight(self, storage)
        calls += 1
        if calls == after_check:  # every check has passed; now swap a hard link in
            if managed.exists():
                managed.unlink()
            os.link(target, managed)

    monkeypatch.setattr(GenerationStore, "_preflight", preflight_then_swap)
    outcome = store.activate("generation-1", reader(M1))
    assert_held_unsafe(outcome)
    assert target.read_bytes() == WITNESS_BYTES  # never truncated, locked-and-written or replaced
    assert pointer_bytes(store) == before_pointer
    assert not [p for p in store.root.iterdir() if p.name.endswith(".tmp")]


# =============================================================================
# Linux: kernel-enforced confinement (openat2, renameat2, exclusive held chains on ext4)
# =============================================================================
# Native Linux only; every other platform skips these. They use owned synthetic
# data under tmp_path, which must be on native ext4 (see the eligibility test);
# the two mount tests only open existing mount points read-only (O_PATH) and
# never create, change or unmount anything. Unsupported filesystems are
# simulated by substituting the identified type, never by mounting one.

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux openat2/renameat2 confinement")


@linux_only
def test_linux_kernel_primitives_are_present() -> None:
    """The validation host must provide openat2 (Linux 5.6+, not blocked by seccomp) and renameat2 (glibc 2.28+)."""
    assert _file_io._confinement_unavailable() is None


@linux_only
def test_linux_validation_host_is_on_the_supported_filesystem(tmp_path: Path) -> None:
    """Eligibility: mutations are proven only on ext4, so pytest's basetemp must be on native ext4."""
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        magic = _file_io._filesystem_type(fd)
    finally:
        os.close(fd)
    assert magic in _file_io._SUPPORTED_FILESYSTEMS, f"basetemp filesystem {magic!r} is not ext4"


@linux_only
@pytest.mark.parametrize("missing", ["openat2", "renameat2", "fstatfs"])
def test_linux_missing_primitive_is_refused_before_any_mutation(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    if missing == "openat2":
        monkeypatch.setattr(_file_io, "_openat2_available", lambda: False)
    else:
        monkeypatch.setattr(_file_io, f"_{missing}", None)
    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0)
    assert info.value.code == "unsafe_storage"
    assert_held_unsafe(store.activate("generation-0", reader(M0)))
    assert not store.root.exists()


@linux_only
def test_linux_no_replace_rename_preserves_a_destination_that_appears_at_the_last_moment(
    bound: ConfinedStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every earlier check passed; the kernel itself refuses the now-existing (empty) destination."""
    bound.mkdir("staged")
    os.close(bound.open_file("staged/seal.json", "create"))
    staged = file_identity(bound.lstat("staged"))
    real = _file_io._renameat2
    appeared: list[Any] = []

    def destination_appears_first(*args: Any) -> int:
        bound.mkdir("installed")
        appeared.append(file_identity(bound.lstat("installed")))
        return int(real(*args))

    monkeypatch.setattr(_file_io, "_renameat2", destination_appears_first)
    with pytest.raises(FileExistsError):
        bound.rename("staged", "installed", expect=staged)
    assert file_identity(bound.lstat("installed")) == appeared[0]
    assert bound.listdir("installed") == []
    assert file_identity(bound.lstat("staged")) == staged
    assert bound.listdir("staged") == ["seal.json"]


@linux_only
def test_linux_install_never_replaces_a_generation_that_appears_during_staging(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = _file_io._renameat2
    other = store.root / GENERATIONS_DIRNAME / "generation-0"

    def generation_appears_first(*args: Any) -> int:
        other.mkdir(mode=0o755)
        return int(real(*args))

    monkeypatch.setattr(_file_io, "_renameat2", generation_appears_first)
    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0)
    assert info.value.code == "generation_inconsistent"  # left unrepaired, never replaced
    assert os.listdir(other) == []
    assert os.listdir(store.root / STAGING_DIRNAME) == []  # our staged copy was discarded


@linux_only
def test_linux_filesystem_without_no_replace_refuses_the_install_before_renaming(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unsupported(*args: Any) -> int:
        ctypes.set_errno(errno.EINVAL)  # what renameat2 reports where RENAME_NOREPLACE is unsupported
        return -1

    monkeypatch.setattr(_file_io, "_renameat2", unsupported)
    with pytest.raises(StageError) as info:
        stage(store, "generation-0", M0)
    assert info.value.code == "unsafe_storage"
    assert os.listdir(store.root / GENERATIONS_DIRNAME) == []
    assert os.listdir(store.root / STAGING_DIRNAME) == []


@linux_only
def test_linux_mutation_requires_a_directory_only_the_user_can_change(bound: ConfinedStorage) -> None:
    """No create, rename, removal or lock where group or others could change the directory's entries."""
    bound.mkdir("shared")
    for name in ("shared/data.json", "root.json"):
        fd = bound.open_file(name, "create")
        os.write(fd, b"synthetic")
        os.close(fd)
    data, root_file = file_identity(bound.lstat("shared/data.json")), file_identity(bound.lstat("root.json"))
    os.chmod(bound.root / "shared", 0o775)  # owned synthetic directory, now group-writable
    try:
        before = tree(bound.root)
        operations: dict[str, Callable[[], Any]] = {
            "unlink": lambda: bound.unlink("shared/data.json", expect=data),
            "rename out of": lambda: bound.rename("shared/data.json", "out.json", expect=data),
            "rename into": lambda: bound.rename("root.json", "shared/in.json", expect=root_file),
            "create": lambda: bound.open_file("shared/new.json", "create"),
            "lock": lambda: bound.open_file("shared/run.lock", "lock"),
            "mkdir": lambda: bound.mkdir("shared/sub"),
            "atomic write": lambda: atomic_write_json("shared/p.json", {"n": 1}, confinement=bound),
            "process lock": lambda: ProcessLock("shared/run.lock", confinement=bound).acquire(),
        }
        for name, operation in operations.items():
            with pytest.raises(ConfinementError, match="writable by group or others"):
                operation()
        assert tree(bound.root) == before, name
        os.close(bound.open_file("shared/data.json", "read"))  # reading needs no exclusive authority
    finally:
        os.chmod(bound.root / "shared", 0o755)


@linux_only
def test_linux_removal_is_verified_on_the_held_descriptor(
    bound: ConfinedStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the name removed was not the verified file, its held descriptor still shows a link: refused."""
    os.close(bound.open_file("data.json", "create"))
    identity = file_identity(bound.lstat("data.json"))
    monkeypatch.setattr(_file_io.os, "unlink", lambda *args, **kwargs: None)  # removes nothing
    with pytest.raises(ConfinementError, match="not the verified entry"):
        bound.unlink("data.json", expect=identity)


def _two_chains(bound: ConfinedStorage) -> dict[str, _file_io.Identity]:
    """outer/inner/f.json and other/deep/g.json, each two directories below the root."""
    identities = {}
    for name in ("outer/inner/f.json", "other/deep/g.json"):
        bound.makedirs(name.rsplit("/", 1)[0])
        fd = bound.open_file(name, "create")
        os.write(fd, b"synthetic")
        os.close(fd)
        identities[name] = file_identity(bound.lstat(name))
    return identities


def _chain_operations(bound: ConfinedStorage, ids: dict[str, _file_io.Identity]) -> dict[str, Callable[[], Any]]:
    """One of every mutation, each made in outer/inner (rename: on one side only)."""
    f, g = "outer/inner/f.json", "other/deep/g.json"
    return {
        "create": lambda: bound.open_file("outer/inner/new.json", "create"),
        "lock": lambda: bound.open_file("outer/inner/run.lock", "lock"),
        "mkdir": lambda: bound.mkdir("outer/inner/sub"),
        "unlink": lambda: bound.unlink(f, expect=ids[f]),
        "rename out of (source chain)": lambda: bound.rename(f, "other/deep/moved.json", expect=ids[f]),
        "rename into (destination chain)": lambda: bound.rename(g, "outer/inner/moved.json", expect=ids[g]),
        "atomic write": lambda: atomic_write_json("outer/inner/p.json", {"n": 1}, confinement=bound),
    }


@linux_only
@pytest.mark.parametrize("ancestor", ["", "outer"], ids=["bound_root", "intermediate"])
def test_linux_mutation_requires_authority_over_the_whole_held_chain(bound: ConfinedStorage, ancestor: str) -> None:
    """The immediate parent is exclusive, but a directory above it is not: every mutation is refused."""
    ids = _two_chains(bound)
    target = bound.root / ancestor if ancestor else bound.root
    os.chmod(target, 0o775)  # owned synthetic directory, now group-writable
    try:
        before = tree(bound.root)
        for name, operation in _chain_operations(bound, ids).items():
            with pytest.raises(ConfinementError, match="writable by group or others"):
                operation()
            assert tree(bound.root) == before, name
        os.close(bound.open_file("outer/inner/f.json", "read"))  # reading needs no exclusive authority
    finally:
        os.chmod(target, 0o755)
    bound.rename("outer/inner/f.json", "other/deep/f.json", expect=ids["outer/inner/f.json"])  # authority restored


@linux_only
@pytest.mark.parametrize(
    ("operation", "patched"),
    [
        ("create", "_os_open_file"),
        ("lock", "_os_open_file"),
        ("mkdir", "_os_mkdir"),
        ("unlink", "_os_remove"),
        ("rename out of (source chain)", "_os_rename"),
        ("rename into (destination chain)", "_os_rename"),
        ("atomic write", "_os_open_file"),
    ],
)
def test_linux_held_chain_is_verified_at_the_mutation_not_at_the_walk(
    tmp_path: Path, bound: ConfinedStorage, monkeypatch: pytest.MonkeyPatch, operation: str, patched: str
) -> None:
    """Every walked directory passed its checks; then a held directory leaves the bound root: refused."""
    ids = _two_chains(bound)
    outside = tmp_path / "outside"
    before_outer, before_other = tree(bound.root / "outer"), tree(bound.root / "other")
    real = getattr(_file_io, patched)

    def moved_after_the_walk(*args: Any, **kwargs: Any) -> Any:
        if not outside.exists():
            os.rename(bound.root / "outer", outside)  # the held outer/inner descriptors now lie outside
        return real(*args, **kwargs)

    monkeypatch.setattr(_file_io, patched, moved_after_the_walk)
    with pytest.raises(ConfinementError, match="directory chain changed"):
        _chain_operations(bound, ids)[operation]()
    assert outside.exists()
    assert tree(outside) == before_outer  # nothing created, locked, moved or removed there
    assert tree(bound.root / "other") == before_other
    assert sorted(bound.listdir()) == ["other"]


@linux_only
@pytest.mark.parametrize("magic", [0x01021994, 0x01021997, 0x9123683E, None], ids=["tmpfs", "v9fs", "btrfs", "unknown"])
def test_linux_unsupported_filesystem_is_refused_before_the_first_mutation(
    store: GenerationStore, monkeypatch: pytest.MonkeyPatch, magic: int | None
) -> None:
    """Ownership/mode proof is valid only on ext4: elsewhere nothing is created, and nothing existing changes."""
    with monkeypatch.context() as m:
        m.setattr(_file_io, "_filesystem_type", lambda fd: magic)
        with pytest.raises(StageError) as info:
            stage(store, "generation-0", M0)  # the first mutation would create the root
        assert info.value.code == "unsafe_storage"
        assert not store.root.exists()

    publish(store, "generation-0", M0)
    stage(store, "generation-1", M1)
    before = tree(store.root)
    monkeypatch.setattr(_file_io, "_filesystem_type", lambda fd: magic)
    assert_held_unsafe(store.activate("generation-1", reader(M1)))
    assert_held_unsafe(store.recover(reader(M1)))
    with pytest.raises(StageError) as info:
        stage(store, "generation-2", M2)
    assert info.value.code == "unsafe_storage"
    assert tree(store.root) == before
    assert store.read_active().generation_id == "generation-0"  # reads stay available


@linux_only
def test_linux_root_is_created_only_where_the_held_parent_chain_is_proven(tmp_path: Path) -> None:
    """A missing root (and missing parents) are made through held directories, under the same proof."""
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    (shared / "existing").mkdir(mode=0o755)
    os.chmod(shared, 0o775)  # the caller's existing parent is group-writable
    try:
        before = tree(shared)
        for root in (shared / "store", shared / "missing" / "store"):
            with pytest.raises(ConfinementError, match="writable by group or others"):
                ConfinedStorage(root, create=True, mode=0o755).open()
        assert tree(shared) == before  # nothing created
        with ConfinedStorage(shared / "existing", create=True, mode=0o755) as storage:  # binding creates nothing
            storage.mkdir("ok")  # the bound chain starts at the bound root
    finally:
        os.chmod(shared, 0o755)

    root = tmp_path / "private" / "a" / "store"
    with ConfinedStorage(root, create=True, mode=0o755) as storage:
        assert storage.identity == file_identity(os.lstat(root))
        storage.makedirs("x/y")
    for directory in (tmp_path / "private", tmp_path / "private" / "a", root):
        assert not os.lstat(directory).st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _mounts() -> list[tuple[int, int, str, str, str]]:
    """(mount id, parent id, major:minor, mount point, fs type) from /proc/self/mountinfo."""
    rows = []
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        for line in f:
            fields, _, tail = line.partition(" - ")
            parts = fields.split()
            rows.append((int(parts[0]), int(parts[1]), parts[2], parts[4], tail.split()[0]))
    return rows


@linux_only
def test_linux_walk_refuses_a_mount_crossing() -> None:
    """Read-only: /proc is mounted below /, so the capability bound to / must not enter it."""
    if "/proc" not in {row[3] for row in _mounts()}:
        pytest.skip("/proc is not a mount point here")
    with ConfinedStorage("/") as storage:  # create=False: nothing is created
        assert "proc" in storage.listdir()
        for operation in (
            lambda: storage.lstat("proc"),
            lambda: storage.listdir("proc"),
            lambda: storage.open_file("proc/version", "read"),
        ):
            with pytest.raises(ConfinementError, match="mount point"):
                operation()


@linux_only
def test_linux_walk_refuses_a_same_device_mount_crossing() -> None:
    """Read-only: an existing mount on the same device as its parent (e.g. a bind mount), where the host has one."""
    local = {"ext2", "ext3", "ext4", "xfs", "btrfs", "tmpfs", "f2fs", "overlay"}
    rows = _mounts()
    by_id = {row[0]: row for row in rows}
    candidates = [
        row[3]
        for row in rows
        if row[1] in by_id
        and row[3] != "/"
        and "\\" not in row[3]
        and row[4] in local
        and by_id[row[1]][4] in local
        and row[2] == by_id[row[1]][2]
    ]
    for mount_point in candidates:
        parent, name = os.path.split(mount_point)
        try:
            if os.stat(mount_point).st_dev != os.stat(parent).st_dev:
                continue  # a device comparison would see this one; look for one it cannot
            storage = ConfinedStorage(parent).open()
        except OSError:
            continue
        try:
            with pytest.raises(ConfinementError, match="mount point"):
                storage.lstat(name)
            with pytest.raises(ConfinementError, match="mount point"):
                storage.listdir(name)
        finally:
            storage.close()
        return
    pytest.skip("this host has no same-device mount to observe; none is created")
