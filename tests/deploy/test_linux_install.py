"""The recipe for a Linux server (docs/production/LINUX_INSTALL.md) and the tool that checks it.

Without Docker: what the tool accepts and what it reports, and that the recipe names what the hub really says.
With Docker (``-m docker``): the tool itself, and the recipe's own compose file and commands.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tools import linux_install_check as check

from ._docker import ROOT, Container, docker, free_port, http_json, unique

GUIDE = (ROOT / "docs/production/LINUX_INSTALL.md").read_text(encoding="utf-8")


def blocks(language: str, after: str = "") -> list[str]:
    """The code blocks of a language, from a heading on, without the indentation they have in a list."""
    text = GUIDE[GUIDE.index(after):] if after else GUIDE
    found = re.findall(rf"^( *)```{language}\n(.*?)^ *```$", text, re.MULTILINE | re.DOTALL)
    return [re.sub(rf"^{indent}", "", block, flags=re.MULTILINE) for indent, block in found]


def run_with(*states: str) -> dict[str, Any]:
    return {"run_id": "run", "finished": True,
            "steps": [{"step_id": f"step-{n}", "state": state} for n, state in enumerate(states, 1)]}


def devices(*blocked: str, run_id: str = "run") -> list[dict[str, Any]]:
    return [{"device_id": "matrix", "fences": [{"port_id": "out1", "run_id": run_id, "step_id": step} for step in blocked]}]


# -------------------------------------------------------------- what the tool accepts


def test_after_a_kill_unknown_steps_must_block_their_outputs() -> None:
    check.check_broken_off(run_with("confirmed", "unknown", "cancelled"), devices("step-2"))


@pytest.mark.parametrize(("run", "blocked", "problem"), [
    ({**run_with("unknown"), "finished": False}, devices("step-1"), "still counts as running"),
    (run_with("confirmed", "confirmed"), devices(), "no step is reported as unknown"),
    (run_with("unknown", "failed"), devices("step-1"), "unexpected step states"),
    (run_with("unknown", "cancelled"), devices(), "but blocked outputs of"),
    (run_with("unknown", "cancelled"), devices("step-1", "step-2"), "but blocked outputs of"),
    (run_with("unknown", "cancelled"), devices("step-1", run_id="another"), "but blocked outputs of"),
])
def test_after_a_kill_anything_else_is_a_failure(run: dict, blocked: list, problem: str) -> None:
    with pytest.raises(check.CheckError, match=problem):
        check.check_broken_off(run, blocked)


def test_after_a_stop_nothing_may_be_unknown_or_blocked() -> None:
    check.check_stopped(run_with("confirmed", "cancelled"), devices())
    for run, blocked, problem in (
        (run_with("confirmed", "confirmed"), devices(), "proved nothing"),
        (run_with("unknown", "cancelled"), devices(), "unexpected step states"),
        (run_with("confirmed", "cancelled"), devices("step-1"), "is blocked"),
        ({**run_with("cancelled"), "finished": False}, devices(), "still counts as running"),
    ):
        with pytest.raises(check.CheckError, match=problem):
            check.check_stopped(run, blocked)


def test_a_password_file_that_others_can_read_is_a_failure() -> None:
    assert check.check_modes("600 1000 /data/logins.json\n400 1000 /data/a b.json", 1000) == ["/data/logins.json", "/data/a b.json"]
    for listing, problem in (
        ("600 1000 /data/a\n644 1000 /data/b", "/data/b has mode 644"),
        ("640 1000 /data/a", "has mode 640"),
        ("600 0 /data/a", "belongs to user 0"),
        ("", "proved nothing"),
    ):
        with pytest.raises(check.CheckError, match=problem):
            check.check_modes(listing, 1000)


def test_control_that_did_not_start_must_say_so_and_name_the_file() -> None:
    off = {"enabled": True, "running": False}
    log = "x | ERROR    | hub | Multi-matrix control did not start: PermissionError: '/data/multi_matrix/logins.json'\nlater"
    assert check.check_not_started(off, log, "logins.json").endswith("/logins.json'")
    for state, text, problem in (
        ({"enabled": True, "running": True}, log, "says"),
        ({"enabled": False, "running": False}, log, "says"),
        (off, "all is well", "does not say"),
        (off, log.replace("logins.json", ""), "does not name logins.json"),
    ):
        with pytest.raises(check.CheckError, match=problem):
            check.check_not_started(state, text, "logins.json")


# --------------------------------------------------------------- what the tool reports


def test_one_line_per_check_and_a_failure_does_not_stop_the_other_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    def broken(_: Any):
        yield "first"
        yield "second"
        raise check.CheckError("it was wrong")

    def crashed(_: Any):
        yield "third"
        raise KeyError("steps")

    def good(_: Any):
        yield "fourth"

    assert check.run_checks(SimpleNamespace(), (broken, crashed, good)) == 2
    lines = [re.sub(r"  \(.*", "", line) for line in capsys.readouterr().out.splitlines()]
    assert lines == ["PASS  first", "FAIL  second: it was wrong", "      The checks after it in broken were not done.",
                     "FAIL  third: KeyError: 'steps'", "      The checks after it in crashed were not done.",
                     "PASS  fourth"]


@pytest.mark.parametrize(("failures", "code", "last"), [(0, 0, "All checks passed"), (2, 1, "2 FAILED")])
def test_the_exit_code_says_whether_a_release_is_fine(monkeypatch, capsys, failures: int, code: int, last: str) -> None:
    class NoRig:
        def __init__(self, *_: Any) -> None: ...
        def __enter__(self) -> NoRig: return self
        def __exit__(self, *_: object) -> None: ...

    monkeypatch.setattr(check, "Rig", NoRig)
    monkeypatch.setattr(check, "run_checks", lambda rig, scenarios: failures)
    assert check.main([]) == code
    assert capsys.readouterr().out.startswith(last)


def test_without_docker_it_says_so(monkeypatch, capsys) -> None:
    def no_docker(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(check, "docker", no_docker)
    assert check.main(["--image", "some-image"]) == 2
    assert "could not start" in capsys.readouterr().out


# ------------------------------------------------------------- the recipe and the files


@pytest.mark.parametrize(("message", "source"), [
    ("is not writable", "src/hub/cli.py"),
    ("Multi-matrix control did not start:", "src/hub/runtime/composition.py"),
    ("cannot verify the import", "src/hub/runtime/multi_matrix.py"),
    ("cannot be used", "src/hub/persistence/scene_journal.py"),
    ("is damaged", "src/hub/persistence/scene_journal.py"),
    ("is not a scene journal", "src/hub/persistence/scene_journal.py"),
    ("the occurrences are not available", "src/hub/persistence/occurrences.py"),
    ("The hub could not read or write its records", "src/rest_api/multi_matrix.py"),
    ("The stored data cannot be used", "src/hub/cli.py"),
])
def test_the_recipe_explains_messages_the_hub_really_gives(message: str, source: str) -> None:
    assert message in GUIDE
    assert message in (ROOT / source).read_text(encoding="utf-8"), f"{source} says it differently now; change the recipe too"


def test_several_matrices_can_be_turned_on_in_the_compose_file_and_are_off_without_it() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["hdmi-matrix-hub"]
    assert compose["environment"]["MULTI_MATRIX_ENABLED"] == "${MULTI_MATRIX_ENABLED:-false}"
    assert compose["stop_grace_period"] == f"{check.STOP_SECONDS}s"  # what the tool checks a stop against


def test_the_recipe_keeps_the_data_starts_at_boot_and_turns_on_several_matrices() -> None:
    hub = yaml.safe_load(blocks("yaml")[0])["services"]["hub"]
    assert hub["restart"] == "unless-stopped" and "sudo systemctl enable --now docker" in GUIDE
    assert hub["volumes"] == ["/srv/hdmi-matrix:/data"]
    assert hub["environment"]["MULTI_MATRIX_ENABLED"] == "true"
    assert hub["image"] == check.PUBLISHED


# --------------------------------------------------------------------- with Docker


@pytest.mark.docker
def test_every_check_of_the_tool_passes(hub_image: str) -> None:
    assert check.main(["--image", hub_image]) == 0


@pytest.mark.docker
def test_the_compose_file_of_the_recipe_starts_the_hub(hub_image: str, tmp_path: Path) -> None:
    recipe = yaml.safe_load(blocks("yaml")[0])
    hub, name, port = recipe["services"]["hub"], unique("mm-6a-recipe"), free_port()
    hub.update(image=hub_image, container_name=name, ports=[f"127.0.0.1:{port}:8080"], volumes=["data:/data"], mem_limit="512m")
    hub["environment"]["MATRIX_HOST"] = "matrix.invalid"  # a name that never exists, so nothing is contacted
    recipe["volumes"] = {"data": {}}
    file = tmp_path / "compose.yml"
    file.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    compose = ("compose", "-p", name, "-f", str(file))
    try:
        docker(*compose, "up", "-d", "--pull", "never")
        Container(name, hub_image).wait_healthy_api()
        for path, key, value in (("/api/health", "status", "healthy"), ("/api/multi-matrix", "running", True)):
            assert f"curl http://localhost:8080{path}\n" in GUIDE
            assert http_json(f"http://127.0.0.1:{port}{path}")[1]["data"][key] == value
    finally:
        docker(*compose, "down", "-v", check=False)


@pytest.mark.docker
def test_the_commands_of_the_recipe_bring_the_folder_back_as_it_was(hub_image: str) -> None:
    """Back up, lose everything, restore: the commands as printed, by root, without the lines for Docker."""
    commands = [blocks("bash", heading)[0] for heading in ("## Back up", "## Restore")]
    backup, restore = (
        "\n".join(line for line in block.splitlines() if "docker compose" not in line) for block in commands)
    restore = restore.replace("hdmi-matrix-2026-12-24-1930.tar.gz", "hdmi-matrix-*.tar.gz")
    show = "find /srv/hdmi-matrix -printf '%P %m %U %s\\n' | sort"
    script = f"""
        set -e
        sudo() {{ "$@"; }}
        mkdir -p /opt/hdmi-matrix /srv/hdmi-matrix/multi_matrix && cd /srv/hdmi-matrix
        echo secret > multi_matrix/logins.json && chmod 600 multi_matrix/logins.json
        echo '{{}}' > scenes_v2.json && echo '{{}}' > profiles.json.v0.bak
        chown -R 1000:1000 . && {show} > /tmp/before
        {backup}
        stat -c 'archive %a' /root/hdmi-matrix-*.tar.gz
        {restore}
        {show} | diff /tmp/before - && echo same
    """
    done = docker("run", "--rm", "--name", unique("mm-6a-commands"), "--memory", "512m", "--network", "none", "-u", "0",
                  "--entrypoint", "bash", hub_image, "-c", script)
    assert done.stdout.splitlines() == ["archive 600", "same"], json.dumps([done.stdout, done.stderr])
