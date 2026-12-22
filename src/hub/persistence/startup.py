"""Prepare resolved storage before readers, default seeding or PIN rehashing.

Standalone readers use the same file preparation helpers. Failure state is keyed
by absolute path, never by basename or the last volume prepared in this process.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from operator import eq
from pathlib import Path
from typing import Any

from _file_io import atomic_read_json, atomic_write_json
from password import is_passcode_hash, is_valid_passcode, verify_passcode

from . import migrations as migration
from .migrations import (
    DEFAULT_REGISTRY,
    SCHEMA_VERSION_KEY,
    MigrationError,
    MigrationResult,
    StorageWriteError,
)

_LOG = logging.getLogger("hub.persistence")

SCENES_V2_FILENAME = "scenes_v2.json"
SCENES_LEGACY_FILENAME = "scenes.json"
SHORTCUTS_SHIPPED_FILENAME = "system_shortcuts.json"
SHORTCUTS_ALIAS_FILENAME = "shortcuts.json"
_CONFIG_FILENAMES = ("profiles.json", "cec_macros.json")
_DATA_FILENAMES = (
    "scenes_v2.json",
    "system_shortcuts.json",
    "dashboard_layout.json",
    "device_settings.json",
    "flic_buttons.json",
)
_IMPORT_KEY = "_runtime_imports"
#: Running a scene writes these; only what the user saved decides whether two scenes differ.
_RUN_FIELDS = ("last_executed", "execution_history")


@dataclass(frozen=True)
class PersistencePaths:
    config_dir: Path
    data_dir: Path
    expected_config_files: dict[str, Path] = field(default_factory=dict)
    expected_data_files: dict[str, Path] = field(default_factory=dict)

    def canonical(self, filename: str) -> Path:
        return {**self.expected_config_files, **self.expected_data_files}[filename]


@dataclass(frozen=True)
class PreparedPersistence:
    paths: PersistencePaths
    results: tuple[MigrationResult, ...]
    blocked_writes: dict[str, str] = field(default_factory=dict)
    raised_during: tuple[str, ...] = ()

    def is_write_blocked(self, filename: str) -> bool:
        return is_write_blocked(self.paths.canonical(filename))

    def block_reason(self, filename: str) -> str | None:
        return block_reason(self.paths.canonical(filename))


_PREPARED: PreparedPersistence | None = None
# Completed barriers bind each resolved data volume to its own profile catalog.
_PROFILE_DIRS: dict[Path, Path] = {}


def _read(path: Path) -> Any:
    try:
        return atomic_read_json(path)
    except (ValueError, OSError) as exc:
        raise MigrationError(f"{path}: unreadable stored data") from exc


def scene_shape(payload: Any) -> str:
    """Distinguish real legacy output-state scenes from unified step scenes."""
    if isinstance(payload, dict) and SCHEMA_VERSION_KEY in payload:
        version = payload[SCHEMA_VERSION_KEY]
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or not 0 <= version <= DEFAULT_REGISTRY.current_version
        ):
            raise MigrationError("scenes.json: unsupported schema_version")
    records = payload.get("scenes") if isinstance(payload, dict) else payload
    if not isinstance(records, list):
        raise MigrationError("scenes.json: ambiguous scene container")
    if not records:
        return "empty"
    shapes = set()
    for record in records:
        if not isinstance(record, dict):
            raise MigrationError("scenes.json: invalid scene record")
        unified = any(k in record for k in ("steps", "actions", "items"))
        legacy = "outputs" in record
        if unified == legacy:
            raise MigrationError("scenes.json: ambiguous scene shape")
        shapes.add("unified" if unified else "legacy")
    if len(shapes) != 1:
        raise MigrationError("scenes.json: mixed scene shapes")
    shape = shapes.pop()
    migration.validate_payload(
        "scenes_v2.json" if shape == "unified" else "profiles.json",
        {"scenes" if shape == "unified" else "profiles": records},
    )
    return shape


def _as_migration_error(exc: Exception) -> MigrationError:
    """The same kind of error for callers, so that its advice fits."""
    kind = type(exc) if isinstance(exc, MigrationError) else StorageWriteError
    return kind(str(exc))


def _normalise(filename: str, payload: Any) -> dict:
    migration.validate_payload(filename, payload)
    return DEFAULT_REGISTRY.apply(filename, payload)[0]


def _contains(target: Any, source: Any) -> bool:
    if isinstance(source, dict):
        return isinstance(target, dict) and all(
            k in target and _contains(target[k], v)
            for k, v in source.items()
            if k not in (SCHEMA_VERSION_KEY, _IMPORT_KEY)
        )
    if isinstance(source, list):
        if not isinstance(target, list):
            return False
        if all(isinstance(r, dict) and "id" in r for r in source):
            by_id = {r.get("id"): r for r in target if isinstance(r, dict)}
            return all(r["id"] in by_id and _contains(by_id[r["id"]], r) for r in source)
        return target == source
    return target == source


def _imports(path: Path, payload: dict) -> dict:
    imports = payload.setdefault(_IMPORT_KEY, {})
    if not isinstance(imports, dict):
        raise MigrationError(f"{path}: invalid import provenance metadata")
    return imports


def _saved_part(scene: dict) -> dict:
    """The scene as this version writes it. A save of any scene writes all of them and fills in what an older version left out."""
    from scene_manager import Scene  # it needs this package itself

    written = {**scene, **Scene.from_dict(scene).to_dict(), "passcode_hash": scene.get("passcode_hash") or ""}
    return {key: value for key, value in written.items() if key not in _RUN_FIELDS}


def _same(older: Any, current: Any) -> bool:
    """Also when ``older`` has a PIN in clear text, which this version turned into a hash."""
    if older == current:
        return True
    return is_valid_passcode(older) and is_passcode_hash(current) and verify_passcode(older, current)


def _has_all_of(older: dict, current: dict) -> bool:
    return all(key in current and (_same if key == "passcode_hash" else eq)(value, current[key]) for key, value in older.items())


def _with_runs_of_both(older: dict, current: dict) -> dict:
    """``older`` replaces ``current``, but what ran in either version stays in the history."""
    here, there = current.get("execution_history") or [], older.get("execution_history") or []
    history = [*here, *(entry for entry in there if entry not in here)]
    return {
        **older,
        "execution_history": sorted(history, key=lambda entry: entry.get("timestamp") or ""),
        "last_executed": max(filter(None, (older.get("last_executed"), current.get("last_executed"))), default=None),
    }


def _compare_scenes(current: list, older: list, last_import: list) -> tuple[list, list, list]:
    """What an older release saved in ``scenes.json`` since the last import.

    :param last_import: the scenes of ``scenes.json`` as they were then; empty
        when that is not known, so that a scene rather comes back than gets lost.
    :returns: ``(scenes to add, scenes changed only there, scenes changed in both)``.
    """
    by_id = {scene["id"]: scene for scene in current}
    before = {scene["id"]: _saved_part(scene) for scene in last_import}
    added: list = []
    updated: list = []
    differing: list = []
    for scene in older:
        saved = _saved_part(scene)
        if before.get(scene["id"]) == saved:
            continue  # untouched by the older release: edited or deleted here at most
        if scene["id"] not in by_id:
            added.append(scene)
        elif not _has_all_of(saved, current_part := _saved_part(by_id[scene["id"]])):
            base = before.get(scene["id"])
            untouched_here = base is not None and base.keys() == current_part.keys() and _has_all_of(base, current_part)
            (updated if untouched_here else differing).append(scene)
    return added, updated, differing


def _scenes_of_last_import(source: Path, digest: Any) -> list:
    backup = migration.find_backup(source, digest)
    if backup is None:
        return []
    payload = _read(backup)
    if scene_shape(payload) != "unified":
        return []
    return _normalise(SCENES_V2_FILENAME, payload)["scenes"]


@dataclass(frozen=True)
class _Import:
    """The content an import writes, decided before anything is written."""

    content: dict
    digest: str
    added: list = field(default_factory=list)
    updated: list = field(default_factory=list)
    differing: list = field(default_factory=list)


def _plan_import(source: Path, target: Path, payload: Any, *, merge: bool = True) -> _Import | None:
    """Decide what an import of ``source`` writes; ``None`` when it is done already."""
    normalized = _normalise(target.name, payload)
    _imports(target, normalized)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if not target.exists():
        return _Import(normalized, digest)
    current = _normalise(target.name, _read(target))
    recorded = _imports(target, current).get(source.name)
    if recorded == digest:
        return None
    if target.name == SCENES_V2_FILENAME:
        last_import = _scenes_of_last_import(source, recorded)
        added, updated, differing = _compare_scenes(current["scenes"], normalized["scenes"], last_import)
        if (added or updated or differing) and not merge:
            raise MigrationError(f"{source}: changed while the hub was running; a restart takes its scenes over")
        newer = {scene["id"]: scene for scene in updated}
        current["scenes"] = [
            _with_runs_of_both(newer[scene["id"]], scene) if scene["id"] in newer else scene for scene in current["scenes"]
        ] + added
        return _Import(current, digest, added, updated, differing)
    # Shortcut dual files must agree, unless the backup shows that this alias was
    # imported before: older releases drop that note when they save shortcuts.
    imported_before = recorded is None and migration.find_backup(source, digest) is not None
    if not imported_before and not (_contains(current, normalized) and _contains(normalized, current)):
        raise MigrationError(f"conflicting {source} and {target}: source content is not represented")
    # Equivalent independent files need provenance too, so subsequent edits
    # and PIN rehashes do not turn an accepted import into a restart conflict.
    return _Import(current, digest)


def _import_catalog(source: Path, target: Path, payload: Any, *, merge: bool = True) -> None:
    """Preserve source bytes and record provenance for edits and PIN rehashes.

    The backups come first and the target is written once, so after a crash in
    between the next start does the same import again.
    """
    plan = _plan_import(source, target, payload, merge=merge)
    if plan is None:
        return
    if target.exists() and migration.write_backup(target, DEFAULT_REGISTRY.detect_version(_read(target))) is None:
        raise StorageWriteError(f"{target}: backup failed before recording import")
    backup = migration.write_backup(source, DEFAULT_REGISTRY.detect_version(payload))
    if backup is None:
        raise StorageWriteError(f"{source}: backup failed before import")
    for scene in plan.differing:
        _LOG.warning(
            "Scene %r (%s) was also changed in an older version of the hub. This version's scene stays in use; "
            "the older one is in %s",
            scene.get("name"),
            scene["id"],
            backup,
        )
    if plan.added and target.exists():
        names = ", ".join(repr(scene.get("name")) for scene in plan.added)
        _LOG.info("Added scenes saved by an older version of the hub: %s", names)
    if plan.updated:
        names = ", ".join(repr(scene.get("name")) for scene in plan.updated)
        _LOG.info("Took over scenes changed in an older version of the hub: %s", names)
    _imports(target, plan.content)[source.name] = plan.digest
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(target, plan.content)
    except OSError as exc:
        raise StorageWriteError(f"{target}: atomic import failed") from exc


def _require_imported_profile_source(source: Path, payload: Any, config_dir: Path) -> None:
    """A legacy profile source may coexist with an independent unified catalog.

    Import provenance permits later profile edits, including PIN rehashes. In a
    split layout, the config copy was serialized by the old-location importer:
    require equivalent complete content before trusting that copy's digest.

    A catalog without any note was written by a release that keeps none. That
    release reads its profiles only from ``profiles.json``, and so do we.
    """
    profiles = config_dir / "profiles.json"
    migration.assert_writable(profiles)
    if profiles.exists():
        current = _normalise(profiles.name, _read(profiles))
        imports = _imports(profiles, current)
        if source.name not in imports:
            return
        config_source = config_dir / SCENES_LEGACY_FILENAME
        if config_source.exists():
            copied = _read(config_source)
            if (
                copied == payload
                and imports.get(source.name) == hashlib.sha256(config_source.read_bytes()).hexdigest()
            ):
                return
    raise MigrationError(
        f"conflicting {source} and {source.with_name(SCENES_V2_FILENAME)}: "
        "legacy source has no matching profile import provenance"
    )


def _scene_envelope(payload: Any) -> dict:
    return payload if isinstance(payload, dict) else {"scenes": payload}


def prepare_scene_files(data_dir: Path, *, config_dir: Path | None = None, merge: bool | None = None) -> None:
    data_dir = Path(data_dir).resolve()
    if merge is None:
        # Once the barrier is done the hub runs, with its scenes in memory.
        merge = data_dir not in _PROFILE_DIRS
    if config_dir is None:
        # Standalone readers/writers reuse only this installation's completed
        # barrier. An unrelated prepared volume cannot authorize coexistence.
        config_dir = _PROFILE_DIRS.get(data_dir, data_dir)
    target = data_dir / SCENES_V2_FILENAME
    legacy = data_dir / SCENES_LEGACY_FILENAME
    try:
        migration.assert_writable(target)
        if target.exists():
            _normalise(target.name, _read(target))
        if legacy.exists():
            payload = _read(legacy)
            shape = scene_shape(payload)
            if shape in ("unified", "empty"):
                _import_catalog(legacy, target, _scene_envelope(payload), merge=merge)
            elif target.exists():
                _require_imported_profile_source(legacy, payload, Path(config_dir).resolve())
    except (MigrationError, OSError) as exc:
        migration.block_path(target, str(exc))
        migration.block_path(legacy, str(exc))
        raise _as_migration_error(exc) from exc


def prepare_shortcut_files(data_dir: Path) -> None:
    target = Path(data_dir) / SHORTCUTS_SHIPPED_FILENAME
    alias = Path(data_dir) / SHORTCUTS_ALIAS_FILENAME
    try:
        migration.assert_writable(target)
        if target.exists():
            _normalise(target.name, _read(target))
        if alias.exists():
            _import_catalog(alias, target, _read(alias))
    except (MigrationError, OSError) as exc:
        migration.block_path(target, str(exc))
        migration.block_path(alias, str(exc))
        raise _as_migration_error(exc) from exc


def prepare_profile_file(config_dir: Path) -> None:
    target = Path(config_dir) / "profiles.json"
    source = Path(config_dir) / "scenes.json"
    migration.assert_writable(target)
    if target.exists() or not source.exists():
        return
    try:
        payload = _read(source)
        shape = scene_shape(payload)
        if shape == "legacy":
            envelope = dict(payload) if isinstance(payload, dict) else {"scenes": payload}
            envelope["profiles"] = envelope.pop("scenes")
            _import_catalog(source, target, envelope)
    except (MigrationError, OSError) as exc:
        migration.block_path(target, str(exc))
        raise _as_migration_error(exc) from exc


def prepare_runtime_storage(
    *, config_dir: Path, data_dir: Path, legacy_data_dirs: tuple[Path, ...] = ()
) -> PreparedPersistence:
    """Prepare one installation, optionally importing explicitly selected old volumes.

    Config catalogs may have lived in this installation's data directory in
    older versions. Other checkout/volume locations are never inferred from
    process globals; moving those catalogs requires ``legacy_data_dirs``.
    """
    global _PREPARED
    from persistence import migrate_legacy_file

    config_dir, data_dir = Path(config_dir).resolve(), Path(data_dir).resolve()
    _PROFILE_DIRS.pop(data_dir, None)
    paths = PersistencePaths(
        config_dir, data_dir, {n: config_dir / n for n in _CONFIG_FILENAMES}, {n: data_dir / n for n in _DATA_FILENAMES}
    )
    targets = list(dict.fromkeys([*paths.expected_config_files.values(), *paths.expected_data_files.values()]))
    extras = list(dict.fromkeys([config_dir / "scenes.json", data_dir / "scenes.json", data_dir / "shortcuts.json"]))
    results = []
    # Explicit preparation is the recovery boundary; unrelated paths retain
    # their failures. Validation below re-blocks any still-unsafe file.
    for path in targets + extras:
        migration._WRITE_FAILURES.pop(path, None)
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        # Preflight the complete inventory before any conversion or default writer.
        for path in targets + extras:
            if path.exists():
                try:
                    if path.name == "scenes.json":
                        scene_shape(_read(path))
                    else:
                        _normalise(path.name, _read(path))
                except MigrationError as exc:
                    # Shape errors know only the file name; the user needs the folder too.
                    raise exc if str(path) in str(exc) else type(exc)(f"{path}: {exc}") from exc
        legacy_scenes = data_dir / SCENES_LEGACY_FILENAME
        if (data_dir / SCENES_V2_FILENAME).exists() and legacy_scenes.exists():
            payload = _read(legacy_scenes)
            if scene_shape(payload) == "legacy":
                # Existing competing catalogs must already have a demonstrated
                # import; do not manufacture provenance while resolving a conflict.
                _require_imported_profile_source(legacy_scenes, payload, config_dir)
            else:
                _plan_import(legacy_scenes, data_dir / SCENES_V2_FILENAME, _scene_envelope(payload))
        alias = data_dir / SHORTCUTS_ALIAS_FILENAME
        if alias.exists():
            _plan_import(alias, data_dir / SHORTCUTS_SHIPPED_FILENAME, _read(alias))
        for path in targets + extras:
            sources = legacy_data_dirs
            if path.parent == config_dir and path.name in _CONFIG_FILENAMES:
                sources = (data_dir, *sources)
            # Old output-state scenes in the installation's data directory
            # can supply profiles, while unified scenes belong only to data.
            if path == config_dir / "scenes.json" and not path.exists():
                source = data_dir / "scenes.json"
                if source.exists() and scene_shape(_read(source)) == "legacy":
                    sources = (data_dir, *sources)
            migrate_legacy_file(path, path.name, legacy_dirs=sources)
        prepare_profile_file(config_dir)
        prepare_scene_files(data_dir, config_dir=config_dir)
        prepare_shortcut_files(data_dir)
        for path in targets:
            result = migration.migrate_data_file(path)
            results.append(result)
            if result.status in ("unreadable", "unsupported"):
                raise MigrationError(f"{path}: {result.status} stored data")
        for path in extras:
            if path.exists() and path not in targets:
                version = DEFAULT_REGISTRY.detect_version(_read(path))
                results.append(MigrationResult(path=path, status="preserved", from_version=version, to_version=version))
    except (MigrationError, OSError) as exc:
        # Fail closed for this resolved installation; no manager may seed a
        # missing target after a failed alias/import operation.
        for path in targets + extras:
            migration.block_path(path, str(exc))
        _PREPARED = PreparedPersistence(paths, tuple(results), {str(p): str(exc) for p in targets + extras})
        raise _as_migration_error(exc) from exc
    _PREPARED = PreparedPersistence(paths, tuple(results))
    _PROFILE_DIRS[data_dir] = config_dir
    return _PREPARED


def prepared_persistence() -> PreparedPersistence | None:
    return _PREPARED


def _actual_path(path: Path | str) -> Path:
    path = Path(path)
    if path.parent == Path(".") and _PREPARED:
        try:
            return _PREPARED.paths.canonical(path.name)
        except KeyError:
            pass
    return path.resolve()


def is_write_blocked(path: Path | str) -> bool:
    try:
        migration.assert_writable(_actual_path(path))
        return False
    except MigrationError:
        return True


def block_reason(path: Path | str) -> str | None:
    try:
        migration.assert_writable(_actual_path(path))
        return None
    except MigrationError as exc:
        return str(exc)


def reset_preparation() -> None:
    global _PREPARED
    _PREPARED = None
    _PROFILE_DIRS.clear()
    migration._WRITE_FAILURES.clear()
