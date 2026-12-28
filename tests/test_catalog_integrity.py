"""Invalid catalogs must fail before migration or publication."""

import json

import pytest

from config import ProfileManager
from hub.persistence import MigrationError, migrations
from system_shortcuts import SystemShortcutManager


@pytest.fixture(autouse=True)
def isolated_blocked_paths(monkeypatch):
    # Pytest can reuse a temporary path when successful cases are discarded.
    monkeypatch.setattr(migrations, "_WRITE_FAILURES", {})


@pytest.mark.parametrize("field", ["enabled", "audio_mute"])
@pytest.mark.parametrize("value", ["false", 0, None])
def test_malformed_profile_cannot_load_or_rewrite_file(tmp_path, field, value):
    source = tmp_path / "profiles.json"
    record = {"id": "bad", "outputs": {"1": {"input": 2, field: value}}}
    original = json.dumps({"schema_version": 2, "profiles": [record]}).encode()
    source.write_bytes(original)
    with pytest.raises(MigrationError) as exc:
        ProfileManager(tmp_path)
    assert field in str(exc.value.__cause__)
    assert source.read_bytes() == original


@pytest.mark.parametrize("legacy", ["builtin.one_to_one", " builtin.one_to_one "])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("as_list", [False, True])
def test_alias_conflict_names_both_keys_without_migration(tmp_path, reverse, as_list, legacy):
    source = tmp_path / "shortcuts.json"
    names = [legacy, "route_one_to_one"]
    if reverse:
        names.reverse()
    records = {name: {"favorite": i == 0} for i, name in enumerate(names)}
    payload = [{"id": key, **value} for key, value in records.items()] if as_list else records
    original = json.dumps(payload).encode()
    source.write_bytes(original)
    with pytest.raises(MigrationError) as exc:
        SystemShortcutManager(tmp_path)
    assert all(name in str(exc.value) for name in names)
    assert source.read_bytes() == original
    assert not (tmp_path / "system_shortcuts.json").exists()


def test_sparse_shortcuts_materialize_on_toggle_and_reorder(tmp_path):
    source = tmp_path / "system_shortcuts.json"
    source.write_text('{"beep_on":{"label":"Custom"}}', encoding="utf-8")
    manager = SystemShortcutManager(tmp_path)
    label = manager.get("beep_off").label
    assert manager.toggle_favorite("beep_off")
    assert manager.toggle_dashboard_visible("beep_off")
    assert manager.reorder(["beep_off", "panel_lock_on", "beep_on"])
    after = SystemShortcutManager(tmp_path)
    assert after.get("beep_off").label == label
    assert after.get("beep_off").favorite and after.get("beep_off").dashboard_visible
    assert after.get("beep_on").label == "Custom"
    assert [after.get(key).order for key in ("beep_off", "panel_lock_on", "beep_on")] == [0, 1, 2]


@pytest.mark.parametrize("version", [1, 2])
def test_versioned_alias_and_user_key_survive_unrelated_edit(tmp_path, version):
    source = tmp_path / "system_shortcuts.json"
    payload = {
        "schema_version": version,
        "builtin.one_to_one": {"label": "Keep this", "favorite": True, "private": {"flag": 3}},
        "user.a": {"label": "Mine", "type": "power_off_all", "private": "keep"},
        "metadata": {"owner": "operator"},
    }
    source.write_text(json.dumps(payload), encoding="utf-8")
    manager = SystemShortcutManager(tmp_path)
    assert manager.get("route_one_to_one").label == "Keep this"
    assert manager.get("user.a").key == "user.a"
    assert not manager.get("user.a").builtin
    assert manager.update_prefs("beep_on", label="Renamed")
    saved = json.loads(source.read_bytes())
    assert "builtin.one_to_one" not in saved
    assert saved["route_one_to_one"]["private"] == {"flag": 3}
    assert saved["user.a"]["private"] == "keep"
    assert saved["metadata"] == payload["metadata"]
    after = SystemShortcutManager(tmp_path)
    assert after.get("builtin.one_to_one").favorite
    assert after.get("route_one_to_one").label == "Keep this"
    assert after.get("user.a").key == "user.a"
    assert "private" not in after.get("user.a").to_dict()


def test_mixed_profile_pin_order_loads_as_integers(tmp_path):
    source = tmp_path / "profiles.json"
    records = [
        {"id": "late", "name": "Late", "favorite": True, "pin_order": "2"},
        {"id": "early", "name": "Early", "favorite": True, "pin_order": 1},
    ]
    source.write_text(json.dumps({"schema_version": 2, "profiles": records}), encoding="utf-8")
    manager = ProfileManager(tmp_path)
    assert [p.pin_order for p in manager.list_favorites()] == [1, 2]
    assert manager.update_profile("early", name="First")
    assert [p["pin_order"] for p in json.loads(source.read_bytes())["profiles"]] == [2, 1]
