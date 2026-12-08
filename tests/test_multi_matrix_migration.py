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
import copy
import errno
import hashlib
import json
import os
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import _file_io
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
        "dataclasses",
        "enum",
        "hashlib",
        "json",
        "os",
        "pathlib",
        "secrets",
        "shutil",
        "sys",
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
    real_replace = os.replace

    def fake_replace(src: Any, dst: Any) -> None:
        if Path(dst).name != ACTIVE_POINTER_NAME:
            return real_replace(src, dst)
        monkeypatch.setattr(_file_io.os, "replace", real_replace)
        if after:
            real_replace(src, dst)
        raise exc

    monkeypatch.setattr(_file_io.os, "replace", fake_replace)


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
