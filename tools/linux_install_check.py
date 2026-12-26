#!/usr/bin/env python3
"""Install, upgrade, break and repair the hub's Docker image, with simulated matrices only.

One command, one line per check, exit code 1 when one fails. Run it before every release::

    python tools/linux_install_check.py                       # builds the image from this checkout
    python tools/linux_install_check.py --image IMAGE --old IMAGE

It needs Docker and the ``dev`` extra. The simulators run in this process, on 127.0.0.1 with Docker
Desktop and else on the address this computer has in a Docker network made for the check. Everything it makes
is named ``mm-6a-...`` and removed at the end, also after a failure. The image of the published version is
downloaded when it is not here yet. ``docs/production/LINUX_INSTALL.md`` tells users what is checked here.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from tools.multi_matrix_stack import MATRICES, example_scenes, example_setup, hardware_address  # noqa: E402
from tools.simulator import Simulator  # noqa: E402
from tools.simulator.state import DeviceState  # noqa: E402

PUBLISHED = "ghcr.io/ryan-haver/8x8-hdmi-matrix-hub:latest"
MM = "/api/multi-matrix"
FOLDER = "/data/multi_matrix"
STOP_SECONDS = 10  # what "docker stop" and docker-compose.yml allow before they kill
PASSWORD = "only-for-the-simulators"  # noqa: S105 - the login of two simulated matrices
PROFILE = {"id": "check", "name": "Kept profile", "outputs": {"1": {"input": 3}, "2": {"input": 4}}}
TRIGGER = {"trigger_id": "morning", "name": "Morning", "scene_id": "desk", "enabled": True,
           "when": {"kind": "weekly", "days": [0, 1, 2, 3, 4, 5, 6], "time": "07:00"}}
BUTTON = {"trigger_id": "button", "name": "Button", "scene_id": "desk", "enabled": True, "when": {"kind": "button"}}


class CheckError(Exception):
    """What a user would find wrong, in one line."""


def expect(condition: object, problem: str) -> None:
    if not condition:
        raise CheckError(problem)


def docker(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",  # noqa: S603, S607
                          stdin=subprocess.DEVNULL, timeout=timeout)
    if check and done.returncode:
        raise CheckError(f"docker {args[0]} failed: {(done.stderr or done.stdout).strip()[-300:]}")
    return done


def wait_for(what: str, seconds: float, ready: Callable[[], Any]) -> Any:
    deadline = time.monotonic() + seconds
    while not (found := ready()):
        if time.monotonic() > deadline:
            raise CheckError(f"waited {seconds:.0f} seconds for {what}")
        time.sleep(0.15)
    return found


# ------------------------------------------------------------ what an answer must say


def check_broken_off(run: dict[str, Any], devices: list[dict[str, Any]]) -> None:
    """After a kill, exactly the begun steps are unknown, and each of them blocks its output."""
    states = [step["state"] for step in run["steps"]]
    expect(run["finished"], "the run still counts as running")
    expect("unknown" in states, f"no step is reported as unknown: {states}")
    expect(set(states) <= {"confirmed", "unknown", "cancelled"}, f"unexpected step states: {states}")
    unknown = {step["step_id"] for step in run["steps"] if step["state"] == "unknown"}
    blocked = {fence["step_id"] for device in devices for fence in device["fences"] if fence["run_id"] == run["run_id"]}
    expect(blocked == unknown, f"unknown steps {sorted(unknown)}, but blocked outputs of {sorted(blocked)}")


def check_stopped(run: dict[str, Any], devices: list[dict[str, Any]]) -> None:
    """After a normal stop, the begun steps are done, the rest is cancelled, and no output is blocked."""
    states = [step["state"] for step in run["steps"]]
    expect(run["finished"], "the run still counts as running")
    expect("cancelled" in states, f"the scene was over before the stop, so this proved nothing: {states}")
    expect(set(states) <= {"confirmed", "cancelled"}, f"unexpected step states: {states}")
    expect(not any(device["fences"] for device in devices), "an output is blocked")


def check_modes(listing: str, uid: int) -> list[str]:
    """``listing`` has a line ``mode uid path`` for each file with a password. Returns the paths."""
    files = [line.split(maxsplit=2) for line in listing.splitlines()]
    expect(files, "no file has the password, so this proved nothing")
    for mode, owner, path in files:
        expect(int(mode, 8) & 0o077 == 0, f"{path} has mode {mode}, so others on this computer can read a password")
        expect(int(owner) == uid, f"{path} belongs to user {owner}, not to the hub's user {uid}")
    return [path for _, _, path in files]


def check_not_started(state: dict[str, Any], log: str, file_name: str) -> str:
    """Multi-matrix control is off, says why, and names the file. Returns what the log says."""
    expect(state["enabled"] and not state["running"], f"multi-matrix control says {state}")
    lines = [line for line in log.splitlines() if "Multi-matrix control did not start" in line]
    expect(lines, "the log does not say that multi-matrix control did not start")
    expect(file_name in lines[-1], f"the log does not name {file_name}: {lines[-1]}")
    return lines[-1].split("| ")[-1]


# -------------------------------------------------------------- the parts of the rig


class Matrices:
    """The simulated matrices, in a thread of their own. Everything they do happens in their event loop."""

    def __init__(self, bind: str) -> None:
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self.all: list[Simulator] = []
        for index, (_, name) in enumerate(MATRICES):
            simulator = Simulator(DeviceState.default(), host=bind, https_port=0, telnet_port=0, control_port=0)
            simulator.state.device.update(mac_address=hardware_address(index), hostname=name)
            if index:  # the first one is also the single matrix, with the usual login
                simulator.state.auth["password"] = PASSWORD
            self._call(simulator.start())
            self.all.append(simulator)

    def _call(self, work: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(work, self._loop).result(20)

    def faults(self, **faults: Any) -> None:
        async def change() -> None:
            for simulator in self.all:
                simulator.clear_faults()
                simulator.faults.update(faults)
        self._call(change())

    def sends(self) -> int:
        """How many commands that change a picture have arrived so far."""
        async def count() -> int:
            return sum(entry["command"] == "video switch" for simulator in self.all for entry in simulator.log)
        return self._call(count())

    def stop(self) -> None:
        for simulator in self.all:
            self._call(simulator.stop())
        self._loop.call_soon_threadsafe(self._loop.stop)


class Rig:
    """Docker, the images and the simulators. Knows every resource it made, and removes exactly those."""

    def __init__(self, image: str | None, old: str) -> None:
        self.id = uuid4().hex[:6]
        self.old = old
        self._made: list[tuple[str, ...]] = []
        self._folders: list[Path] = []
        self.matrices: Matrices | None = None
        self.image = image or f"mm-6a-hub:{self.id}"
        self._build = image is None

    def __enter__(self) -> Rig:
        try:
            desktop = "Docker Desktop" in docker("info", "--format", "{{.OperatingSystem}}").stdout
            if self._build:
                docker("build", "-t", self.image, str(ROOT), timeout=1200)
                self._made.append(("image", "rm", self.image))
            if docker("image", "inspect", self.old, check=False).returncode:
                docker("pull", "-q", self.old, timeout=1200)
                self._made.append(("image", "rm", self.old))
            self.network = f"mm-6a-net-{self.id}"
            docker("network", "create", self.network)
            self._made.append(("network", "rm", self.network))
            config = json.loads(docker("network", "inspect", self.network).stdout)[0]["IPAM"]["Config"]
            gateway = next(item["Gateway"].split("/")[0] for item in config if ":" not in item["Gateway"])
            self.matrices = Matrices("127.0.0.1" if desktop else gateway)
            self.host = "host.docker.internal" if desktop else gateway
            self.uid = int(docker("run", "--rm", "--name", f"mm-6a-uid-{self.id}", "--memory", "512m", "--network", "none",
                                  "--entrypoint", "id", self.image, "-u").stdout)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_: object) -> None:
        if self.matrices:
            self.matrices.stop()
        for command in reversed(self._made):
            if (done := docker(*command, check=False)).returncode:
                print(f"NOT REMOVED  docker {' '.join(command)}: {done.stderr.strip()}", flush=True)
        for folder in self._folders:
            try:
                folder.rmdir()
            except OSError as error:
                print(f"NOT REMOVED  {folder}: {error.strerror}", flush=True)

    def volume(self, *options: str) -> str:
        name = f"mm-6a-data-{self.id}-{len(self._made)}"
        docker("volume", "create", *options, name)
        self._made.append(("volume", "rm", name))
        return name

    def folder(self) -> str:
        parent = ROOT / "build"
        parent.mkdir(exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="mm-6a-", dir=parent))
        folder.chmod(0o777)  # for a user of the image who is not the one that runs this
        self._folders.append(folder)
        return str(folder)

    def shell(self, data: str, script: str, *options: str, user: int = 0) -> str:
        """Work on a data folder while no hub uses it, like a person at the command line of the server."""
        return docker("run", "--rm", "--name", f"mm-6a-shell-{self.id}", "--memory", "512m", "--network", "none",
                      "-u", str(user), "-v", f"{data}:/data", *options, "--entrypoint", "sh", self.image, "-ec", script).stdout

    def setup(self) -> dict[str, Any]:
        assert self.matrices
        setup = example_setup([simulator.https_port for simulator in self.matrices.all])
        for device in setup["devices"]:
            if device["connection"]:
                device["connection"]["host"] = self.host
        return setup


class Hub:
    """One container with the hub. Each scenario has its own, and only one of them runs at a time."""

    def __init__(self, rig: Rig, data: str, *options: str, image: str | None = None, mount: str = "/data",
                 command: tuple[str, ...] = ()) -> None:
        assert rig.matrices
        self.rig = rig
        self.name = f"mm-6a-hub-{rig.id}"
        self.port = free_port()
        first = rig.matrices.all[0]
        docker("run", "-d", "--name", self.name, "--memory", "512m", "--network", rig.network, "--no-healthcheck",
               "-p", f"127.0.0.1:{self.port}:8080", "-v", f"{data}:{mount}", *options,
               "-e", "MULTI_MATRIX_ENABLED=true", "-e", f"MATRIX_HOST={rig.host}", "-e", f"MATRIX_PORT={first.https_port}",
               "-e", f"OREI_TELNET_PORT={first.telnet_port}", image or rig.image, *command)

    def __enter__(self) -> Hub:
        return self

    def __exit__(self, *_: object) -> None:
        docker("rm", "-f", self.name, check=False)

    # -------------------------------------------------------------- requests

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,  # noqa: S310
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=15) as answer:  # noqa: S310
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def ask(self, method: str, path: str, body: Any = None) -> Any:
        status, answer = self.request(method, path, body)
        expect(status < 300, f"{method} {path} answered {status}: {answer.get('error')}")
        return answer["data"]

    def refused(self, method: str, path: str, body: Any, status: int, code: str) -> None:
        got, answer = self.request(method, path, body)
        expect((got, answer.get("code")) == (status, code),
               f"{method} {path} answered {got} {answer.get('code')}, not {status} {code}")

    # ------------------------------------------------------------- start, stop

    def up(self) -> Hub:
        def answers() -> bool:
            expect(self.state("Running") == "true", f"the hub ended with code {self.state('ExitCode')}: {self.log()[-300:]}")
            with contextlib.suppress(OSError, ValueError):
                return self.request("GET", "/api/health")[0] == 200
            return False
        wait_for("the hub to answer", 40, answers)
        return self

    def ready(self) -> Hub:
        """All matrices are connected."""
        self.up()
        wait_for("the three matrices to be ready", 40,
                 lambda: [device["state"] for device in self.ask("GET", f"{MM}/devices")] == ["ready"] * 3)
        return self

    def state(self, field: str) -> str:
        return docker("inspect", "-f", f"{{{{.State.{field}}}}}", self.name).stdout.strip()

    def log(self) -> str:
        done = docker("logs", self.name)
        return done.stdout + done.stderr

    def stop(self) -> float:
        """As ``docker stop`` does it. Returns the seconds; a hub that has to be killed is a mistake."""
        begun = time.monotonic()
        docker("stop", "-t", str(STOP_SECONDS), self.name)
        seconds = time.monotonic() - begun
        expect(self.state("ExitCode") == "0", f"the hub did not stop within {STOP_SECONDS} seconds and was killed "
                                              f"(code {self.state('ExitCode')})")
        return seconds

    def start(self) -> Hub:
        docker("start", self.name)
        return self

    def shell(self, script: str, user: int = 0) -> str:
        return docker("exec", "-u", str(user), self.name, "sh", "-ec", script).stdout

    # ------------------------------------------------------------------ scenes

    def install(self) -> None:
        """The example installation of ``multi_matrix_stack.py``, with a login for two of the matrices."""
        logins = {device_id: {"user": "Admin", "password": PASSWORD} for device_id, _ in MATRICES[1:]}
        revision = self.ask("GET", f"{MM}/setup")["revision"]
        self.ask("PUT", f"{MM}/setup", {"revision": revision, "setup": self.rig.setup(), "logins": logins})
        for scene in example_scenes():
            self.ask("PUT", f"{MM}/scenes/{scene['scene_id']}", {"revision": None, "scene": scene})
        for trigger in (TRIGGER, BUTTON):
            self.ask("PUT", f"{MM}/triggers/{trigger['trigger_id']}", {"revision": None, "trigger": trigger})
        self.ready()

    def begin(self, scene_id: str, key: str) -> dict[str, Any]:
        return self.ask("POST", f"{MM}/scenes/{scene_id}/run", {"idempotency_key": key})

    def run_of(self, run_id: str) -> dict[str, Any]:
        return self.ask("GET", f"{MM}/runs/{run_id}")

    def finished(self, run_id: str) -> dict[str, Any]:
        wait_for("the scene to end", 40, lambda: self.run_of(run_id)["finished"])
        return self.run_of(run_id)

    def run(self, scene_id: str, key: str) -> None:
        states = [step["state"] for step in self.finished(self.begin(scene_id, key)["run_id"])["steps"]]
        expect(set(states) == {"confirmed"}, f"scene {scene_id} is not confirmed: {states}")

    def step_begun(self, run_id: str) -> None:
        wait_for("a step to begin", 20,
                 lambda: any(step["state"] == "attempting" for step in self.run_of(run_id)["steps"]))

    def saved(self) -> dict[str, Any]:
        """Everything a user has made, to compare it later."""
        triggers = [{key: item[key] for key in ("revision", "trigger")} for item in self.ask("GET", f"{MM}/triggers")]
        return {"installation": self.ask("GET", MM)["installation_id"], "setup": self.ask("GET", f"{MM}/setup"),
                "scenes": self.ask("GET", f"{MM}/scenes"), "triggers": triggers,
                "history": self.ask("GET", f"{MM}/triggers/button/history")}

    def passwords_are_private(self) -> None:
        found = check_modes(self.shell(f"grep -rlF '{PASSWORD}' /data | xargs -r stat -c '%a %u %n'"), self.rig.uid)
        expect(f"{FOLDER}/logins.json" in found, f"the logins are not in logins.json but in {found}")
        expect(PASSWORD not in self.log(), "the log has a password")

    def blocks(self) -> list[dict[str, Any]]:
        return [{"device_id": device["device_id"], **fence}
                for device in self.ask("GET", f"{MM}/devices") for fence in device["fences"]]


def free_port() -> int:
    for port in range(18500, 18600):
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port
    raise CheckError("no port between 18500 and 18599 is free")


def same(before: dict[str, Any], after: dict[str, Any]) -> None:
    lost = [name for name, value in before.items() if after.get(name) != value]
    expect(not lost, f"not the same as before: {', '.join(lost)}")


def refuse_changes(hub: Hub) -> None:
    """The folder cannot be written: nothing is saved and no scene starts."""
    scene = hub.ask("GET", f"{MM}/scenes/desk")
    changed = {"revision": scene["revision"], "scene": {**scene["scene"], "name": "Never saved"}}
    hub.refused("PUT", f"{MM}/scenes/desk", changed, 503, "storage")
    hub.refused("POST", f"{MM}/scenes/desk/run", {"idempotency_key": "never started"}, 503, "storage")


# ----------------------------------------------------------------------- the checks

#: A scenario yields the name of each check, and then does it. A returned text is shown behind the name.
Scenario = Callable[[Rig], Iterator[str]]


def named_volume(rig: Rig) -> Iterator[str]:
    matrices = rig.matrices
    assert matrices
    data = rig.volume()
    with Hub(rig, data) as hub:
        yield "named volume: the hub starts with multi-matrix control as the image's user"
        hub.up()
        expect(hub.ask("GET", MM)["running"], hub.log()[-300:])
        uids = re.findall(r"^Uid:\s+(\d+)", hub.shell("cat /proc/1/status"), re.MULTILINE)
        expect(uids == [str(rig.uid)] and rig.uid != 0, f"the hub runs as user {uids}")

        yield "named volume: a setup with logins is saved, the matrices connect and a scene is confirmed"
        hub.install()
        hub.run("desk", "first")
        expect(hub.ask("POST", f"{MM}/triggers/button/press", {"event_id": "press-1"})["state"] == "finished", "no run")

        yield "time zones: 07:00 in New York is known in the image"
        due = next(item["next_run_at"] for item in hub.ask("GET", f"{MM}/triggers") if item["trigger"] == TRIGGER)
        expect(due and due[11:19] in ("11:00:00", "12:00:00"), f"the next run is at {due}")

        yield "permissions: only the hub's user can read the files with passwords, and the log has none"
        hub.passwords_are_private()

        yield f"stop: a hub in the middle of a scene ends within the {STOP_SECONDS} seconds that Docker allows"
        before = hub.saved()
        matrices.faults(latency_ms=400)
        run_id = hub.begin("consoles", "stopped")["run_id"]
        hub.step_begun(run_id)
        hub.stop()
        matrices.faults()

        yield "stop: after the start, begun steps are confirmed, the others cancelled, and no output is blocked"
        hub.start().ready()
        check_stopped(hub.run_of(run_id), hub.ask("GET", f"{MM}/devices"))

        yield "restart: setup, logins, scenes, triggers and history are still there"
        same(before, hub.saved())

        yield "kill: the run that was going on is reported as unknown and its output is blocked"
        matrices.faults(hang_http=True, comheads=["video switch"])
        sends = matrices.sends()
        run_id = hub.begin("consoles", "killed")["run_id"]
        wait_for("a matrix to get the command", 10, lambda: matrices.sends() > sends)
        docker("kill", hub.name)
        matrices.faults()
        sends = matrices.sends()
        hub.start().ready()
        check_broken_off(hub.run_of(run_id), hub.ask("GET", f"{MM}/devices"))

        yield "kill: nothing is sent again, not by the hub, not by the same request and not by a new one"
        expect(hub.begin("consoles", "killed")["run_id"] == run_id, "the same request started another run")
        states = {step["state"] for step in hub.finished(hub.begin("consoles", "after the kill")["run_id"])["steps"]}
        expect(states == {"failed"}, f"a scene that needs the blocked output ended with {states}")
        expect(matrices.sends() == sends, f"{matrices.sends() - sends} more commands were sent")

        yield "backup and restore: everything is back, with the logins and the blocked output"
        before, blocks = hub.saved(), hub.blocks()
        hub.stop()
        store = rig.volume()
        rig.shell(data, "tar -C /data -czpf /backup/hub.tar.gz .", "-v", f"{store}:/backup")
        rig.shell(data, "find /data -mindepth 1 -delete")
        rig.shell(data, "tar -C /data -xzpf /backup/hub.tar.gz", "-v", f"{store}:/backup")
        hub.start().ready()
        same(before, hub.saved())
        expect(blocks and hub.blocks() == blocks, "the blocked outputs differ")

        yield "release: once the last command can no longer arrive, a person releases the output and the scene runs again"
        for block in blocks:  # the simulators dropped the held command when their fault was cleared
            hub.ask("POST", f"{MM}/devices/{block.pop('device_id')}/release",
                    {**block, "reason": "the matrix was switched off and on", "command_cannot_arrive": True})
        hub.run("consoles", "after the release")

        yield "folder that became read-only: a change and a run are refused, and nothing is half written"
        before, sends = hub.saved(), matrices.sends()
        hub.shell(f"chmod 555 {FOLDER}")
        files = hub.shell(f"cd {FOLDER} && ls -A && cat installation.json logins.json | sha256sum")
        refuse_changes(hub)
        expect(files == hub.shell(f"cd {FOLDER} && ls -A && cat installation.json logins.json | sha256sum"), "a file changed")
        expect(matrices.sends() == sends, "a command was sent without a record")
        hub.shell(f"chmod 755 {FOLDER}")
        same(before, hub.saved())
        hub.run("desk", "after the read-only folder")

        yield "damaged journal: multi-matrix control says so and stays off, the file stays, the rest works"
        hub.stop()
        rig.shell(data, f"cp -p {FOLDER}/scene_journal.sqlite3 /data/good && printf damaged > {FOLDER}/scene_journal.sqlite3")
        hub.start().up()
        check_not_started(hub.ask("GET", MM), hub.log(), "scene_journal.sqlite3")
        hub.refused("GET", f"{MM}/scenes", None, 503, "not_available")
        hub.ask("GET", "/api/profiles")
        expect(hub.shell(f"cat {FOLDER}/scene_journal.sqlite3") == "damaged", "the damaged file was changed")

        yield "restored by the wrong user: multi-matrix control names the file it cannot read, the rest works"
        hub.stop()
        rig.shell(data, f"mv /data/good {FOLDER}/scene_journal.sqlite3 && chown 0:0 {FOLDER}/logins.json")
        hub.start().up()
        check_not_started(hub.ask("GET", MM), hub.log(), "logins.json")
        hub.ask("GET", "/api/profiles")
        hub.stop()
        rig.shell(data, f"chown -R {rig.uid} /data")
        hub.start().ready()
        same(before, {**hub.saved(), "history": before["history"]})

    yield "read-only data folder: the hub ends with a message that says what to do, and writes nothing"
    files = rig.shell(data, "find /data -type f | sort | xargs sha256sum")
    with Hub(rig, data, mount="/data:ro") as hub:
        wait_for("the hub to give up", 20, lambda: hub.state("Running") == "false")
        expect(hub.state("ExitCode") == "2", f"it ended with code {hub.state('ExitCode')}")
        expect("data directory /data is not writable" in hub.log() and "mounted read-only" in hub.log(),
               f"the log says: {hub.log()[-300:]}")
        expect("chown" not in hub.log(), "the log advises chown, which cannot help on a read-only disk")
    expect(files == rig.shell(data, "find /data -type f | sort | xargs sha256sum"), "a file changed")


def full_folder(rig: Rig) -> Iterator[str]:
    assert rig.matrices
    # Registry creation requires ext4. Restore a stopped installation onto the
    # bounded disk in the same container that uses it (tmpfs empties on unmount).
    yield "full data folder: a change and a run are refused, and nothing is half written"
    seed = rig.volume()
    with Hub(rig, seed) as hub:
        hub.up().install()
        original = hub.saved()
        hub.stop()
    data = rig.volume("--opt", "type=tmpfs", "--opt", "device=tmpfs", "--opt", f"o=size=4m,uid={rig.uid},mode=755")
    with Hub(rig, data, "-v", f"{seed}:/seed:ro",
             command=("sh", "-ec", "cp -a /seed/. /data/ && exec python run.py")) as hub:
        same(original, hub.ready().saved())
        hub.run("desk", "before it was full")
        before, sends = hub.saved(), rig.matrices.sends()
        hub.shell("dd if=/dev/zero of=/data/filler bs=4096 count=1025 2>/dev/null || true")
        expect(hub.shell("stat -f -c %a /data").strip() == "0", "the test disk did not fill")
        refuse_changes(hub)
        expect(".tmp" not in hub.shell(f"ls -A {FOLDER}"), "a half-written file is left")
        expect(rig.matrices.sends() == sends, "a command was sent without a record")
        same(before, hub.saved())

        yield "full data folder: once there is room again, it works without a restart"
        hub.shell("rm /data/filler")
        hub.run("desk", "after it was full")


def bind_mount(rig: Rig) -> Iterator[str]:
    data = rig.folder()
    try:
        with Hub(rig, data) as hub:
            yield "bind mount: a scene is confirmed, passwords are private, and all is still there after a restart"
            hub.up().install()
            hub.run("desk", "first")
            hub.passwords_are_private()
            before = hub.saved()
            hub.stop()
            hub.start().ready()
            same(before, hub.saved())
    finally:
        rig.shell(data, "find /data -mindepth 1 -delete")


def no_hard_links(rig: Rig) -> Iterator[str]:
    """The answer of FAT and exFAT to a hard link, given by the kernel's call filter. A mount would need more rights."""
    with tempfile.TemporaryDirectory(prefix="mm-6a-") as folder:
        profile = Path(folder) / "no-links.json"
        profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ALLOW", "syscalls": [
            {"names": ["link", "linkat"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1}]}), encoding="utf-8")
        with Hub(rig, rig.volume(), "--security-opt", f"seccomp={profile}", "--cap-drop", "ALL") as hub:
            yield "file system without hard links: multi-matrix control works, or says that it does not and the rest does"
            hub.up()
            if not hub.ask("GET", MM)["running"]:
                check_not_started(hub.ask("GET", MM), hub.log(), "scene_journal.sqlite3")
                expect(".tmp" not in hub.shell(f"ls -A {FOLDER}"), "a half-made file is left")
            hub.ask("GET", "/api/profiles")


def upgrade(rig: Rig) -> Iterator[str]:
    data = rig.volume()

    def content(hub: Hub) -> dict[str, Any]:
        profile = hub.ask("GET", f"/api/profile/{PROFILE['id']}")
        scenes = hub.ask("GET", "/api/v2/scenes")["scenes"]
        return {"profile": {key: profile[key] for key in ("id", "name", "outputs")},
                "scenes": sorted([scene["name"], scene["steps"]] for scene in scenes)}

    def save(hub: Hub, version: str) -> None:
        hub.ask("POST", "/api/profile", {**PROFILE, "id": version, "name": version})
        hub.ask("POST", "/api/v2/scenes", {"name": f"Scene {version}", "steps": [{"type": "profile", "id": version}]})

    yield "upgrade: the profile and the scene of the published version are there in the new one"
    with Hub(rig, data, image=rig.old) as hub:
        hub.up()
        hub.ask("POST", "/api/profile", PROFILE)
        hub.ask("POST", "/api/v2/scenes", {"name": "Kept scene", "steps": [{"type": "profile", "id": PROFILE["id"]}]})
        before = content(hub)
        expect(len(before["scenes"]) == 1, "the published version did not save the scene")
        hub.stop()
    with Hub(rig, data) as hub:
        hub.up()
        same(before, content(hub))
        yield "upgrade: multi-matrix control can be set up in the upgraded hub"
        hub.install()
        hub.run("desk", "after the upgrade")
        matrices = hub.saved()
        hub.stop()

    yield "go back: the published version starts on the same folder and has the profile and the scene"
    with Hub(rig, data, image=rig.old) as hub:
        hub.up()
        same(before, content(hub))
        hub.stop()
    with Hub(rig, data) as hub:
        yield "upgrade again: everything is still there, also the several matrices"
        hub.ready()
        same(before, content(hub))
        same(matrices, hub.saved())
        kept = hub.ask("GET", "/api/v2/scenes")["scenes"][0]["id"]
        hub.ask("PUT", f"/api/v2/scenes/{kept}", {"name": "Changed in the new version"})
        save(hub, "new")
        hub.stop()

    yield "upgrade again after changes in both versions: all are there, and the log names the scene that differs"
    with Hub(rig, data, image=rig.old) as hub:
        hub.up()
        hub.ask("PUT", f"/api/v2/scenes/{kept}", {"name": "Changed in the published version"})
        save(hub, "published")
        hub.stop()
    with Hub(rig, data) as hub:
        hub.ready()
        for version in ("new", "published"):
            hub.ask("GET", f"/api/profile/{version}")
        scenes = sorted(scene["name"] for scene in hub.ask("GET", "/api/v2/scenes")["scenes"])
        expect(scenes == ["Changed in the new version", "Scene new", "Scene published"], f"the scenes are {scenes}")
        same(before["profile"], content(hub)["profile"])
        same(matrices, hub.saved())
        named = re.search(r"Scene 'Changed in the published version' .* is in (/data/\S+)", hub.log())
        expect(named, "the log does not name the scene that differs")
        expect("Changed in the published version" in hub.shell(f"cat '{named[1]}'"), f"{named[1]} does not have that scene")
        files = "cd /data && ls *.json* && sha256sum *.json"
        after = hub.shell(files)  # a start without a change in between converts and copies nothing
        hub.stop()
        hub.start().ready()
        expect(after == hub.shell(files), "a start without a change in between changed a file or added a backup")


SCENARIOS: tuple[Scenario, ...] = (named_volume, full_folder, bind_mount, no_hard_links, upgrade)


def run_checks(rig: Rig, scenarios: tuple[Scenario, ...]) -> int:
    """One line per check. After a failure the rest of its scenario has no ground to stand on and is left out."""
    failures = 0
    for scenario in scenarios:
        name, begun = "", time.monotonic()
        try:
            for following in chain(scenario(rig), ("",)):
                if name:
                    print(f"PASS  {name}  ({time.monotonic() - begun:.1f} s)", flush=True)
                name, begun = following, time.monotonic()
        except Exception as error:  # noqa: BLE001 - whatever it is, the other scenarios still run
            failures += 1
            kind = "" if isinstance(error, CheckError) else f"{type(error).__name__}: "
            print(f"FAIL  {name or scenario.__name__}: {kind}{error}", flush=True)
            print(f"      The checks after it in {scenario.__name__} were not done.", flush=True)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", help="the image to check; without it, one is built from this checkout")
    parser.add_argument("--old", default=PUBLISHED, help="the image to upgrade from and to go back to (default: %(default)s)")
    parser.add_argument("--only", action="append", choices=[scenario.__name__ for scenario in SCENARIOS],
                        help="only this scenario; can be given more than once")
    args = parser.parse_args(argv)
    begun = time.monotonic()
    try:
        with Rig(args.image, args.old) as rig:
            failures = run_checks(rig, tuple(item for item in SCENARIOS if not args.only or item.__name__ in args.only))
    except (CheckError, OSError, subprocess.TimeoutExpired) as error:
        print(f"The check could not start: {error}", flush=True)
        return 2
    print(f"{f'{failures} FAILED' if failures else 'All checks passed'}  ({time.monotonic() - begun:.0f} s)", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # a log can have signs that a Windows console does not know
    sys.exit(main())
