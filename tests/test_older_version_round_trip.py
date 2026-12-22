"""Upgrade, go back, save something in the published version, upgrade again.

``fixtures/published_2026_10`` holds files the published version of October 2026 wrote.
It keeps its scenes in ``scenes.json``, which this version only imports, and rewrites the
other files without ``schema_version`` and without anything it does not know.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
from pathlib import Path

import pytest

from hub.persistence import MigrationError, prepare_runtime_storage, reset_preparation
from hub.persistence.migrations import StorageWriteError
from hub.runtime.managers import RuntimeManagers, create_managers
from scene_manager import SceneManager, SceneStep

PUBLISHED = Path(__file__).parent / "fixtures/published_2026_10"
FIRST = "S evening"


@pytest.fixture(autouse=True)
def _fresh():
    reset_preparation()
    yield
    reset_preparation()


@pytest.fixture
def data(tmp_path: Path) -> Path:
    shutil.copytree(PUBLISHED, tmp_path / "data")
    return tmp_path / "data"


def start(data: Path) -> RuntimeManagers:
    reset_preparation()
    return create_managers(prepare_runtime_storage(config_dir=data, data_dir=data))


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def scenes(hub: RuntimeManagers) -> list[str]:
    return sorted(scene.name for scene in hub.scenes.list_scenes())


def by_name(hub: RuntimeManagers, name: str):
    return next(scene for scene in hub.scenes.list_scenes() if scene.name == name)


def write_as_published(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def save_in_published(data: Path, *, add: str | None = None, **changes: object) -> None:
    """What the published version leaves behind after changing its first scene or adding one."""
    stored = read(data / "scenes.json")["scenes"]
    stored[0].update(changes)
    if add:
        stored.append({**stored[0], "id": f"scene_{add}", "name": add})
    write_as_published(data / "scenes.json", {"scenes": stored})


def files(data: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in data.iterdir() if path.suffix != ".lock"}


def backups(data: Path) -> dict[str, bytes]:
    return {name: content for name, content in files(data).items() if name.endswith(".bak")}


def test_everything_saved_in_either_version_is_there_after_each_upgrade(data: Path) -> None:
    hub = start(data)
    assert scenes(hub) == [FIRST]
    hub.scenes.create_scene("Made here", steps=[SceneStep("profile", "p-evening")])
    hub.profiles.create_profile("here", "Profile made here", {2: {"input": 5}})

    for round_trip in ("one", "two"):
        # Every shared file as the published version writes it: known content only, no schema_version.
        for name, key in (("profiles.json", "profiles"), ("cec_macros.json", "macros"), ("dashboard_layout.json", "cards")):
            write_as_published(data / name, {"version": 2 if key == "profiles" else 1, key: read(data / name)[key]})
        shortcuts = {k: v for k, v in read(data / "system_shortcuts.json").items() if isinstance(v, dict) and k[0] != "_"}
        shortcuts["beep_on"]["label"] = f"Beep {round_trip}"
        write_as_published(data / "system_shortcuts.json", shortcuts)
        stored = read(data / "profiles.json")
        stored["profiles"].append({**stored["profiles"][0], "id": round_trip, "name": round_trip})
        write_as_published(data / "profiles.json", stored)
        save_in_published(data, add=round_trip)
        older_files, older_backups = files(data), backups(data)

        hub = start(data)
        assert {FIRST, "Made here", round_trip} <= set(scenes(hub))
        assert {"p-evening", "here", round_trip} <= {profile["id"] for profile in hub.profiles.list_profiles()}
        assert read(data / "system_shortcuts.json")["beep_on"]["label"] == f"Beep {round_trip}"
        assert len(read(data / "cec_macros.json")["macros"]) == 1
        # Every byte the older version left can still be read, and no earlier backup changed.
        kept = backups(data)
        for name in ("profiles.json", "scenes.json", "system_shortcuts.json", "cec_macros.json", "dashboard_layout.json"):
            assert older_files[name] in kept.values(), name
        assert older_backups.items() <= kept.items()

        # A start without a change in between writes nothing at all.
        before = files(data)
        start(data)
        assert files(data) == before
    assert scenes(hub) == sorted([FIRST, "Made here", "one", "two"])


def test_a_scene_changed_in_both_versions_stays_and_the_older_one_is_named(data: Path, caplog) -> None:
    hub = start(data)
    hub.scenes.update_scene(by_name(hub, FIRST).id, name="Changed here")
    save_in_published(data, name="Changed there", icon="X")
    older = (data / "scenes.json").read_bytes()

    caplog.set_level(logging.INFO, "hub.persistence")
    hub = start(data)
    assert scenes(hub) == ["Changed here"]
    line, = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    backup = data / "scenes.json.v0.2.bak"
    assert "'Changed there'" in line and str(backup) in line
    assert backup.read_bytes() == older

    caplog.clear()
    start(data)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_a_scene_changed_only_there_is_taken_over_each_time(data: Path, caplog) -> None:
    hub = start(data)
    assert scenes(hub) == [FIRST]
    exclusion = {"p-evening": {"1": {"scaler": True}}}
    for changes in ({"name": "Changed there"}, {"overrides": exclusion}, {"overrides": {}}, {"name": "Once more"}):
        save_in_published(data, **changes)
        hub = start(data)
        scene, = read(data / "scenes_v2.json")["scenes"]
        assert {key: scene[key] for key in changes} == changes
    assert scenes(hub) == ["Once more"]
    assert "was also changed" not in caplog.text


@pytest.mark.parametrize("pin", ["", "2468"], ids=["no PIN", "a PIN in clear text"])
def test_saving_another_scene_here_is_no_change_of_this_one(data: Path, caplog, pin: str) -> None:
    save_in_published(data, passcode_hash=pin)
    hub = start(data)
    hub.scenes.create_scene("Unrelated")  # writes every scene, with all that this version knows about it
    save_in_published(data, name="Changed there")
    hub = start(data)
    assert scenes(hub) == ["Changed there", "Unrelated"]
    assert by_name(hub, "Changed there").is_password_protected() == bool(pin)
    assert "was also changed" not in caplog.text


def test_runs_of_both_versions_stay_in_the_history(data: Path) -> None:
    hub = start(data)
    by_name(hub, FIRST).record_execution("success", 1)
    hub.scenes._save()
    here, = by_name(hub, FIRST).execution_history
    there = {**here.to_dict(), "timestamp": "2999-01-01T00:00:00+00:00", "status": "error"}
    save_in_published(data, name="Changed there", execution_history=[there], last_executed=there["timestamp"])
    hub = start(data)
    scene = by_name(hub, "Changed there")
    assert [entry.to_dict() for entry in scene.execution_history] == [here.to_dict(), there]
    assert scene.last_executed == there["timestamp"]
    save_in_published(data, name="Once more", execution_history=[], last_executed=None)
    scene = by_name(start(data), "Once more")
    assert len(scene.execution_history) == 2 and scene.last_executed == there["timestamp"]


def test_removing_an_exclusion_in_the_older_version_is_a_difference(data: Path, caplog) -> None:
    exclusion = {"p-evening": {"1": {"scaler": True}}}
    save_in_published(data, overrides=exclusion)
    hub = start(data)
    hub.scenes.update_scene(by_name(hub, FIRST).id, name="Changed here")
    save_in_published(data, overrides={})
    start(data)
    assert "was also changed in an older version" in caplog.text


def test_a_scene_changed_only_here_is_no_conflict(data: Path, caplog) -> None:
    hub = start(data)
    hub.scenes.update_scene(by_name(hub, FIRST).id, name="Changed here")
    save_in_published(data, add="Another")
    assert scenes(start(data)) == ["Another", "Changed here"]
    assert "was also changed" not in caplog.text


@pytest.mark.parametrize("there", [
    {},
    {"last_executed": "2026-12-01T20:00:00+00:00", "execution_history": [{"status": "success"}]},
], ids=["untouched", "only started"])
def test_a_scene_deleted_here_does_not_come_back(data: Path, there: dict) -> None:
    hub = start(data)
    hub.scenes.delete_scene(by_name(hub, FIRST).id)
    save_in_published(data, add="Another", **there)
    assert scenes(start(data)) == ["Another"]
    # Also not in a later round, when the import before was itself such a merge.
    save_in_published(data, add="Third")
    assert scenes(start(data)) == ["Another", "Third"]


def test_a_scene_deleted_here_but_changed_there_comes_back(data: Path) -> None:
    hub = start(data)
    hub.scenes.delete_scene(by_name(hub, FIRST).id)
    save_in_published(data, name="Changed there")
    assert scenes(start(data)) == ["Changed there"]


def test_without_the_backup_of_the_last_import_a_deleted_scene_comes_back(data: Path) -> None:
    """Then nothing tells whether it was deleted here or made there, and a scene too many is no loss."""
    hub = start(data)
    hub.scenes.delete_scene(by_name(hub, FIRST).id)
    (data / "scenes.json.v0.bak").unlink()
    save_in_published(data, add="Another")
    assert scenes(start(data)) == ["Another", FIRST]


def test_a_save_never_drops_scenes_the_older_version_wrote_while_the_hub_runs(data: Path) -> None:
    hub = start(data)
    save_in_published(data, add="Written meanwhile")
    before = files(data)
    assert hub.scenes.create_scene("Here")[1] == "Failed to save"
    assert files(data) == before
    assert scenes(start(data)) == [FIRST, "Written meanwhile"]


def test_only_a_start_takes_over_scenes_not_a_second_reader(data: Path) -> None:
    """The scenes in memory would not have them, and the next save would remove them."""
    start(data)
    save_in_published(data, add="Written meanwhile")
    with pytest.raises(MigrationError, match="a restart takes its scenes over"):
        SceneManager(data)


def test_shortcuts_changed_there_start_although_an_old_alias_file_exists(data: Path) -> None:
    (data / "system_shortcuts.json").rename(data / "shortcuts.json")
    start(data)
    changed = {k: v for k, v in read(data / "system_shortcuts.json").items() if isinstance(v, dict) and k[0] != "_"}
    changed["beep_on"]["label"] = "Changed there"
    write_as_published(data / "system_shortcuts.json", changed)
    start(data)
    start(data)
    assert read(data / "system_shortcuts.json")["beep_on"]["label"] == "Changed there"


def test_a_full_disk_stops_the_start_changes_nothing_and_says_to_make_room(data: Path, monkeypatch) -> None:
    start(data)
    save_in_published(data, add="Made there")
    before = files(data)

    def full(*_: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", full)
        with pytest.raises(StorageWriteError, match="scenes") as error:
            start(data)
    assert "free space" in error.value.advice
    assert files(data) == before
    assert scenes(start(data)) == ["Made there", FIRST]


class Crash(BaseException):
    """The power is gone: nothing after this runs."""


@pytest.mark.parametrize("moment", ["before", "after", "half a backup"])
def test_after_a_crash_at_any_write_the_next_start_works(data: Path, tmp_path: Path, monkeypatch, moment: str) -> None:
    hub = start(data)
    hub.scenes.create_scene("Made here")
    hub.scenes.update_scene(by_name(hub, FIRST).id, name="Changed here")
    for name, key in (("profiles.json", "profiles"), ("cec_macros.json", "macros")):
        write_as_published(data / name, {"version": 7, key: read(data / name)[key]})
    save_in_published(data, add="Made there", name="Changed there")

    whole = tmp_path / "whole"
    shutil.copytree(data, whole)
    hub = start(whole)
    expected = scenes(hub), files(whole)
    assert expected[0] == ["Changed here", "Made here", "Made there"]

    replace, copy = os.replace, shutil.copy2
    crashes = 0
    while True:
        attempt = tmp_path / f"crash-{crashes}"
        shutil.copytree(data, attempt)
        left = crashes

        def crash_at(write, *args):
            nonlocal left
            left -= 1
            if left >= 0:
                return write(*args)
            if moment == "after":
                write(*args)
            elif moment == "half a backup":
                Path(args[1]).write_bytes(Path(args[0]).read_bytes()[:20])
            raise Crash

        with monkeypatch.context() as patch:
            if moment == "half a backup":
                patch.setattr(shutil, "copy2", lambda *args: crash_at(copy, *args))
            else:
                patch.setattr(os, "replace", lambda *args: crash_at(replace, *args))
            try:
                start(attempt)
                break
            except Crash:
                crashes += 1
        assert (scenes(start(attempt)), files(attempt)) == expected, f"crash at write {crashes}"
    # Scenes: source backup, target backup, target. Two shared files: backup and file each.
    assert crashes == (4 if moment == "half a backup" else 7)
