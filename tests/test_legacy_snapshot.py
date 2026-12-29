"""P2: the read-only snapshot of a single-matrix installation's saved files.

The fixture ``legacy_snapshot_v1.json`` holds expected results worked out by
hand by another model family, from the rules in
``docs/api/MULTI_MATRIX_LEGACY_SNAPSHOT_V1.md`` and without this code.
Change the rules and the fixture together, never the fixture to fit the code.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from hub.persistence import legacy_snapshot
from hub.persistence.legacy_snapshot import SnapshotError, take_legacy_snapshot
from hub.persistence.multi_matrix_migration import source_digest

pytestmark = pytest.mark.mock

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "multi_matrix" / "legacy_snapshot_v1.json").read_text(encoding="utf-8")
)


class Installation:
    """Fictional config and data directories, with the case's change between the two reads."""

    def __init__(self, root: Path, *, same_directory: bool = False) -> None:
        self.config = root / "config"
        self.data = self.config if same_directory else root / "data"
        self.config.mkdir()
        self.data.mkdir(exist_ok=True)
        self.denied: set[Path] = set()

    def path(self, slot: str) -> Path:
        role, name = slot.split("/")
        return (self.config if role == "config" else self.data) / name

    def put(self, slot: str, content: Any) -> None:
        path = self.path(slot)
        if content is None:
            path.unlink()
        elif isinstance(content, str):
            path.write_bytes(content.encode("utf-8"))
        elif content["kind"] == "directory":
            path.mkdir()
        else:
            path.write_bytes(content["text"].encode("utf-8"))
            self.denied.add(path)

    def tree(self) -> dict[str, bytes | None]:
        root = self.config.parent
        return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_independent_vectors(case, tmp_path, monkeypatch):
    installation = Installation(tmp_path, same_directory=case["same_directory"])
    for slot, content in case["files"].items():
        installation.put(slot, content)

    real_read, real_differs = legacy_snapshot._read, legacy_snapshot._differs
    pending = dict(case["second_read"])

    def read(path: Path) -> bytes | None:
        if path in installation.denied:
            raise PermissionError("denied")
        return real_read(path)

    def differs(path: Path, before: bytes | None) -> bool:
        while pending:
            installation.put(*pending.popitem())
        return real_differs(path, before)

    monkeypatch.setattr(legacy_snapshot, "_read", read)
    monkeypatch.setattr(legacy_snapshot, "_differs", differs)

    expected = case["expected"]
    if expected["ok"]:
        snapshot = take_legacy_snapshot(installation.config, installation.data)
        assert [(file.slot, file.revision) for file in snapshot.files] == [
            (slot, hashlib.sha256(text.encode("utf-8")).hexdigest()) for slot, text in expected["canonical"].items()
        ]
    else:
        with pytest.raises(SnapshotError) as refused:
            take_legacy_snapshot(installation.config, installation.data)
        assert [{"slot": p.slot, "code": p.code} for p in refused.value.problems] == expected["problems"]


def test_the_manifest_is_accepted_and_notices_a_change(tmp_path):
    installation = Installation(tmp_path)
    installation.put("data/scenes_v2.json", '{"scenes": [{"id": "a", "name": "One"}]}')
    before = take_legacy_snapshot(installation.config, installation.data).source_manifest("install-a")
    assert before == take_legacy_snapshot(installation.config, installation.data).source_manifest("install-a")
    installation.put("data/scenes_v2.json", '{"scenes": [{"id": "a", "name": "Two"}]}')
    after = take_legacy_snapshot(installation.config, installation.data).source_manifest("install-a")
    assert source_digest(before) != source_digest(after)


def test_nothing_is_written(tmp_path):
    installation = Installation(tmp_path)
    installation.put("data/scenes.json", '{"scenes": [{"id": "a", "outputs": {"1": {"input": 2}}}]}')
    before = installation.tree()
    take_legacy_snapshot(installation.config, installation.data)
    assert installation.tree() == before


def test_stored_passcodes_and_content_are_not_printed(tmp_path):
    installation = Installation(tmp_path)
    installation.put("config/profiles.json", '{"profiles": [{"id": "a", "passcode_hash": "8642"}]}')
    assert "8642" not in repr(take_legacy_snapshot(installation.config, installation.data))
    installation.put("data/flic_buttons.json", '{"x": "8642"')
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(installation.config, installation.data)
    assert str(refused.value) == "data/flic_buttons.json: invalid_json"


def test_a_dangling_link_is_not_a_missing_file(tmp_path):
    installation = Installation(tmp_path)
    try:
        installation.path("data/scenes_v2.json").symlink_to(tmp_path / "gone.json")
    except OSError:
        pytest.skip("this session may not create symbolic links")
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(installation.config, installation.data)
    assert str(refused.value) == "data/scenes_v2.json: unreadable"


def link_directory(link: Path, target: Path) -> None:
    """A directory link; on Windows a junction, which needs no special right."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def unlink_directory(link: Path) -> None:
    os.rmdir(link) if os.name == "nt" else link.unlink()


@pytest.mark.parametrize("shared_first", [True, False])
def test_a_directory_that_becomes_another_one_is_a_change(tmp_path, monkeypatch, shared_first):
    scenes = '{"scenes": [{"id": "a", "outputs": {"1": {"input": 2}}}]}'
    config, other, data = tmp_path / "config", tmp_path / "other", tmp_path / "data"
    for directory in (config, other):
        directory.mkdir()
        (directory / "scenes.json").write_text(scenes, encoding="utf-8")
    before, after = (config, other) if shared_first else (other, config)
    link_directory(data, before)
    real, calls = legacy_snapshot._slot_paths, []

    def slot_paths(config_dir: Path, data_dir: Path) -> dict[str, Path]:
        calls.append(1)
        if len(calls) == 2:
            unlink_directory(data)
            link_directory(data, after)
        return real(config_dir, data_dir)

    monkeypatch.setattr(legacy_snapshot, "_slot_paths", slot_paths)
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(config, data)
    assert str(refused.value) == "data/scenes.json: changed_during_read"


def test_a_directory_link_that_leads_nowhere_is_not_an_empty_directory(tmp_path):
    config, data, target = tmp_path / "config", tmp_path / "data", tmp_path / "target"
    config.mkdir()
    target.mkdir()
    link_directory(data, target)
    target.rmdir()
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(config, data)
    assert {problem.code for problem in refused.value.problems} == {"unreadable"}
    assert {problem.slot for problem in refused.value.problems} == {s for s in legacy_snapshot.SLOTS if s.startswith("data/")}


@pytest.mark.parametrize("from_the_start", [True, False])
def test_a_directory_link_that_leads_back_to_itself_is_reported(tmp_path, monkeypatch, from_the_start):
    config, data, target, back = (tmp_path / name for name in ("config", "data", "target", "back"))
    for directory in (config, target):
        directory.mkdir()
    (target / "scenes_v2.json").write_text('{"scenes": []}', encoding="utf-8")
    link_directory(data, target)
    real, calls = legacy_snapshot._slot_paths, []

    def slot_paths(config_dir: Path, data_dir: Path) -> dict[str, Path]:
        calls.append(1)
        if len(calls) == (1 if from_the_start else 2):
            unlink_directory(data)
            back.mkdir()  # a junction can only be made to a directory that exists
            link_directory(data, back)
            back.rmdir()
            link_directory(back, data)
        return real(config_dir, data_dir)

    monkeypatch.setattr(legacy_snapshot, "_slot_paths", slot_paths)
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(config, data)
    problems = {problem.slot: problem.code for problem in refused.value.problems}
    assert problems["data/scenes_v2.json"] == ("unreadable" if from_the_start else "changed_during_read")
    assert all(slot.startswith("data/") for slot in problems)


def test_the_opened_object_must_be_a_regular_file(tmp_path, monkeypatch):
    installation = Installation(tmp_path)
    installation.put("data/scenes_v2.json", '{"scenes": []}')
    monkeypatch.setattr(legacy_snapshot.os, "fstat", lambda handle: os.stat(tmp_path))
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(installation.config, installation.data)
    assert str(refused.value) == "data/scenes_v2.json: unreadable"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_that_replaces_a_file_does_not_block(tmp_path, monkeypatch):
    installation = Installation(tmp_path)
    regular = tmp_path / "regular"
    regular.write_text("{}", encoding="utf-8")
    pipe = installation.path("data/scenes_v2.json")
    os.mkfifo(pipe)
    real = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, **options: real(regular if self == pipe else self, **options))
    # A read that waits for a writer gets one after five seconds, so this fails instead of hanging.
    writers: list[int] = []
    rescue = threading.Timer(5, lambda: writers.append(os.open(pipe, os.O_RDWR | os.O_NONBLOCK)))
    rescue.start()
    try:
        with pytest.raises(SnapshotError) as refused:
            take_legacy_snapshot(installation.config, installation.data)
    finally:
        rescue.cancel()
        rescue.join()
        for writer in writers:
            os.close(writer)
    assert not writers, "the read waited for a writer"
    assert str(refused.value) == "data/scenes_v2.json: unreadable"


@pytest.mark.parametrize("text", [
    '{"_runtime_imports": {"a": "\\ud800"}, "profiles": []}',
    '{"profiles": [{"id": "a", "name": "A", "passcode_hash": "\\ud800"}]}',
])
def test_half_a_surrogate_pair_is_refused_where_the_revision_leaves_it_out(tmp_path, text):
    installation = Installation(tmp_path)
    installation.put("config/profiles.json", text)
    with pytest.raises(SnapshotError) as refused:
        take_legacy_snapshot(installation.config, installation.data)
    assert str(refused.value) == "config/profiles.json: invalid_json"
