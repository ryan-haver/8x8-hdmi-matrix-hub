#!/usr/bin/env python3
"""Random faults, scenes and restarts against three simulated matrices, for as long as you like.

    python tools/multi_matrix_stress.py --seconds 600
    python tools/multi_matrix_stress.py --seconds 600 --seed 42      # the same decisions again

It runs the hub's multi-matrix control and breaks matrices, disk, clock and hub while several clients start and
cancel scenes. After every round it compares what the matrices received with the receipts. It stops at the first
broken promise with exit code 1, and prints the seed and the last events. The seed repeats every decision, but not
the exact timing of the network and the disk, so a rare failure may need a few attempts.

Address swaps between readings have dedicated tests in ``tests/sim``. External switches on the way to the capture
input are excluded here: the hub cannot control other writers.

``--hub`` is for the tests and for this program itself: a hub in a process of its own that runs one scene, so that
it can be killed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

#: After so many rounds everything begins anew, because the hub keeps only its last 1000 receipts.
ROUNDS_PER_HUB = 25


# ------------------------------------------------------------ a hub to be killed


async def hub_to_kill(folder: Path, scene_id: str, key: str, stop_at: str) -> None:
    """Run the scene. At ``stop_at``, such as "after send 2", print that and wait for the end of the process.

    Without ``stop_at`` it prints "running" just before it starts the scene, and stops nowhere.
    """
    from hub.persistence import scene_journal
    from hub.persistence.scene_journal import FileSceneJournal
    from hub.runtime.bk808_transport import Bk808Transport
    from hub.runtime.device_sessions import SessionTiming
    from hub.runtime.multi_matrix import MultiMatrix
    from telnet_client import register_simulator_loopback_port

    calls: Counter[str] = Counter()

    def reached(when: str, name: str) -> bool:
        if f"{when} {name} {calls[name]}" != stop_at:
            return False
        print(stop_at, flush=True)
        return True

    def stopping(owner: Any, name: str) -> None:
        method = getattr(owner, name)

        async def wrapped(*args: Any, **more: Any) -> Any:
            calls[name] += 1
            if reached("before", name):
                await asyncio.Event().wait()
            result = await method(*args, **more)
            if reached("after", name):
                await asyncio.Event().wait()
            return result

        setattr(owner, name, wrapped)

    for name in ("accept", "begin_attempt", "claim_send", "finish_step"):
        stopping(FileSceneJournal, name)
    stopping(Bk808Transport, "send")
    end = scene_journal._end

    def half_written(*args: Any) -> None:
        end(*args)
        if reached("within", "finish_step"):
            threading.Event().wait()

    scene_journal._end = half_written

    saved = json.loads((folder / "installation.json").read_text(encoding="utf-8"))
    for device in saved["setup"]["devices"]:
        if device["connection"]:
            register_simulator_loopback_port(device["connection"]["port"])
    service = MultiMatrix(folder, timing=SessionTiming(poll=0.05, first_delay=0.05, longest_delay=0.1))
    await service.start()
    while any(item["state"] != "ready" for item in await service.devices()):
        await asyncio.sleep(0.02)
    if not stop_at:
        print("running", flush=True)
    await service.run(scene_id, "operator", key, None)
    await asyncio.Event().wait()


# ------------------------------------------------------------------ random rounds


class Stress:
    """One installation with its three matrices. ``chance`` makes every decision."""

    def __init__(self, chance: random.Random, rig: Any, folder: Path, records: Any) -> None:
        self.chance = chance
        self.rig = rig
        self.folder = folder
        self.records = records
        self.events: deque[str] = deque(maxlen=60)
        self.keys = 0
        self.offset = timedelta(0)
        self.settled: dict[str, dict[str, Any]] = {}
        self.released: set[tuple[str, str]] = set()
        self.seen: Counter[str] = Counter()
        self._snapshot = asyncio.Lock()

    def note(self, what: str) -> None:
        self.events.append(f"{time.strftime('%H:%M:%S')} {what}")

    def clock(self) -> datetime:
        return datetime.now(UTC) + self.offset

    # ------------------------------------------------ what happens at random

    async def run_scene(self, service: Any) -> None:
        if self.chance.random() < 0.7 or not self.keys:
            self.keys += 1
        key, scene_id = f"key-{self.keys}", self.chance.choice(self.scene_ids)
        caller, cancel = self.chance.choice(["operator", "phone", "tablet"]), self.chance.random() < 0.3
        pause = self.chance.uniform(0, 0.3)
        self.note(f"{caller} runs {scene_id} with {key}{', then cancels' if cancel else ''}")
        started = await service.run(scene_id, caller, key, None)
        if cancel:
            await asyncio.sleep(pause)
            await service.cancel(started["run_id"], caller)

    async def press(self, service: Any) -> None:
        from tests.sim import test_sim_multi_matrix_faults as rigging

        event = f"event-{self.chance.randint(0, 200)}"
        self.note(f"button {event}")
        await rigging.press(service, "button", event)

    async def look(self, service: Any) -> None:
        await service._scheduler.tick()

    async def break_matrix(self, service: Any) -> None:
        matrix = self.rig[self.chance.choice(list(self.rig.matrices))]
        fault = self.chance.choice([
            "drop_http", "hang_http", "malformed_json", "http_status", "reject_writes", "wrong_password",
            "latency_ms", "login", "reboot", "another unit"])
        only = self.chance.choice([None, ["video switch"], ["get video status"], ["get status"]])
        count, style = self.chance.choice([None, 1, 3]), self.chance.choice(["json", "html", "http401"])
        latency, how_long = self.chance.choice([20, 200, 1300]), self.chance.uniform(0.05, 0.8)
        self.note(f"{matrix.device_id}: {fault} {only or ''} for {how_long:.2f} s")
        address = matrix.state.device["mac_address"]
        if fault == "login":
            matrix.faults.session_expired_style = style
            matrix.expire_sessions()
        elif fault == "reboot":
            matrix.schedule_reboot(how_long, delay=0)
        elif fault == "another unit":
            matrix.state.device["mac_address"] = "02:00:00:00:00:99"
            matrix.expire_sessions()
        else:
            values = {"http_status": 500, "latency_ms": latency}
            matrix.faults.update({fault: values.get(fault, True), "comheads": only, "http_fault_count": count})
        await asyncio.sleep(how_long)
        matrix.clear_faults()
        if fault == "another unit":
            matrix.state.device["mac_address"] = address

    async def break_disk(self, service: Any) -> None:
        how = self.chance.choice(["full", "scene_journal.sqlite3", "occurrences.sqlite3"])
        self.note(f"disk: {how}")
        if self.records.busy:
            return
        self.records.busy = True
        try:
            if how == "full":
                self.records.full = True
            else:
                await asyncio.to_thread(self.records.lock, self.folder / how)
            await asyncio.sleep(self.chance.uniform(0, 0.3))
        finally:
            self.records.heal()
            self.records.busy = False

    async def change_clock(self, service: Any) -> None:
        jump = self.chance.choice([-86_400, -3600, -2, 2, 45, 3600, 86_400])
        self.note(f"the clock jumps by {jump} s")
        self.offset += timedelta(seconds=jump)

    async def switch_by_hand(self, service: Any) -> None:
        device_id, output = self.chance.choice([("bk-desk", 1), ("bk-hall", 1), ("bk-live", 2)])
        shown = self.chance.randint(1, 8)
        self.note(f"somebody switches {device_id} output {output} to {shown}")
        self.rig.by_hand(device_id, output, shown)

    async def change_setup(self, service: Any) -> None:
        saved = service.setup()
        setup = json.loads(json.dumps(saved["setup"]))
        what = self.chance.choice(["rights", "zone", "policy"])
        self.note(f"setup: {what}")
        if what == "rights":
            setup["clients"][0]["device_ids"] = self.chance.sample(sorted(self.rig.matrices), self.chance.randint(1, 3))
        elif what == "zone":
            setup["time_zone"] = self.chance.choice(["America/New_York", "Europe/Berlin", "UTC"])
        else:
            port = {"device_id": "live-monitor", "port_id": "in"}
            setup["policy"]["protected_inputs"] = [] if setup["policy"]["protected_inputs"] else [port]
        await service.save_setup(setup, saved["revision"], {})

    # ----------------------------------------------------------------- a round

    async def attempt(self, action: Callable[[Any], Any], service: Any, delay: float) -> None:
        """Errors that the interface describes are answers. Everything else ends the program."""
        from hub.domain.scene_types import SceneRefusedError
        from hub.persistence.occurrences import OccurrenceStoreError
        from hub.persistence.scene_journal import SceneJournalError
        from hub.runtime.multi_matrix import ConflictError, NotFoundError

        await asyncio.sleep(delay)
        try:
            await action(service)
        except (SceneRefusedError, SceneJournalError, OccurrenceStoreError, ConflictError, NotFoundError) as error:
            self.seen[type(error).__name__] += 1

    @asynccontextmanager
    async def monitored_hub(self) -> AsyncIterator[Any]:
        """Keep the background scheduler out of receipt comparisons, including its first tick on restart."""
        from hub.runtime import multi_matrix
        from tests.sim import test_sim_multi_matrix_faults as rigging

        snapshot = self._snapshot

        class Scheduler(multi_matrix.TriggerScheduler):
            watcher: asyncio.Task[Any] | None = None

            async def serve(self) -> None:
                self.watcher = asyncio.current_task()
                await super().serve()

            async def tick(self) -> Any:
                if asyncio.current_task() is not self.watcher:  # explicit concurrent looks during a round
                    return await super().tick()
                async with snapshot:
                    return await super().tick()

        with patch.object(multi_matrix, "TriggerScheduler", Scheduler):
            async with rigging.hub(self.folder, clock=self.clock) as service:
                yield service

    async def round(self) -> None:
        actions = [self.run_scene] * 6 + [self.press, self.look, self.change_clock, self.switch_by_hand,
                                          self.change_setup, self.break_disk] + [self.break_matrix] * 3
        async with self.monitored_hub() as service:
            await self.compare(service, restarted=True)
            await asyncio.gather(*(self.attempt(self.chance.choice(actions), service, self.chance.uniform(0, 0.6))
                                   for _ in range(self.chance.randint(4, 16))))
            if self.chance.random() < 0.3:
                self.note("the hub stops")
            else:
                await self.compare(service, restarted=False)
        await self.quiet()
        if self.chance.random() < 0.4:
            await self.kill_a_hub()

    async def finish(self) -> None:
        """One more start, because the last round may have ended with a stop or a kill that nobody has looked at."""
        self.records.heal()
        async with self.monitored_hub() as service:
            await self.compare(service, restarted=True)
        await self.quiet()

    async def quiet(self) -> None:
        """Until no switch command can land any more."""
        async with asyncio.timeout(20):
            while any(matrix.switching or matrix.rebooting for matrix in self.rig.matrices.values()):
                await asyncio.sleep(0.02)

    async def settle(self, service: Any) -> None:
        async with asyncio.timeout(30):
            while service._runner._executor._runs:
                await asyncio.sleep(0.02)
            await service._scheduler.wait_for_runs()
        await self.quiet()

    async def kill_a_hub(self) -> None:
        from tests.sim import test_sim_multi_matrix_faults as rigging

        self.keys += 1
        scene_id, wait = self.chance.choice(self.scene_ids), self.chance.uniform(0, 0.35)
        self.note(f"a hub runs {scene_id} with key-{self.keys} and is killed after {wait:.2f} s")
        with rigging.hub_process(self.folder, scene_id, f"key-{self.keys}") as process:
            assert process.stdout is not None
            try:
                await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 30)
                await asyncio.sleep(wait)
            finally:
                process.kill()
        self.seen["killed"] += 1
        await self.quiet()

    async def compare(self, service: Any, *, restarted: bool) -> None:
        # A tick can add a run after SELECT and send its switch while we await an older receipt.
        # Drain claims already in flight and prevent new ones until the last fence check is over.
        async with self._snapshot:
            await self.settle(service)
            await self._compare_settled(service, restarted=restarted)

    async def _compare_settled(self, service: Any, *, restarted: bool) -> None:
        """All receipts of the journal against all commands. Then some blocks are released.

        That is allowed here because ``quiet`` made sure that no command can arrive any more.
        """
        with closing(sqlite3.connect(self.folder / "scene_journal.sqlite3")) as journal:
            run_ids = [run_id for (run_id,) in journal.execute("SELECT run_id FROM runs")]
        runs = [await service.run_state(run_id, "operator") for run_id in run_ids]
        self.rig.agrees_with(*runs)
        for run in runs:
            if restarted:
                assert run["finished"], ("a step is open after the restart", run)
            before = self.settled.get(run["run_id"])
            assert before in (None, run), ("a finished run changed", before, run)
            if run["finished"]:
                self.settled[run["run_id"]] = run
        uncertain = {(run["run_id"], step["step_id"]) for run in runs for step in run["steps"] if step["state"] == "unknown"}
        blocked = {(fence["run_id"], fence["step_id"]): (device["device_id"], fence["port_id"])
                   for device in await service.devices() for fence in device["fences"]}
        assert blocked.keys() == uncertain - self.released, ("blocks and uncertain steps differ", blocked, uncertain)
        from hub.domain.scene_types import PortRef

        for (run_id, step_id), output in blocked.items():
            if self.chance.random() < 0.7:
                await service.release_fence(PortRef(*output), run_id, step_id, "operator", "no command can arrive any more")
                self.released.add((run_id, step_id))

    # --------------------------------------------------------------- the start

    async def prepare(self) -> None:
        from tests.sim import test_sim_multi_matrix_faults as rigging

        self.scene_ids = sorted(rigging.SHOWS)
        async with rigging.hub(self.folder, clock=self.clock) as service:
            await rigging.set_up(service, self.rig)
            for trigger_id, when in (("button", {"kind": "button"}),
                                     ("daily", {"kind": "weekly", "days": list(range(7)), "time": "12:00"})):
                await service.save_trigger({"trigger_id": trigger_id, "name": trigger_id, "scene_id": "desk-game",
                                            "enabled": True, "when": when}, None, "operator")
        # The clock starts just before noon, so that jumps pass the daily time.
        now = datetime.now(UTC)
        self.offset = now.replace(hour=15, minute=59, second=0) - now


async def stress(seconds: float, seed: int) -> int:
    import pytest

    from tests.sim import test_sim_multi_matrix_faults as rigging

    chance = random.Random(seed)
    patch = pytest.MonkeyPatch()
    records = rigging.Records(patch)
    end, reported, rounds = time.monotonic() + seconds, time.monotonic(), 0
    total: Counter[str] = Counter()
    commands = 0
    try:
        while time.monotonic() < end:
            async with rigging.three_matrices() as rig:
                with tempfile.TemporaryDirectory(prefix="hub-stress-", ignore_cleanup_errors=True) as folder:
                    one = Stress(chance, rig, Path(folder), records)
                    await one.prepare()
                    try:
                        for _ in range(ROUNDS_PER_HUB):
                            if time.monotonic() >= end:
                                break
                            await one.round()
                            rounds += 1
                            if time.monotonic() - reported > 30:
                                reported = time.monotonic()
                                print(f"{rounds} rounds, {commands + len(rig.switches)} commands", flush=True)
                        await one.finish()
                    except Exception as error:
                        print(f"BROKEN with --seed {seed} in round {rounds + 1}: {type(error).__name__}: {error}")
                        traceback.print_exception(error, file=sys.stdout)
                        print(*one.events, sep="\n")
                        return 1
                    commands += len(rig.switches)
                    total += one.seen
                    total.update(step["outcome"] or step["state"] for run in one.settled.values() for step in run["steps"])
    finally:
        records.heal()
        patch.undo()
    print(f"All promises held: {rounds} rounds, {commands} commands, seed {seed}. {dict(sorted(total.items()))}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--seed", type=int, help="repeat the decisions of an earlier run")
    parser.add_argument("--hub", type=Path, metavar="FOLDER", help=argparse.SUPPRESS)
    parser.add_argument("--scene", help=argparse.SUPPRESS)
    parser.add_argument("--key", help=argparse.SUPPRESS)
    parser.add_argument("--stop", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.hub:
        asyncio.run(hub_to_kill(args.hub, args.scene, args.key, args.stop))
        return 0
    logging.disable(logging.CRITICAL)  # thousands of expected connection errors
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1_000_000)
    print(f"seed {seed}", flush=True)
    return asyncio.run(stress(args.seconds, seed))


if __name__ == "__main__":
    sys.exit(main())
