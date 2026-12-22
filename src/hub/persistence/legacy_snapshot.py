"""One consistent, read-only view of a single-matrix installation's saved files (P2).

The multi-matrix migration starts from this: the parsed files, and the
non-secret source manifest whose digest ``multi_matrix_migration`` records. The
rules are in ``docs/api/MULTI_MATRIX_LEGACY_SNAPSHOT_V1.md``.

Nothing is written, not even a lock file, so a running hub is never held up.
Saves replace a file whole, so each read is complete; every file is then read a
second time, and any difference refuses the snapshot. That does not keep a
writer out afterwards. The activation step reads the manifest again and must
have stopped writers before it relies on the answer.

A revision never depends on a passcode, only on whether one is set.

Two limits for the code that uses this. The files with the matrix address and
the access PINs are not covered, so the migration must track changes to those
itself. And a file that changes and changes back between the two reads is not
noticed.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .migrations import CURRENT_SCHEMA_VERSION, SCHEMA_VERSION_KEY, validate_payload
from .startup import scene_shape

ProblemCode = Literal["unreadable", "invalid_json", "unsupported_version", "invalid_records", "changed_during_read"]

#: Every file the snapshot covers, named by role. One filename can serve two roles.
SLOTS: tuple[str, ...] = (
    "config/profiles.json",
    "config/cec_macros.json",
    "config/scenes.json",
    "data/scenes_v2.json",
    "data/system_shortcuts.json",
    "data/dashboard_layout.json",
    "data/device_settings.json",
    "data/flic_buttons.json",
    "data/scenes.json",
    "data/shortcuts.json",
)

#: Without O_NONBLOCK, opening a pipe would wait for a writer. Windows has no such flag and no such file.
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)

_PASSCODE_KEY = "passcode_hash"
#: Import bookkeeping. It holds digests of whole files, passcodes included.
_IMPORTS_KEY = "_runtime_imports"


@dataclass(frozen=True)
class SnapshotProblem:
    slot: str
    code: ProblemCode


class SnapshotError(ValueError):
    """No snapshot was taken. Names files and codes, never their content."""

    def __init__(self, problems: tuple[SnapshotProblem, ...]) -> None:
        super().__init__(", ".join(f"{p.slot}: {p.code}" for p in problems))
        self.problems = problems


@dataclass(frozen=True)
class SnapshotFile:
    slot: str
    revision: str
    #: Parsed as stored, not migrated. Holds passcode hashes, so it stays out of ``repr``.
    content: Any = field(repr=False)


@dataclass(frozen=True)
class LegacySnapshot:
    files: tuple[SnapshotFile, ...]

    def source_manifest(self, installation_id: str) -> dict[str, Any]:
        """The manifest ``multi_matrix_migration.source_digest`` takes."""
        return {
            "installation_id": installation_id,
            "records": [{"name": file.slot, "revision": file.revision} for file in self.files],
        }


def take_legacy_snapshot(config_dir: Path, data_dir: Path) -> LegacySnapshot:
    """Read every saved file, or raise :class:`SnapshotError` listing every problem."""
    config_dir, data_dir = Path(config_dir), Path(data_dir)
    paths = _slot_paths(config_dir, data_dir)
    files: list[SnapshotFile] = []
    problems: list[SnapshotProblem] = []
    first: dict[str, bytes | None] = {}
    for slot, path in paths.items():
        try:
            first[slot] = data = _read(path)
        except OSError:
            problems.append(SnapshotProblem(slot, "unreadable"))
            continue
        if data is None:
            continue
        parsed = _parse(slot, data)
        if isinstance(parsed, SnapshotFile):
            files.append(parsed)
        else:
            problems.append(SnapshotProblem(slot, parsed))
    if not problems:
        # Whether both roles are one directory can change as well, so it is looked up again.
        paths = _slot_paths(config_dir, data_dir)
        problems = [
            SnapshotProblem(slot, "changed_during_read")
            for slot in SLOTS
            if (_differs(paths[slot], first.get(slot)) if slot in paths else first.get(slot) is not None)
        ]
    if problems:
        raise SnapshotError(tuple(problems))
    return LegacySnapshot(tuple(files))


def _slot_paths(config_dir: Path, data_dir: Path) -> dict[str, Path]:
    roles = {"config": config_dir, "data": data_dir}
    paths = {slot: roles[slot.split("/")[0]] / slot.split("/")[1] for slot in SLOTS}
    try:
        shared = os.path.samefile(config_dir, data_dir)
    except OSError:
        # Unlike Path.resolve, this does not raise for a link that leads back to itself.
        shared = Path(os.path.realpath(config_dir)) == Path(os.path.realpath(data_dir))
    if shared:  # one scenes.json, recorded once
        del paths["data/scenes.json"]
    return paths


def _read(path: Path) -> bytes | None:
    """The file's bytes, or None when there is no such file."""
    try:
        _require_regular(path.stat())  # some other objects do something when they are opened
        handle = os.open(path, _OPEN_FLAGS)
        try:
            _require_regular(os.fstat(handle))  # the name may stand for another object by now
            with os.fdopen(handle, "rb", closefd=False) as file:
                return file.read()
        finally:
            os.close(handle)
    except FileNotFoundError:
        # A link that leads nowhere, also one to the directory, hides files. That is not the same as having none.
        if any(os.path.lexists(part) and not part.exists() for part in (path, *path.parents)):
            raise
        return None


def _require_regular(status: os.stat_result) -> None:
    if not stat.S_ISREG(status.st_mode):
        raise OSError("not a regular file")


def _differs(path: Path, before: bytes | None) -> bool:
    try:
        return _read(path) != before
    except OSError:
        return True


def _parse(slot: str, data: bytes) -> SnapshotFile | ProblemCode:
    filename = slot.split("/")[1]
    try:
        content = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_refuse_constant)
        # Half a surrogate pair is refused everywhere, also where the revision leaves the text out.
        json.dumps(content, ensure_ascii=False).encode("utf-8")
        revision = hashlib.sha256(canonical_content(content)).hexdigest()
    except (ValueError, RecursionError):
        return "invalid_json"
    if isinstance(content, dict) and SCHEMA_VERSION_KEY in content:
        version = content[SCHEMA_VERSION_KEY]
        if type(version) is not int or not 0 <= version <= CURRENT_SCHEMA_VERSION:
            return "unsupported_version"
    try:
        # scenes.json has held both scene formats; the write-side validator takes only the older one.
        scene_shape(content) if filename == "scenes.json" else validate_payload(filename, content)
    except (ValueError, TypeError, AttributeError):
        return "invalid_records"
    return SnapshotFile(slot, revision, content)


def canonical_content(content: Any) -> bytes:
    """The bytes a revision is taken from: stable order, no passcodes, no import bookkeeping."""
    if isinstance(content, dict):
        content = {key: value for key, value in content.items() if key != _IMPORTS_KEY}
    return json.dumps(
        _without_passcodes(content), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _without_passcodes(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: isinstance(item, str) and item != "" if key == _PASSCODE_KEY else _without_passcodes(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_passcodes(item) for item in value]
    return value


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate object key")
    return result


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")
