"""P1.1: the two-matrix harness addresses one device and refuses everything else.

Identities, topology and revisions come from the published contract vectors.
The expected routes, attempts and outcomes are the independent OpenAI-authored
P1.1 readiness vectors (``p1-1-synthetic-readiness.json``, SHA-256
``17c32a5be471c3a39070ce41452644f05d87d8d5803fcfcb9452c1aab831d04e``), copied
here as literals. Nothing in this file computes them from the harness.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import socket
from pathlib import Path

import pytest

from . import multi_matrix_harness as harness_module
from .multi_matrix_harness import Attempt, MultiMatrixHarness, PortRef, RouteRequest

pytestmark = pytest.mark.mock

CONTRACT = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "multi_matrix" / "contract_v1.json").read_text(encoding="utf-8")
)
REVISIONS = {case["id"]: case for case in CONTRACT["revisions"]}
IDENTITY = {case["id"]: case for case in CONTRACT["identity"]}
RECEIPTS = {case["id"]: case["expected"] for case in CONTRACT["receipts"]}

BASELINE = "58af6f2da0a0e16190395f3bf5b82faf109692569adcb22aaf0166227daece51"
CHANGED = "fb0560582c83b4cb455f55b0ed531d33fce120724bed65dbf961292923648a49"
SEED = (2, 2, 1, 1, 5, 6, 1, 1)
ROUTED = (1, 2, 1, 1, 5, 6, 1, 1)

A_IN, A_OUT = PortRef("matrix-a", "in-1"), PortRef("matrix-a", "out-1")
B_IN, B_OUT = PortRef("matrix-b", "in-1"), PortRef("matrix-b", "out-1")
REQUEST = RouteRequest("install-a", BASELINE, "matrix-a", A_IN, A_OUT)


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    """The harness must stay in memory."""

    def refuse(*args, **kwargs):
        raise AssertionError("the multi-matrix harness opened a socket")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "bind", refuse)


def make(case: str = "topology_baseline") -> MultiMatrixHarness:
    vector = REVISIONS[case]
    return MultiMatrixHarness(vector["projection"], vector["expected"]["revision"])


def test_the_published_vectors_are_the_ones_the_expectations_were_written_for():
    assert REVISIONS["topology_baseline"]["expected"]["revision"] == BASELINE
    assert REVISIONS["observation_and_collection_order"]["expected"]["revision"] == BASELINE
    assert REVISIONS["verified_capability_changed"]["expected"]["revision"] == CHANGED
    assert make().routes() == {"matrix-a": SEED, "matrix-b": SEED}


def test_an_invalid_topology_is_refused():
    broken = REVISIONS["missing_port_reference"]
    assert broken["expected"]["revision"] is None
    with pytest.raises(ValueError, match="revision"):
        make("missing_port_reference")
    with pytest.raises(ValueError, match="missing-in"):
        MultiMatrixHarness(broken["projection"], BASELINE)

    projection = copy.deepcopy(REVISIONS["topology_baseline"]["projection"])
    projection["devices"][0]["ports"][0]["number"] = True
    with pytest.raises(ValueError, match="no number"):
        MultiMatrixHarness(projection, BASELINE)


def test_the_same_port_number_on_two_devices_is_two_ports():
    case = IDENTITY["repeated_port_numbers"]
    left, right = case["input"]["left"], case["input"]["right"]
    assert left["number"] == right["number"]
    same = PortRef(left["device_id"], left["port_id"]) == PortRef(right["device_id"], right["port_id"])
    assert same is case["expected"]["same_port"]


@pytest.mark.parametrize(
    ("device_id", "source", "destination", "expected"),
    [
        ("matrix-a", A_IN, A_OUT, {"matrix-a": ROUTED, "matrix-b": SEED}),
        ("matrix-b", B_IN, B_OUT, {"matrix-a": SEED, "matrix-b": ROUTED}),
    ],
    ids=["one_switch_matrix-a", "one_switch_matrix-b"],
)
@pytest.mark.parametrize("topology", ["topology_baseline", "observation_and_collection_order"])
def test_one_switch_changes_one_output_of_one_matrix(topology, device_id, source, destination, expected):
    harness = make(topology)
    before = harness.routes()

    assert harness.route(RouteRequest("install-a", BASELINE, device_id, source, destination)) == "applied"

    assert harness.routes() == expected
    assert harness.attempts == (Attempt("install-a", device_id, "video switch", 1, 1),)
    assert before == {"matrix-a": SEED, "matrix-b": SEED}  # a snapshot, not a view


@pytest.mark.parametrize(
    ("change", "receipt", "outcome"),
    [
        pytest.param({"installation_id": "install-b"}, "wrong_installation", "installation_mismatch", id="wrong_installation"),
        pytest.param({"topology_revision": CHANGED}, "stale_hub_topology", "topology_conflict", id="stale_revision"),
        pytest.param({"source": B_IN}, "out_of_scope_effect", "policy_rejected", id="cross_device_source"),
        pytest.param({"destination": B_OUT}, "out_of_scope_effect", "policy_rejected", id="cross_device_destination"),
        pytest.param({"device_id": "matrix-b"}, "out_of_scope_effect", "policy_rejected", id="wrong_device"),
        pytest.param({"device_id": "matrix-c"}, "out_of_scope_effect", "policy_rejected", id="unknown_device"),
        pytest.param({"source": A_OUT}, "out_of_scope_effect", "policy_rejected", id="output_as_source"),
        pytest.param({"destination": A_IN}, "out_of_scope_effect", "policy_rejected", id="input_as_destination"),
        pytest.param(
            {"source": PortRef("matrix-a", "missing-in")}, "out_of_scope_effect", "policy_rejected", id="unknown_port"
        ),
    ],
)
def test_a_refused_request_calls_no_device(change, receipt, outcome):
    harness = make()

    assert harness.route(dataclasses.replace(REQUEST, **change)) == outcome == RECEIPTS[receipt]["outcome"]

    assert len(harness.attempts) == RECEIPTS[receipt]["direct_device_sends"] == 0
    assert harness.routes() == {"matrix-a": SEED, "matrix-b": SEED}


def test_the_all_outputs_selector_is_refused():
    """The device reads output 0 as every output, so even a declared port 0 must not reach it."""
    projection = copy.deepcopy(REVISIONS["topology_baseline"]["projection"])
    projection["devices"][0]["ports"].append({"port_id": "out-all", "direction": "output", "number": 0})
    harness = MultiMatrixHarness(projection, BASELINE)

    request = dataclasses.replace(REQUEST, destination=PortRef("matrix-a", "out-all"))
    assert harness.route(request) == "policy_rejected"

    assert harness.attempts == ()
    assert harness.routes() == {"matrix-a": SEED, "matrix-b": SEED}


def test_the_installation_is_checked_before_the_revision_and_the_ports():
    harness = make()
    wrong = RouteRequest("install-b", CHANGED, "matrix-a", B_IN, A_OUT)
    assert harness.route(wrong) == "installation_mismatch"
    assert harness.route(dataclasses.replace(wrong, installation_id="install-a")) == "topology_conflict"
    assert harness.attempts == ()


def test_a_call_the_device_refuses_is_still_an_attempt():
    projection = copy.deepcopy(REVISIONS["topology_baseline"]["projection"])
    projection["devices"][0]["ports"].append({"port_id": "in-9", "direction": "input", "number": 9})
    harness = MultiMatrixHarness(projection, BASELINE)

    assert harness.route(dataclasses.replace(REQUEST, source=PortRef("matrix-a", "in-9"))) == "device_rejected"

    assert harness.attempts == (Attempt("install-a", "matrix-a", "video switch", 1, 9),)
    assert harness.routes() == {"matrix-a": SEED, "matrix-b": SEED}


def test_a_write_to_the_wrong_matrix_is_caught(monkeypatch):
    """Control: the expectations above must fail for a harness that sends to the peer."""
    harness = make()
    real_dispatch, peer = harness_module.dispatch, harness._states["matrix-b"]
    monkeypatch.setattr(harness_module, "dispatch", lambda state, payload: real_dispatch(peer, payload))

    assert harness.route(REQUEST) == "device_rejected"
    assert harness.routes() != {"matrix-a": ROUTED, "matrix-b": SEED}


def test_duplicate_devices_and_ports_are_refused():
    projection = copy.deepcopy(REVISIONS["topology_baseline"]["projection"])
    projection["devices"][0]["ports"].append(dict(projection["devices"][0]["ports"][0]))
    with pytest.raises(ValueError, match="duplicate port"):
        MultiMatrixHarness(projection, BASELINE)
    projection = copy.deepcopy(REVISIONS["topology_baseline"]["projection"])
    projection["devices"].append(copy.deepcopy(projection["devices"][0]))
    with pytest.raises(ValueError, match="duplicate device"):
        MultiMatrixHarness(projection, BASELINE)
