"""One-time import of legacy identities and the live registry saved with the setup."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from _file_io import atomic_write_json

from ..domain.installation_document import DocumentError, Setup
from .legacy_snapshot import LegacySnapshot, take_legacy_snapshot
from .migrations import flat_map_records
from .multi_matrix_migration import ActiveGeneration, GenerationStore, MigrationDecision, source_digest
from .multi_matrix_registry import Registry, validate_registry
from .startup import PersistencePaths

INITIAL_IMPORT = "initial-import.json"


def _version(path: Path) -> str:
    """An opaque file revision, independent of the contents of a protected store."""
    try:
        info = path.stat()
    except FileNotFoundError:
        if any(os.path.lexists(part) and not part.exists() for part in (path, *path.parents)):
            raise
        return "absent"
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("invalid settings store")
    return f"{info.st_dev}-{info.st_ino}-{info.st_mtime_ns}-{info.st_ctime_ns}"


def _source(paths: PersistencePaths, installation_id: str) -> tuple[LegacySnapshot, dict[str, Any]]:
    snapshot = take_legacy_snapshot(paths.config_dir, paths.data_dir)
    manifest = snapshot.source_manifest(installation_id)
    for name, path in (
        ("remote", paths.config_dir / "config_state.json"),
        ("remote-backup", paths.config_dir / "config_state.json.migrated"),
        ("matrix", paths.config_dir / "orei_matrix_config.json"),
        ("matrix-data", paths.data_dir / "orei_matrix_config.json"),
        ("access", paths.data_dir / "security.json"),
    ):
        manifest["records"].append({"name": name, "revision": _version(path)})
    return snapshot, manifest


def _catalog(snapshot: LegacySnapshot) -> list[tuple[str, str]]:
    """Startup has already reconciled scenes.json and shortcuts.json with the canonical files."""
    collections = {"config/profiles.json": "profiles", "config/cec_macros.json": "macros",
                   "data/scenes_v2.json": "scenes"}
    ids: set[tuple[str, str]] = set()
    for file in snapshot.files:
        if namespace := collections.get(file.slot):
            records = file.content if isinstance(file.content, list) else file.content[namespace]
            ids.update((namespace, item["id"]) for item in records)
        elif file.slot == "data/system_shortcuts.json":
            if isinstance(file.content, list):
                shortcuts = [(item.get("key") or item["id"], item) for item in file.content]
            else:
                shortcuts = list(flat_map_records("system_shortcuts.json", file.content).items())
            for key, record in shortcuts:
                # Aliases name exact strings in one namespace, even when two
                # settings use the same id. Non-string metadata is not an ID.
                for value in (key, record.get("id")):
                    if isinstance(value, str) and value:
                        ids.add(("shortcuts", value))
    return sorted(ids)


def _import(store: GenerationStore, paths: PersistencePaths, setup: Setup) -> ActiveGeneration:
    installation_id = store.installation_id

    def current() -> dict[str, Any]:
        return _source(paths, installation_id)[1]

    if active := store.read_active():
        # Interrupted between publication and recording the seal in installation.json.
        recovery = store.recover(current)
        if recovery.decision != MigrationDecision.REUSE_EXACT_GENERATION or recovery.active_generation_id != active.generation_id:
            raise ValueError("unacknowledged import has changed")
        return active

    snapshot, manifest = _source(paths, installation_id)
    revision = source_digest(manifest)
    generation = "import-" + revision[:48]
    # The original single-matrix driver is a separate logical device. An existing
    # installation can already use any user-chosen ID, including 'legacy'.
    owner = "legacy-" + installation_id.removeprefix("hub-")[:48]
    if owner in {device.device_id for device in setup.topology.devices}:
        raise ValueError("legacy identity collision")
    aliases, targets = [], []
    for namespace, external in _catalog(snapshot):
        target = hashlib.sha256(f"{namespace}\0{external}".encode()).hexdigest()
        aliases.append(dict(namespace=namespace, external_id=external, device_id=owner, target_id=target))
        targets.append(dict(namespace=namespace, target_id=target, device_id=owner,
                            installation_id=installation_id, generation_id=generation))
    registry = {
        "schema_version": 1, "installation_id": installation_id,
        "devices": [dict(device_id=owner, model_id="bk-808", lifecycle="registered", binding=None)],
        "default_device_id": owner, "legacy_aliases": aliases,
        "migration": dict(generation_id=generation, source_digest=revision),
    }
    # A first-ever import has no installation.json from which to recover the
    # identity after a crash. Keep only that ID until publication succeeds.
    folder = store.root.parent
    if not (folder / "installation.json").exists() and not (folder / INITIAL_IMPORT).exists():
        atomic_write_json(folder / INITIAL_IMPORT, installation_id)
    staged = store.stage(registry, targets, manifest)
    result = store.activate(staged.generation_id, current)
    if result.decision not in (MigrationDecision.ACTIVATE, MigrationDecision.REUSE_EXACT_GENERATION):
        raise ValueError("import not committed")
    active = store.read_active()
    if active is None or active.generation_id != generation:
        raise ValueError("import changed")
    return active


def _devices(setup: Setup, previous: Registry, old_setup: Setup | None = None) -> list[dict[str, Any]]:
    records = {device.device_id: asdict(device) for device in previous.devices}
    present = {device.device_id for device in setup.topology.devices}
    for key, record in records.items():
        if key != previous.default_device_id and key not in present:
            record.update(lifecycle="tombstoned", binding=None)
    for device in setup.topology.devices:
        key = device.device_id
        old = previous.device(key)
        if key == previous.default_device_id or (old and (old.tombstoned or old.model_id != device.model_id)):
            raise DocumentError("setup.devices", "use a new ID for a different or retired device")
        binding = None
        if key in setup.links:
            replacement = (old_setup is not None and key in old_setup.links
                           and old_setup.links[key].hardware_address != setup.links[key].hardware_address)
            if old and old.binding and not replacement:
                binding = asdict(old.binding)
            else:
                binding = dict(kind="operator", evidence_id=uuid4().hex)
        records[key] = dict(device_id=key, model_id=device.model_id, lifecycle="registered", binding=binding)
    return [records[key] for key in sorted(records)]


class InstallationRegistry:
    """The import is immutable. Later setup edits commit device records together with their links."""

    def __init__(self, folder: Path, paths: PersistencePaths, document: dict[str, Any], setup: Setup):
        store = GenerationStore(folder / "registry", document["installation_id"])
        if "registry" in document:
            active = store.read_active()
            if active is None:
                raise ValueError("missing import")
            self.base = active
            self.registry = self._validate(document["registry"], setup)
        else:
            self.base = _import(store, paths, setup)
            self.registry = self.base.registry
            self.registry = self.prepare(document, setup)

    def _validate(self, state: dict[str, Any], setup: Setup) -> Registry:
        if set(state) != {"seal", "devices"} or state["seal"] != self.base.seal_sha256:
            raise ValueError("registry does not match the installation")
        base = self.base.registry
        registry = validate_registry({
            "schema_version": 1, "installation_id": base.installation_id,
            "devices": state["devices"], "default_device_id": base.default_device_id,
            "legacy_aliases": [asdict(alias) for alias in base.legacy_aliases],
            "migration": asdict(base.migration) if base.migration else None,
        }, self.base.targets)
        if (not base.default_device_id or registry.device(base.default_device_id) != base.device(base.default_device_id)
                or _devices(setup, registry) != [asdict(device) for device in registry.devices]):
            raise ValueError("device records do not match the setup")
        return registry

    def prepare(self, document: dict[str, Any], setup: Setup, old_setup: Setup | None = None) -> Registry:
        state = {"seal": self.base.seal_sha256, "devices": _devices(setup, self.registry, old_setup)}
        registry = self._validate(state, setup)
        document["registry"] = state
        return registry
