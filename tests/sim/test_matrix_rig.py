"""2C: the simulated rig follows its rules, which are in ``matrix_rig_v1.md`` beside the vectors.

The expected results in ``matrix_rig_v1.json`` were worked out by hand by another
model family from those rules, without this code.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from .matrix_rig import LayoutRequest, MatrixRig
from .multi_matrix_harness import PortRef, RouteRequest

pytestmark = pytest.mark.mock

VECTORS = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "multi_matrix" / "matrix_rig_v1.json").read_text(
        encoding="utf-8"
    )
)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    """The rig must stay in memory."""

    def refuse(*args, **kwargs):
        raise AssertionError("the rig opened a socket")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "bind", refuse)


def send(rig: MatrixRig, step: dict[str, Any]) -> str:
    target = (step["installation_id"], step["topology_revision"], step["device_id"])
    if step["request"] == "route":
        return rig.route(RouteRequest(*target, PortRef(*step["source"]), PortRef(*step["destination"])))
    shown = step["input"]
    return rig.set_layout(LayoutRequest(*target, PortRef(*step["output"]), step["mode"], shown and PortRef(*shown)))


def pictures(rig: MatrixRig, wanted: dict[str, Any]) -> dict[str, Any]:
    return {at: rig.picture(PortRef(*at.split("/"))) for at in wanted}


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda case: case["id"])
def test_published_case(case):
    rig_map = VECTORS["maps"][case["map"]] if isinstance(case["map"], str) else case["map"]
    expected = case["expected"]
    if expected.get("map_refused"):
        with pytest.raises(ValueError):
            MatrixRig(rig_map)
        return
    rig = MatrixRig(rig_map)
    assert [send(rig, step) for step in case["steps"]] == expected["outcomes"]
    assert [
        {"device_id": a.device_id, "command": a.command, "values": list(a.values)} for a in rig.attempts
    ] == expected["attempts"]
    assert {device_id: list(inputs) for device_id, inputs in rig.routes().items()} == expected["routes"]
    layouts = {
        d: {out: {"mode": v.mode, "input": v.input} for out, v in outs.items()} for d, outs in rig.layouts().items()
    }
    assert layouts == expected["layouts"]
    assert pictures(rig, expected["pictures"]) == expected["pictures"]


@pytest.mark.parametrize("case", VECTORS["assignments"], ids=lambda case: "-".join(case["order"]))
def test_four_sources_reach_their_own_output_and_tile_in_every_order(case):
    rig = MatrixRig(VECTORS["maps"]["four-pc"])
    ids = (rig.installation_id, rig.topology_revision)
    for output, source in enumerate(case["order"], 1):
        chosen = PortRef("bk-a", f"in{source.removeprefix('pc-')}")
        assert rig.route(RouteRequest(*ids, "bk-a", chosen, PortRef("bk-a", f"out{output}"))) == "applied"
    for output in range(1, 9):
        chosen = PortRef("bk-b", f"in{(output - 1) % 4 + 1}")
        assert rig.route(RouteRequest(*ids, "bk-b", chosen, PortRef("bk-b", f"out{output}"))) == "applied"
    assert rig.set_layout(LayoutRequest(*ids, "mv-a", PortRef("mv-a", "out2"), "quad")) == "applied"
    assert pictures(rig, case["pictures"]) == case["pictures"]


def test_all_24_assignments_are_covered():
    assert len({tuple(case["order"]) for case in VECTORS["assignments"]}) == 24
    assert all(len(case["pictures"]) == 5 for case in VECTORS["assignments"])


def test_results_are_snapshots_and_two_rigs_share_nothing():
    first, second = MatrixRig(VECTORS["maps"]["bench"]), MatrixRig(VECTORS["maps"]["bench"])
    routes, layouts = first.routes(), first.layouts()
    ids = (first.installation_id, first.topology_revision)
    first.route(RouteRequest(*ids, "retro-a", PortRef("retro-a", "in4"), PortRef("retro-a", "out1")))
    first.set_layout(LayoutRequest(*ids, "mv-a", PortRef("mv-a", "out1"), "quad"))
    assert (second.routes(), second.layouts(), second.attempts) == (routes, layouts, ())
    assert first.routes() != routes and first.layouts() != layouts


@pytest.mark.parametrize("at", [("capture-a", "in9"), ("bk-a", "out1"), ("gone", "in1")])
def test_a_picture_needs_an_existing_input(at):
    with pytest.raises(ValueError, match="not an input"):
        MatrixRig(VECTORS["maps"]["bench"]).picture(PortRef(*at))
