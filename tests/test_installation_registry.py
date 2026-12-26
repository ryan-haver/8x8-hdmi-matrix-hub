"""Runtime import, crash boundaries and continued setup edits on disposable installations."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from _process_lock import ProcessLockError
from hub.domain.installation_document import DocumentError
from hub.persistence.multi_matrix_migration import GenerationStore
from hub.persistence.multi_matrix_registry import Observation, resolve_default, resolve_legacy_alias
from hub.persistence.startup import PersistencePaths
from hub.runtime import multi_matrix
from hub.runtime.multi_matrix import EMPTY_SETUP, MultiMatrix


def save(path, content):
    path.write_text(json.dumps(content), encoding="utf-8")


def installation(root: Path):
    return MultiMatrix(root / "multi_matrix", legacy=PersistencePaths(root / "config", root))


@pytest.fixture
def files(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    save(config / "profiles.json", {"profiles": [{"id": "A.B!", "passcode_hash": "kept-private"}]})
    save(config / "cec_macros.json", {"macros": [{"id": "A.B!"}]})
    save(config / "config_state.json", {"host": "example.invalid", "password": "kept-private"})
    save(tmp_path / "scenes_v2.json", {"scenes": [{"id": "Old Scene"}]})
    save(tmp_path / "system_shortcuts.json", {"user.one": {"id": "Case-1"}})
    return tmp_path


@pytest.mark.parametrize("bare_lists", [True, False])
async def test_import_preserves_exact_ids_files_and_an_unverified_default(files, bare_lists):
    if bare_lists:
        for name in ("config/profiles.json", "config/cec_macros.json", "scenes_v2.json"):
            path = files / name
            save(path, next(iter(json.loads(path.read_text()).values())))
    original = {p: p.read_bytes() for p in files.rglob("*.json")}
    hub = installation(files)
    await hub.start()
    try:
        base = hub._registry.base
        registry = hub._registry.registry
        assert registry.default_device_id
        seen = {registry.default_device_id: Observation.AVAILABLE}
        assert resolve_default(registry, seen).resolution == "binding_unverified"
        for kind, name in [("profiles", "A.B!"), ("macros", "A.B!"), ("scenes", "Old Scene"),
                           ("shortcuts", "user.one"), ("shortcuts", "Case-1")]:
            result = resolve_legacy_alias(registry, kind, name, seen)
            assert result.referenced_device_id == registry.default_device_id
            assert result.resolution == "binding_unverified"
        assert registry.legacy_alias("profiles", "a.b!") is None
        assert await hub.devices() == []
        assert all(p.read_bytes() == old for p, old in original.items())
        for path in (files / "multi_matrix").rglob("*.json"):
            data = path.read_text(encoding="utf-8")
            assert "kept-private" not in data and "example.invalid" not in data
        with pytest.raises(ProcessLockError):
            await installation(files).start()
    finally:
        await hub.stop()

    save(files / "scenes_v2.json", {"scenes": []})  # a normal later catalog edit
    newer = installation(files)
    await newer.start()
    try:
        assert newer._registry.base == base
        assert newer._registry.registry == registry
    finally:
        await newer.stop()


async def test_stop_during_import_cannot_release_the_process_lock(files, monkeypatch):
    hub = installation(files)
    entered, resume = asyncio.Event(), asyncio.Event()
    start = hub._start

    async def paused():
        entered.set()
        await resume.wait()
        await start()

    monkeypatch.setattr(hub, "_start", paused)
    starting = asyncio.create_task(hub.start())
    await asyncio.wait_for(entered.wait(), 5)
    stopping = asyncio.create_task(hub.stop())
    try:
        await asyncio.sleep(0)
        assert not stopping.done() and hub._owner.held
        with pytest.raises(ProcessLockError):
            await installation(files).start()
    finally:
        resume.set()
        await asyncio.gather(starting, stopping)
    assert not hub.running and not hub._owner.held


async def test_repeated_cancel_waits_for_import_before_releasing_ownership(files, monkeypatch):
    hub = installation(files)
    entered = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    load = hub._load_registry

    def paused():
        loop.call_soon_threadsafe(entered.set)
        assert resume.wait(10)
        load()

    monkeypatch.setattr(hub, "_load_registry", paused)
    starting = asyncio.create_task(hub.start())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(3):
            starting.cancel()
            await asyncio.sleep(0)
        assert not starting.done() and hub._owner.held
        with pytest.raises(ProcessLockError):
            await installation(files).start()
    finally:
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await starting
    assert not hub.running and not hub._owner.held
    assert not (files / "multi_matrix/scene_journal.sqlite3").exists()
    await hub.start()
    await hub.stop()


async def test_failure_before_scheduler_creation_closes_partial_sessions(files, monkeypatch):
    hub = installation(files)
    closed = []
    close = multi_matrix.DeviceSessions.close

    async def tracked(sessions):
        await close(sessions)
        closed.append(sessions)

    def fail(*args):
        hub._targets["partial"] = ("endpoint", None)
        hub._by_endpoint["endpoint"] = None
        raise RuntimeError("scheduler creation failed")

    monkeypatch.setattr(multi_matrix.DeviceSessions, "close", tracked)
    monkeypatch.setattr(multi_matrix, "TriggerScheduler", fail)
    with pytest.raises(RuntimeError, match="scheduler creation failed"):
        await hub.start()
    assert len(closed) == 1 and not hub._targets and not hub._by_endpoint and not hub._owner.held


@pytest.mark.parametrize(("content", "expected"), [
    ({"schema_version": 2, "user.a": {"id": "user.b"}, "user.b": {"id": "user.b"}}, {"user.a", "user.b"}),
    ({"user.a": {"id": 3}, "user.b": {"id": "x"}, "user.c": {"id": "x"}}, {"user.a", "user.b", "user.c", "x"}),
    ([{"key": "user.a", "id": "Case-A"}, {"id": "user.b"}], {"user.a", "user.b", "Case-A"}),
])
async def test_shortcut_aliases_use_each_external_string_once(files, content, expected):
    save(files / "system_shortcuts.json", content)
    hub = installation(files)
    await hub.start()
    try:
        aliases = hub._registry.registry.legacy_aliases
        assert sorted(a.external_id for a in aliases if a.namespace == "shortcuts") == sorted(expected)
    finally:
        await hub.stop()


async def test_broken_protected_store_link_refuses_import(files):
    from .test_legacy_snapshot import link_directory, unlink_directory

    link = files / "security.json"
    # Use a directory junction on Windows where file symlinks need a special grant.
    target = files / "missing"
    target.mkdir()
    link_directory(link, target)
    try:
        target.rmdir()
        with pytest.raises(DocumentError, match="registry"):
            await installation(files).start()
    finally:
        unlink_directory(link)
    assert not (files / "multi_matrix/installation.json").exists()


async def test_invalid_legacy_data_preserves_v1_journals_and_acknowledgement(files, monkeypatch):
    folder = files / "multi_matrix"
    old = MultiMatrix(folder)
    await old.start()
    await old.stop()
    (folder / multi_matrix.START_WITHOUT_RECORDS).touch()
    before = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    save(files / "config/profiles.json", {"profiles": "damaged"})

    def unexpected(*args):
        pytest.fail("journal opened before migration")

    monkeypatch.setattr(multi_matrix.FileSceneJournal, "open", unexpected)
    with pytest.raises(DocumentError, match="registry"):
        await installation(files).start()
    assert {p: p.read_bytes() for p in folder.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("name", ["security.json", "scenes_v2.json", "config/config_state.json",
                                  "orei_matrix_config.json", "config/orei_matrix_config.json"])
async def test_source_change_before_publish_stops_the_import(files, name, monkeypatch):
    activate = GenerationStore.activate

    def changed(store, generation_id, read_source):
        save(files / name, {"scenes": [], "revision": "different"})
        return activate(store, generation_id, read_source)

    monkeypatch.setattr(GenerationStore, "activate", changed)
    hub = installation(files)
    with pytest.raises(DocumentError, match="registry"):
        await hub.start()
    assert not hub.running and not (files / "multi_matrix/registry/ACTIVE.json").exists()
    for filename in ("installation.json", "scene_journal.sqlite3", "occurrences.sqlite3"):
        assert not (files / "multi_matrix" / filename).exists()
    pending = files / "multi_matrix/initial-import.json"
    identity = json.loads(pending.read_text())
    monkeypatch.setattr(GenerationStore, "activate", activate)
    await hub.start()
    try:
        assert hub.installation_id == identity and not pending.exists()
    finally:
        await hub.stop()


@pytest.mark.parametrize("change", [False, True])
async def test_lost_acknowledgement_reuses_only_the_exact_generation(files, monkeypatch, change):
    write = multi_matrix.atomic_write_json

    def broken(path, document):
        if "registry" in document:
            raise OSError("disk full")
        return write(path, document)

    with monkeypatch.context() as patch:
        patch.setattr(multi_matrix, "atomic_write_json", broken)
        with pytest.raises(OSError):
            await installation(files).start()
    pointer = files / "multi_matrix/registry/ACTIVE.json"
    before = pointer.read_bytes()
    again = installation(files)
    if change:
        save(files / "scenes_v2.json", {"scenes": []})
        with pytest.raises(DocumentError, match="registry"):
            await again.start()
    else:
        await again.start()
        await again.stop()
    assert pointer.read_bytes() == before


@pytest.mark.parametrize("damage", ["lost", "changed", "wrong-version", "installation", "missing-registry", "downgrade"])
async def test_no_reseed_after_damage(files, damage):
    hub = installation(files)
    await hub.start()
    await hub.stop()
    folder = files / "multi_matrix"
    pointer = folder / "registry/ACTIVE.json"
    if damage == "lost":
        pointer.unlink()
    elif damage == "changed":
        save(pointer, {})
    elif damage == "wrong-version":
        save(next((folder / "registry/generations").glob("*/registry.json")), {"schema_version": 999})
    elif damage in {"missing-registry", "downgrade"}:
        path = folder / "installation.json"
        document = json.loads(path.read_text())
        if damage == "missing-registry":
            del document["registry"]
        else:
            document["schema_version"] = 1
        save(path, document)
    else:
        (folder / "installation.json").unlink()
    before = {p: p.read_bytes() for p in folder.rglob("*.json")}
    with pytest.raises(DocumentError):
        await installation(files).start()
    assert {p: p.read_bytes() for p in folder.rglob("*.json")} == before


async def test_version_one_upgrade_keeps_the_installation_setup_and_scene_revision(files):
    from tools.multi_matrix_stack import example_scenes, example_setup

    folder = files / "multi_matrix"
    old = MultiMatrix(folder)
    await old.start()
    try:
        setup = example_setup([1, 2, 3])
        for device in setup["devices"]:
            device["connection"] = None
        await old.save_setup(setup, old.setup()["revision"], {})
        await old.save_scene(example_scenes()[0], None)
        before = json.loads((folder / "installation.json").read_text())
        assert before["schema_version"] == 1
    finally:
        await old.stop()
    hub = installation(files)
    await hub.start()
    try:
        after = json.loads((folder / "installation.json").read_text())
        assert after.pop("schema_version") == 2
        assert after.pop("registry")["seal"] == hub._registry.base.seal_sha256
        assert after == {key: value for key, value in before.items() if key != "schema_version"}
        assert hub._registry.registry.device("bk-pc").binding is None
    finally:
        await hub.stop()


async def test_setup_commits_its_identities_and_retirement_with_the_document(files, monkeypatch):
    hub = installation(files)
    await hub.start()
    device = dict(device_id="desk", name="Desk", model_id="bk-808", ports=[], connection=None)
    setup = {**EMPTY_SETUP, "devices": [device]}
    try:
        saved = await hub.save_setup(setup, hub.setup()["revision"], {})
        owner = hub._registry.registry.default_device_id
        assert owner != "desk"
        with pytest.raises(DocumentError, match="ID"):
            await hub.save_setup({**setup, "devices": [{**device, "device_id": owner}]}, saved["revision"], {})

        def broken(*args):
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(multi_matrix, "atomic_write_json", broken)
            with pytest.raises(OSError):
                await hub.save_setup(EMPTY_SETUP, saved["revision"], {})
        assert not hub._registry.registry.device("desk").tombstoned
        await hub.save_setup(EMPTY_SETUP, saved["revision"], {})
    finally:
        await hub.stop()
    again = installation(files)
    await again.start()
    try:
        assert again._registry.registry.device("desk").tombstoned
        with pytest.raises(DocumentError, match="retired"):
            await again.save_setup(setup, again.setup()["revision"], {})
    finally:
        await again.stop()
