"""Many things at once on three simulated matrices: scenes, cancels, triggers, clock changes and somebody else.

``Rig`` in ``test_sim_multi_matrix_faults`` records every command that reached a matrix and compares it with the
receipts. Tests with chance name their seed, and the same seed makes the same decisions.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.domain.scene_types import SceneRefusedError
from hub.runtime.composition import CLEANUP_TIMEOUT
from hub.runtime.device_sessions import SessionTiming
from hub.runtime.multi_matrix import MultiMatrix

from .test_sim_multi_matrix_faults import (
    DESK,
    HALL,
    LIVE,
    READ,
    SCENES,
    SHOWS,
    SWITCH,
    fences,
    finished,
    history,
    hub,
    outcomes,
    press,
    ready,
    rig,  # noqa: F401 - the fixture
    run,
    save_scenes,
    set_up,
    states,
    until,
)

pytestmark = pytest.mark.mock


async def try_to_run(service: MultiMatrix, scene_id: str, key: str, caller: str = "operator") -> dict[str, Any] | None:
    """The finished run, or None when the scene was refused before it began."""
    try:
        return await run(service, scene_id, key, caller)
    except SceneRefusedError:
        return None


def with_pause(scene_id: str, *shows: str, milliseconds: int = 60_000) -> dict[str, Any]:
    """These scenes in one, with a pause between them."""
    steps: list[dict[str, Any]] = []
    for name in shows:
        steps += [{"kind": "wait", "milliseconds": milliseconds}] if steps else []
        steps += SCENES[name]["steps"]
    return {**SCENES[shows[0]], "scene_id": scene_id, "name": scene_id, "steps": steps}


# ------------------------------------------------------------ many scenes at once


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_twenty_scenes_at_once_send_every_step_once(rig, tmp_path, seed):  # noqa: F811
    """Each request comes twice, as from a client that lost the answer. The clients use the same keys."""
    chance = random.Random(seed)
    asked = [(chance.choice(sorted(SHOWS)), f"key-{number // 2}", ("phone", "operator")[number % 2]) for number in range(10)]
    async with hub(tmp_path) as service:
        await set_up(service, rig)
        ended = await asyncio.gather(*(try_to_run(service, *item) for item in asked * 2))
        runs = [item for item in ended if item]
        for first, second in zip(ended[:10], ended[10:], strict=True):
            assert first is None or second is None or first["run_id"] == second["run_id"], f"seed {seed}"
        assert len({item["run_id"] for item in runs}) >= 5, f"seed {seed}"
        rig.agrees_with(*runs)
    async with hub(tmp_path) as service:
        assert await fences(service) == []
        assert [await service.run_state(item["run_id"], "operator") for item in runs] == runs


async def test_scenes_for_the_same_output_run_one_after_the_other(rig, tmp_path):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-pc", "hall-game", "hall-other")
        ended = await asyncio.gather(*(run(service, scene_id, f"{scene_id}-{number}")
                                       for number in range(3) for scene_id in ("hall-pc", "hall-game", "hall-other")))
        done = [item["scene_id"] for item in ended if outcomes(item) == ["applied", "applied"]]
        assert len(done) >= 3
        # Each scene is two commands, so in the log they come in pairs of one scene.
        log = [switch.command for switch in rig.switches]
        pairs = [tuple(log[index:index + 2]) for index in range(0, len(log), 2)]
        assert sorted(pairs) == sorted(tuple(rig.commands[scene_id].values()) for scene_id in done)
        rig.agrees_with(*ended)


async def test_two_scenes_that_are_safe_alone_never_show_the_private_pc_together(rig, tmp_path):  # noqa: F811
    """One brings the private picture to the hall matrix, the other opens the way from there to the capture input."""
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-pc")
        rig.by_hand(DESK, 8, 2)
        await save_scenes(service, rig, [{**SCENES["stream"], "scene_id": "open", "name": "open", "steps": [
            {"kind": "route", "device_id": device_id, "source_port_id": "in8", "destination_port_id": output}
            for device_id, output in ((HALL, "out8"), (LIVE, "out1"))]}])
        plan, both_planned = service._runner._plan_or_known, asyncio.Barrier(2)

        async def plan_together(*args: Any) -> Any:
            planned = await plan(*args)
            async with asyncio.timeout(5):
                await both_planned.wait()
            return planned

        service._runner._plan_or_known = plan_together  # type: ignore[method-assign]
        ended = await asyncio.gather(run(service, "hall-pc", "k1"), run(service, "open", "k2"))
        assert sorted(states(item)[0] for item in ended) == ["confirmed", "failed"]
        rig.agrees_with(*ended)


async def test_a_second_scene_for_an_output_waits_for_the_first_one(rig, tmp_path):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "stream", "stream-other")
        record, go_on = service._journal.finish_step, asyncio.Event()

        async def finish_later(*args: Any) -> Any:  # the first command has landed, but its end is not recorded yet
            await go_on.wait()
            return await record(*args)

        service._journal.finish_step = finish_later
        first = await service.run("stream", "operator", "k1", None)
        await until(lambda: len(rig.switches) == 1)
        second = asyncio.create_task(try_to_run(service, "stream-other", "k2"))
        await asyncio.wait({second}, timeout=0.5)
        waited = not second.done() and len(rig.switches) == 1
        go_on.set()  # first, because the hub cannot stop before
        assert waited, "the second scene did not wait"
        assert outcomes(await finished(service, first["run_id"])) == ["applied"] * 3
        ended = await second
        assert ended is not None and outcomes(ended) == ["applied"] * 3


async def test_a_scene_that_waited_long_for_its_turn_still_runs(rig, tmp_path):  # noqa: F811
    clock = [datetime(2026, 6, 15, 11, 0, tzinfo=UTC)]
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await set_up(service, rig, "desk-game")
        await save_scenes(service, rig, [{**with_pause("long", "desk-pc", "live", milliseconds=300)}])
        first = await service.run("long", "operator", "k1", None)
        await until(lambda: rig.sent(DESK) == [(1, 1)])
        second = await service.run("desk-game", "operator", "k2", None)
        clock[0] += timedelta(seconds=61)
        await finished(service, first["run_id"])
        assert outcomes(await finished(service, second["run_id"])) == ["applied"]


async def test_the_same_key_finds_its_run_also_when_the_scene_changed_what_is_shown(rig, tmp_path):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-game")
        both = {**SCENES["hall-game"], "scene_id": "both", "name": "both", "steps": [
            {"kind": "route", "device_id": DESK, "source_port_id": "in3", "destination_port_id": "out7"},
            {"kind": "route", "device_id": HALL, "source_port_id": "in8", "destination_port_id": "out1"},
        ]}
        await save_scenes(service, rig, [both])
        rig.by_hand(DESK, 7, 2)
        rig.by_hand(HALL, 1, 7)  # so far the hall TV gets its picture over the cable that the scene changes
        first = await run(service, "both", "k")
        assert outcomes(first) == ["applied", "applied"]
        assert await run(service, "both", "k") == first


# ------------------------------------------------------------------ cancelling


@pytest.mark.parametrize("seed", range(4))
async def test_a_cancel_at_any_moment_ends_every_run_honestly(rig, tmp_path, seed):  # noqa: F811
    chance = random.Random(seed)
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc", "hall-other", "stream", "live")

        async def start_and_cancel(number: int) -> dict[str, Any] | None:
            try:
                started = await service.run(chance.choice(["desk-pc", "hall-other", "stream", "live"]), "operator", f"k{number}", None)
            except SceneRefusedError:
                return None
            await asyncio.sleep(chance.uniform(0, 0.15))
            await service.cancel(started["run_id"], "operator")
            return await finished(service, started["run_id"])

        runs = [item for item in await asyncio.gather(*map(start_and_cancel, range(10))) if item]
        assert runs, f"seed {seed}"
        for item in runs:
            # A send gate can refuse a step before the cancellation arrives.
            # Its dependents then finish as skipped, with no device outcome.
            # Require the receipt to trace each skip back to a refused send.
            refused = set()
            for step in item["steps"]:
                if step["state"] == "skipped":
                    assert step["outcome"] is None, (seed, item)
                    assert step["detail"] in {f"{key} was not confirmed" for key in refused}, (seed, item)
                    refused.add(step["step_id"])
                else:
                    assert step["state"] in {"confirmed", "failed", "cancelled"}, (seed, item)
                    if step["state"] == "failed":
                        assert step["outcome"] in {"unreachable_before_send", "policy_rejected"}, (seed, item)
                        refused.add(step["step_id"])
        rig.agrees_with(*runs)
        assert await fences(service) == []
        after = await run(service, "live", "last")
        assert outcomes(after) == ["applied"], "a cancelled run gives its outputs back"


async def test_a_cancel_during_a_send_lets_it_end_and_stops_the_rest(rig, tmp_path):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other")
        rig[DESK].hold = SWITCH
        started = await service.run("hall-other", "operator", "k", None)
        await rig[DESK].waiting.wait()
        await service.cancel(started["run_id"], "operator")
        rig[DESK].let_go()
        ended = await finished(service, started["run_id"])
        assert states(ended) == ["confirmed", "cancelled"] and ended["cancel_requested"]
        rig.agrees_with(ended)


async def test_a_stop_with_a_slow_matrix_ends_in_time_and_leaves_nothing_unknown(rig, tmp_path):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-other")
        await save_scenes(service, rig, [{**SCENES["hall-other"], "scene_id": "many", "name": "many", "steps": [
            {"kind": "route", "device_id": DESK, "source_port_id": "in3", "destination_port_id": output}
            for output in ("out1", "out7", "out8")]}])
        rig[DESK].faults.update({"latency_ms": 400})
        started = await service.run("many", "operator", "k", None)
        await until(lambda: len(rig.switches) == 1)
        begun = asyncio.get_running_loop().time()
    assert asyncio.get_running_loop().time() - begun < CLEANUP_TIMEOUT
    rig[DESK].clear_faults()
    async with hub(tmp_path) as service:
        ended = await service.run_state(started["run_id"], "operator")
        assert states(ended) == ["confirmed", "cancelled", "cancelled"] and await fences(service) == []
        rig.agrees_with(ended)


# --------------------------------------------------------- triggers and the clock


def trigger(trigger_id: str, scene_id: str, when: dict[str, Any]) -> dict[str, Any]:
    return {"trigger_id": trigger_id, "name": trigger_id, "scene_id": scene_id, "enabled": True, "when": when}


async def look(service: MultiMatrix) -> None:
    """What the hub does by itself at the latest every 30 seconds."""
    await service._scheduler.tick()
    await service._scheduler.wait_for_runs()


async def happened(service: MultiMatrix, trigger_id: str) -> list[str]:
    return [item["state"] for item in await history(service, trigger_id)]


async def test_a_schedule_a_button_and_a_client_at_the_same_moment(rig, tmp_path):  # noqa: F811
    clock = [datetime(2026, 6, 15, 10, 59, 50, tzinfo=UTC)]  # a Monday, 06:59:50 in New York
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await set_up(service, rig, "desk-pc", "desk-game", "live")
        await service.save_trigger(trigger("morning", "desk-pc", {"kind": "weekly", "days": [0], "time": "07:00"}), None, "operator")
        await service.save_trigger(trigger("button", "desk-game", {"kind": "button"}), None, "operator")
        clock[0] += timedelta(seconds=12)
        _, _, pressed, again, client = await asyncio.gather(
            look(service), look(service), press(service, "button", "e1"), press(service, "button", "e1"),
            run(service, "live", "k"),
        )
        assert pressed == again and pressed["state"] == "finished"
        assert await happened(service, "morning") == ["finished"]
        runs = [pressed["run"], (await history(service, "morning"))[0]["run"], client]
        assert [outcomes(item) for item in runs] == [["applied"]] * 3
        assert sorted(rig.sent(DESK)) == [(1, 1), (1, 2)] and rig.sent(LIVE) == [(2, 1)]
        rig.agrees_with(*runs)


async def test_a_clock_that_jumps_back_and_forth_runs_a_schedule_once(rig, tmp_path):  # noqa: F811
    start = datetime(2026, 6, 15, 10, 59, 50, tzinfo=UTC)
    clock = [start]
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await set_up(service, rig, "desk-pc")
        await service.save_trigger(trigger("morning", "desk-pc", {"kind": "weekly", "days": [0], "time": "07:00"}), None, "operator")
        for seconds in (0, 12, -3600, 5, 13, -86_400, 14, 40):
            clock[0] = start + timedelta(seconds=seconds)
            await look(service)
        assert await happened(service, "morning") == ["finished"] and rig.sent() == [(1, 1)]
    clock[0] = start - timedelta(minutes=5)  # and the hub starts again with the wrong time
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await ready(service)
        for seconds in (-300, 12, 30):
            clock[0] = start + timedelta(seconds=seconds)
            await look(service)
        assert await happened(service, "morning") == ["finished"] and rig.sent() == [(1, 1)]


@pytest.mark.parametrize(
    ("time", "day", "due"),
    [
        ("01:30", datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 1, 5, 30, tzinfo=UTC)),  # it comes twice
        ("02:30", datetime(2027, 3, 14, tzinfo=UTC), datetime(2027, 3, 14, 7, 0, tzinfo=UTC)),  # it never comes
    ],
)
async def test_a_schedule_in_the_night_of_the_time_change_runs_once(rig, tmp_path, time, day, due):  # noqa: F811
    clock = [day]
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await set_up(service, rig, "desk-pc")
        await service.save_trigger(trigger("night", "desk-pc", {"kind": "weekly", "days": [6], "time": time}), None, "operator")
        clock[0] = due - timedelta(seconds=1)
        await look(service)
        assert rig.sent() == []
        clock[0] = due + timedelta(seconds=1)
        await look(service)
        assert await happened(service, "night") == ["finished"] and rig.sent() == [(1, 1)]
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await ready(service)
        for _ in range(20):
            clock[0] += timedelta(minutes=10)
            await look(service)
        assert await happened(service, "night") == ["finished"] and rig.sent() == [(1, 1)]


@pytest.mark.parametrize("jump", [timedelta(hours=1), timedelta(hours=-1)])
@pytest.mark.parametrize("moment", ["before the switch", "after the switch"])
async def test_a_clock_change_during_a_scene_never_makes_up_a_success(rig, tmp_path, jump, moment):  # noqa: F811
    clock = [datetime(2026, 10, 25, 0, 59, 59, tzinfo=UTC)]
    async with hub(tmp_path, clock=lambda: clock[0]) as service:
        await set_up(service, rig, "hall-other", "live")

        def change(*_: object) -> None:
            clock[0] += jump

        if moment == "after the switch":
            rig.after_switch = change
            ended = await run(service, "hall-other", "k")
        else:
            rig[DESK].hold = SWITCH
            started = await service.run("hall-other", "operator", "k", None)
            await rig[DESK].waiting.wait()
            change()
            rig[DESK].let_go()
            ended = await finished(service, started["run_id"])
        rig.after_switch = lambda switch: None
        if jump > timedelta(0):
            assert rig.sent(HALL) == [], "the plan is an hour old"
        after = await run(service, "live", "k2")
        assert outcomes(after) == ["applied"]
        rig.agrees_with(ended, after)


# ------------------------------------------------------------- somebody else


@pytest.mark.parametrize("seed", range(3))
async def test_somebody_who_switches_the_same_matrices_changes_no_promise(rig, tmp_path, seed):  # noqa: F811
    """Only on outputs that are not on the way to the capture input: there the rules do not hold against others."""
    chance = random.Random(seed)
    async with hub(tmp_path) as service:
        await set_up(service, rig, "desk-pc", "desk-game", "live", "stream-camera")

        async def somebody() -> None:
            while True:
                device_id, output = chance.choice([(DESK, 1), (HALL, 1), (LIVE, 2)])
                rig.by_hand(device_id, output, chance.randint(1, 8))
                await asyncio.sleep(chance.uniform(0, 0.02))

        other = asyncio.create_task(somebody())
        try:
            ended = await asyncio.gather(*(try_to_run(service, chance.choice(["desk-pc", "desk-game", "live", "stream-camera"]), f"k{number}")
                                           for number in range(8)))
        finally:
            other.cancel()
        runs = [item for item in ended if item]
        assert runs, f"seed {seed}"
        rig.agrees_with(*runs)
        assert len(await fences(service)) <= sum(states(item).count("unknown") for item in runs)


@pytest.mark.parametrize("changed", [True, False])
async def test_a_private_picture_that_somebody_put_on_the_way_is_not_captured_by_a_running_scene(rig, tmp_path, changed):  # noqa: F811
    async with hub(tmp_path) as service:
        await set_up(service, rig, "hall-pc")
        slow = with_pause("slow", "desk-game", "live", milliseconds=300)
        slow["steps"][2:] = [
            {"kind": "route", "device_id": LIVE, "source_port_id": "in8", "destination_port_id": "out1"},
        ]
        rig.by_hand(HALL, 8, 8)
        rig.by_hand(DESK, 8, 2)
        await ready(service)
        await save_scenes(service, rig, [slow])
        started = await service.run("slow", "operator", "k", None)
        await until(lambda: rig.sent(DESK) == [(1, 2)])
        if changed:
            rig.by_hand(DESK, 8, 1)
        ended = await finished(service, started["run_id"])
        assert outcomes(ended) == ["applied", None, "policy_rejected" if changed else "applied"]
        assert rig.sent(LIVE) == ([] if changed else [(1, 8)])
    assert rig.leaks == []


# ------------------------------------------------- changes while a scene is running


async def change_rights(service: MultiMatrix) -> None:
    saved = service.setup()
    clients = [{"client_id": "phone", "device_ids": [DESK]}, {"client_id": "tablet", "device_ids": [DESK]}]
    await service.save_setup({**saved["setup"], "clients": clients}, saved["revision"], {})


async def remove_client(service: MultiMatrix) -> None:
    saved = service.setup()
    await service.save_setup({**saved["setup"], "clients": []}, saved["revision"], {})


async def protect_the_monitor(service: MultiMatrix) -> None:
    saved = service.setup()
    policy = {**saved["setup"]["policy"], "protected_inputs": [{"device_id": "live-monitor", "port_id": "in"}]}
    await service.save_setup({**saved["setup"], "policy": policy}, saved["revision"], {})


async def pull_a_cable(service: MultiMatrix) -> None:
    saved = service.setup()
    cables = [item for item in saved["setup"]["connections"] if item["connection_id"] != "hall-tv"]
    await service.save_setup({**saved["setup"], "connections": cables}, saved["revision"], {})


async def edit_the_scene(service: MultiMatrix) -> None:
    saved = service.scene("two")
    await service.save_scene({**saved["scene"], "steps": saved["scene"]["steps"][:1]}, saved["revision"])


async def delete_the_scene(service: MultiMatrix) -> None:
    await service.delete_scene("two", service.scene("two")["revision"])


@pytest.mark.parametrize("change", [change_rights, remove_client, protect_the_monitor, pull_a_cable, edit_the_scene, delete_the_scene])
@pytest.mark.parametrize("moment", ["during a pause", "while the matrix is busy"])
async def test_a_change_during_a_run_counts_before_the_next_command(rig, tmp_path, change, moment):  # noqa: F811
    async with hub(tmp_path, timing=SessionTiming(connect=3, read=3, send=3, poll=0.05, first_delay=0.05)) as service:
        await set_up(service, rig, "desk-pc")
        await save_scenes(service, rig, [with_pause("two", "desk-pc", "live", milliseconds=800)])
        started = await service.run("two", "phone", "k", None)
        await until(lambda: rig.sent() == [(1, 1)])
        if moment == "while the matrix is busy":  # then the last check is already waiting for its turn
            rig[LIVE].hold = READ
            await rig[LIVE].waiting.wait()
            session, asked = service._sessions.session(LIVE), asyncio.Event()
            assert session is not None
            send = session.send

            async def noted(*args: Any) -> Any:
                asked.set()
                return await send(*args)

            session.send = noted  # type: ignore[method-assign]
            await asyncio.wait_for(asked.wait(), 5)
        # The change may wait for a command that is under way. Once it is answered, it counts for all that follow.
        changing = asyncio.create_task(change(service))
        await asyncio.wait({changing}, timeout=0.5)
        sent_before = None if not changing.done() else rig.sent()
        rig[LIVE].let_go()
        await changing
        sent_before = sent_before if sent_before is not None else rig.sent()
        ended = await finished(service, started["run_id"])
        assert rig.sent() == sent_before
        assert states(ended) == ["confirmed", "confirmed", "failed" if sent_before == [(1, 1)] else "confirmed"]
        rig.agrees_with(ended)
