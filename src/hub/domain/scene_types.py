"""The shared types of multi-matrix scenes: topology, scene, plan, sending and receipts.

Data and interfaces only. The rules are in ``docs/api/MULTI_MATRIX_SCENE_ENGINE_V1.md``.
Nothing in the running hub uses them yet.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

from ..persistence.multi_matrix_registry import is_identifier
from .scene_permissions import Authority, Effect, Principal

_DIGEST = re.compile(r"[0-9a-f]{64}")

Direction = Literal["input", "output"]
Scope = Literal["local", "global"]
LayoutMode = Literal["single", "quad"]

#: The receipt outcomes of the contract, plus the identity errors of its registry.
Outcome = Literal[
    "accepted",
    "delegated_accepted",
    "simulated_not_applied",
    "applied",
    "generation_conflict",
    "topology_conflict",
    "policy_rejected",
    "unreachable_before_send",
    "delivery_unknown",
    "converged_unattributed",
    "installation_mismatch",
    "authority_unknown",
    "authority_conflict",
    "idempotency_conflict",
    "binding_unverified",
]

StepState = Literal["pending", "attempting", "confirmed", "failed", "skipped", "cancelled", "unknown"]

#: What a finished attempt means for its step. Anything unproven is "unknown" and stays fenced.
STATE_OF_OUTCOME: Mapping[Outcome, StepState] = {
    "applied": "confirmed",
    "simulated_not_applied": "skipped",
    "delegated_accepted": "unknown",
    "delivery_unknown": "unknown",
    "converged_unattributed": "unknown",
    "generation_conflict": "failed",
    "topology_conflict": "failed",
    "policy_rejected": "failed",
    "unreachable_before_send": "failed",
    "installation_mismatch": "failed",
    "authority_unknown": "failed",
    "authority_conflict": "failed",
    "idempotency_conflict": "failed",
    "binding_unverified": "failed",
}


def revision_of(value: object) -> str:
    """The SHA-256 of the contract's canonical JSON. The caller sorts the collections."""
    _check_canonical(value)
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _check_canonical(value: object) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if not value.isascii():
            raise ValueError("canonical strings are ASCII")
    elif isinstance(value, int):
        if not 0 <= value < 2**53:
            raise ValueError("canonical numbers are integers from 0 through 2^53-1")
    elif isinstance(value, list):
        for item in value:
            _check_canonical(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key.isascii():
                raise ValueError("canonical keys are ASCII strings")
            _check_canonical(item)
    else:
        raise ValueError(f"no canonical form for {type(value).__name__}")


class SceneRefusedError(Exception):
    """A request that was refused before any send. ``subject`` names the step, device or port."""

    def __init__(self, outcome: Outcome, detail: str, subject: str | None = None) -> None:
        super().__init__(f"{outcome}: {detail}")
        self.outcome = outcome
        self.detail = detail
        self.subject = subject


# ------------------------------------------------------------------ topology


def _unique(values: Iterable[object]) -> bool:
    items = list(values)
    return len(set(items)) == len(items)


def _require(valid: bool, message: str) -> None:
    """A revision is only worth something when it covers valid fields, so an invalid value is never built."""
    if not valid:
        raise ValueError(message)


def _require_milliseconds(value: object) -> None:
    _require(type(value) is int and 0 <= value < 2**53, "a wait is a whole number of milliseconds")


def _require_id(*values: str) -> None:
    _require(all(is_identifier(value) for value in values), "an ID is not a valid identifier")


def _require_utc(moment: datetime) -> None:
    _require(moment.utcoffset() == timedelta(0), "a time is timezone-aware UTC")


@dataclass(frozen=True, order=True)
class PortRef:
    """A port named by its device and stable ID. A port number alone never identifies one."""

    device_id: str
    port_id: str

    def __post_init__(self) -> None:
        _require_id(self.device_id, self.port_id)

    def projection(self) -> dict[str, str]:
        return {"device_id": self.device_id, "port_id": self.port_id}


@dataclass(frozen=True)
class Port:
    port_id: str
    direction: Direction
    number: int

    def __post_init__(self) -> None:
        _require_id(self.port_id)
        _require(self.direction in ("input", "output"), "a port is an input or an output")
        _require(type(self.number) is int and self.number >= 1, "port numbers start at 1")


@dataclass(frozen=True)
class TopologyDevice:
    """``route`` in ``capabilities`` marks a matrix, ``layout`` a multiviewer; a source or sink has neither."""

    device_id: str
    model_id: str
    capabilities: frozenset[str]
    ports: tuple[Port, ...]
    #: Capability names whose flag is false; they belong to the revision as well.
    absent_capabilities: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require_id(self.device_id, self.model_id, *self.capabilities, *self.absent_capabilities)
        _require(not self.capabilities & self.absent_capabilities, "a capability is present or absent, not both")
        _require(_unique(port.port_id for port in self.ports), "a port ID occurs twice on one device")
        _require(_unique((port.direction, port.number) for port in self.ports), "one physical port has two IDs")


@dataclass(frozen=True)
class Connection:
    """One cable, from an output to an input."""

    connection_id: str
    source: PortRef
    destination: PortRef

    def __post_init__(self) -> None:
        _require_id(self.connection_id)


@dataclass(frozen=True)
class Topology:
    installation_id: str
    policy_revision: str
    devices: tuple[TopologyDevice, ...]
    connections: tuple[Connection, ...]

    def __post_init__(self) -> None:
        _require_id(self.installation_id)
        _require(_DIGEST.fullmatch(self.policy_revision) is not None, "the policy revision is a SHA-256 digest")
        _require(_unique(device.device_id for device in self.devices), "a device ID occurs twice")
        _require(_unique(cable.connection_id for cable in self.connections), "a cable ID occurs twice")
        directions = {
            PortRef(device.device_id, port.port_id): port.direction for device in self.devices for port in device.ports
        }
        for cable in self.connections:
            _require(directions.get(cable.source) == "output", "a cable starts at an output of a known device")
            _require(directions.get(cable.destination) == "input", "a cable ends at an input of a known device")

    def projection(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "installation_id": self.installation_id,
            "policy_revision": self.policy_revision,
            "devices": [
                {
                    "device_id": device.device_id,
                    "model_id": device.model_id,
                    "capabilities": {
                        **dict.fromkeys(device.absent_capabilities, False),
                        **dict.fromkeys(device.capabilities, True),
                    },
                    "ports": [
                        {"port_id": port.port_id, "direction": port.direction, "number": port.number}
                        for port in sorted(device.ports, key=lambda port: port.port_id)
                    ],
                }
                for device in sorted(self.devices, key=lambda device: device.device_id)
            ],
            "connections": [
                {
                    "connection_id": cable.connection_id,
                    "from": cable.source.projection(),
                    "to": cable.destination.projection(),
                }
                for cable in sorted(self.connections, key=lambda cable: cable.connection_id)
            ],
        }

    @property
    def revision(self) -> str:
        return revision_of(self.projection())


@dataclass(frozen=True)
class Policy:
    """The owner's limits. ``revision`` is what the topology embeds as ``policy_revision``."""

    #: Outputs of source devices that must never reach a capture input, not even for a moment.
    private_sources: frozenset[PortRef] = frozenset()
    #: Inputs that record or stream.
    capture_inputs: frozenset[PortRef] = frozenset()
    #: Inputs of sinks whose picture a scene must not change.
    protected_inputs: frozenset[PortRef] = frozenset()

    @property
    def revision(self) -> str:
        return revision_of(
            {
                "schema_version": 1,
                "private_sources": [port.projection() for port in sorted(self.private_sources)],
                "capture_inputs": [port.projection() for port in sorted(self.capture_inputs)],
                "protected_inputs": [port.projection() for port in sorted(self.protected_inputs)],
            }
        )


# --------------------------------------------------------- commands and scenes


@dataclass(frozen=True)
class Route:
    """Show ``source`` (an input) on ``destination`` (an output) of the same matrix."""

    source: PortRef
    destination: PortRef

    def __post_init__(self) -> None:
        _require(self.source.device_id == self.destination.device_id, "a route stays on one matrix")

    @property
    def device_id(self) -> str:
        return self.destination.device_id

    @property
    def output(self) -> PortRef:
        return self.destination

    @property
    def effect(self) -> Effect:
        return Effect("route", self.device_id)

    def projection(self) -> dict[str, Any]:
        return {
            "kind": "route",
            "device_id": self.device_id,
            "source_port_id": self.source.port_id,
            "destination_port_id": self.destination.port_id,
        }


@dataclass(frozen=True)
class SetLayout:
    """Show one input (``single``) or all of them (``quad``, no ``input``) on one multiviewer output."""

    output: PortRef
    mode: LayoutMode
    input: PortRef | None = None

    def __post_init__(self) -> None:
        _require(self.mode in ("single", "quad"), "a layout is single or quad")
        _require((self.mode == "single") == (self.input is not None), "single names one input and quad names none")
        _require(self.input is None or self.input.device_id == self.output.device_id, "a layout stays on one device")

    @property
    def device_id(self) -> str:
        return self.output.device_id

    @property
    def effect(self) -> Effect:
        return Effect("output_setting", self.device_id)

    def projection(self) -> dict[str, Any]:
        return {
            "kind": "set_layout",
            "device_id": self.device_id,
            "output_port_id": self.output.port_id,
            "mode": self.mode,
            "input_port_id": self.input.port_id if self.input else None,
        }


#: What a device can be told. Each one changes exactly one output.
Command = Route | SetLayout


@dataclass(frozen=True)
class ShowSource:
    """Bring a source to a sink. ``via`` names cables when more than one path exists."""

    source: PortRef
    destination: PortRef
    via: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_id(*self.via)

    def projection(self) -> dict[str, Any]:
        return {
            "kind": "show_source",
            "source": self.source.projection(),
            "destination": self.destination.projection(),
            "via": list(self.via),
        }


@dataclass(frozen=True)
class Wait:
    """A pause. Whole milliseconds keep the existing fractional seconds exactly."""

    milliseconds: int

    def __post_init__(self) -> None:
        _require_milliseconds(self.milliseconds)

    def projection(self) -> dict[str, Any]:
        return {"kind": "wait", "milliseconds": self.milliseconds}


@dataclass(frozen=True)
class RunScene:
    """All steps of another saved scene."""

    scene_id: str

    def projection(self) -> dict[str, Any]:
        return {"kind": "run_scene", "scene_id": self.scene_id}


SceneAction = Route | SetLayout | ShowSource | Wait | RunScene


@dataclass(frozen=True)
class Scene:
    scene_id: str
    installation_id: str
    name: str
    scope: Scope
    device_ids: frozenset[str]
    dependency_ids: frozenset[str]
    steps: tuple[SceneAction, ...]

    @property
    def revision(self) -> str:
        """Covers what the scene does. Its ID and name are not part of it. An invalid scene has none."""
        _require_id(self.installation_id, *self.device_ids, *self.dependency_ids)
        _require_id(*(step.scene_id for step in self.steps if isinstance(step, RunScene)))
        _require(self.scope in ("local", "global"), "a scene is local or global")
        _require(len(self.device_ids) == 1 or self.scope == "global", "a local scene names one device")
        _require(bool(self.device_ids), "a scene names its devices")
        return revision_of(
            {
                "schema_version": 1,
                "installation_id": self.installation_id,
                "scope": self.scope,
                "device_ids": sorted(self.device_ids),
                "dependency_ids": sorted(self.dependency_ids),
                "steps": [step.projection() for step in self.steps],
            }
        )


# ------------------------------------------------------- observations and plan


@dataclass(frozen=True)
class DeviceObservation:
    """What one device last reported. A port missing from both maps is unknown."""

    device_id: str
    observed_at: datetime
    routes: Mapping[PortRef, PortRef | None] = field(default_factory=dict)
    layouts: Mapping[PortRef, SetLayout] = field(default_factory=dict)
    audio_isolated: bool = False
    streaming: frozenset[PortRef] = frozenset()

    def __post_init__(self) -> None:
        _require_utc(self.observed_at)


@dataclass(frozen=True)
class PlannedStep:
    """One command or one wait; exactly one of the two is set."""

    step_id: str
    command: Command | None
    wait_ms: int = 0
    #: Steps that must be confirmed first.
    after: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_milliseconds(self.wait_ms)
        _require(self.command is None or self.wait_ms == 0, "a step is a command or a wait")

    def projection(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "command": self.command.projection() if self.command else None,
            "wait_ms": self.wait_ms,
            "after": sorted(self.after),
        }


@dataclass(frozen=True)
class RequestBasis:
    """What was saved when a scene was asked for. It is known also when the devices allow no plan now."""

    installation_id: str
    scene_id: str
    scene_revision: str
    dependency_revisions: tuple[tuple[str, str], ...]
    topology_revision: str
    policy_revision: str
    authority_epoch: int
    principal_id: str

    def projection(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "installation_id": self.installation_id,
            "scene_id": self.scene_id,
            "scene_revision": self.scene_revision,
            "dependencies": [list(pair) for pair in sorted(self.dependency_revisions)],
            "topology_revision": self.topology_revision,
            "policy_revision": self.policy_revision,
            "authority_epoch": self.authority_epoch,
            "principal_id": self.principal_id,
        }

    @property
    def digest(self) -> str:
        return revision_of(self.projection())


@dataclass(frozen=True)
class ScenePlan:
    """An expanded preview with everything it depends on. It never sends by itself."""

    installation_id: str
    scene_id: str
    scene_revision: str
    dependency_revisions: tuple[tuple[str, str], ...]
    topology_revision: str
    policy_revision: str
    authority_epoch: int
    principal_id: str
    expires_at: datetime
    steps: tuple[PlannedStep, ...]
    #: Outputs the plan sets: one run at a time.
    exclusive: frozenset[PortRef]
    #: Other outputs the resulting pictures depend on: many readers, no writer.
    shared: frozenset[PortRef]
    #: Whoever pressed the button of a trigger that ``principal_id`` owns. They need the permission as well.
    pressed_by: str | None = None

    def __post_init__(self) -> None:
        _require_utc(self.expires_at)

    @property
    def basis(self) -> RequestBasis:
        return RequestBasis(
            installation_id=self.installation_id,
            scene_id=self.scene_id,
            scene_revision=self.scene_revision,
            dependency_revisions=self.dependency_revisions,
            topology_revision=self.topology_revision,
            policy_revision=self.policy_revision,
            authority_epoch=self.authority_epoch,
            principal_id=self.principal_id,
        )

    @property
    def request_digest(self) -> str:
        """What an idempotency key is bound to. A later preview of the same request has the same digest."""
        # A changed input on an upstream matrix can change the required read locks
        # without changing a command. Bind the preview to those outputs as well.
        return revision_of({
            **self.basis.projection(),
            "steps": [step.projection() for step in self.steps],
            "depends_on": [port.projection() for port in sorted(self.shared)],
        })


# -------------------------------------------------------- receipts and journal


@dataclass(frozen=True)
class ReceiptKey:
    installation_id: str
    principal_id: str
    idempotency_key: str


@dataclass(frozen=True)
class StepRecord:
    step_id: str
    state: StepState
    outcome: Outcome | None = None
    detail: str = ""


@dataclass(frozen=True)
class Receipt:
    run_id: str
    key: ReceiptKey
    request_digest: str
    scene_id: str
    steps: tuple[StepRecord, ...]
    cancel_requested: bool = False

    @property
    def finished(self) -> bool:
        return all(step.state not in ("pending", "attempting") for step in self.steps)


@dataclass(frozen=True)
class Fence:
    """An output whose last send may still apply. Nothing may write it until the fence is released."""

    output: PortRef
    run_id: str
    step_id: str


class SceneJournal(Protocol):
    """Durable receipts. A method returns only once its change would survive a power cut."""

    async def accept(self, key: ReceiptKey, plan: ScenePlan) -> tuple[Receipt, bool]:
        """The receipt and whether it is new. The same key with another basis raises ``idempotency_conflict``."""

    async def begin_attempt(self, run_id: str, step_id: str) -> None:
        """Record the intent to send, before the send. A step can begin once; a second time raises."""

    async def finish_step(
        self, run_id: str, step_id: str, state: StepState, outcome: Outcome | None, detail: str = ""
    ) -> Receipt:
        """Record how a pending or attempting step ended."""

    async def request_cancel(self, run_id: str) -> Receipt: ...

    async def receipt(self, run_id: str) -> Receipt | None: ...

    async def find(self, key: ReceiptKey, basis: RequestBasis | None) -> Receipt | None:
        """The receipt that was accepted under this key. Refused with "idempotency_conflict" if its request had
        another basis; None for the basis equals none."""

    async def is_attempting(self, run_id: str, step_id: str) -> bool:
        """Whether a durable intent exists for this step and it has not finished."""

    async def claim_send(self, run_id: str, step_id: str, request_digest: str) -> bool:
        """Use up the intent of this step: true once, and only for the plan that was accepted.

        False when the step has no open intent, was claimed before, or belongs to a plan with another digest.
        """

    async def recover(self) -> tuple[Receipt, ...]:
        """After a start: turn "attempting" into "unknown" and "pending" into "cancelled". Sends nothing."""

    async def fences(self) -> frozenset[Fence]: ...

    async def release_fence(self, fence: Fence, principal_id: str, reason: str) -> None: ...


# ------------------------------------------------------- sessions and sending

SessionState = Literal["connecting", "ready", "offline", "retired"]
#: "not_sent" needs positive evidence. "acknowledged" is the device's own answer that this very command was carried
#: out, matched to it by the protocol. Everything less is "unknown": a success of the transport alone, such as a closed
#: write or an HTTP status, and an answer that the command was only received or queued.
SendReport = Literal["not_sent", "acknowledged", "refused", "unknown"]


@dataclass(frozen=True)
class SessionStatus:
    device_id: str
    state: SessionState
    #: Changes whenever the session is replaced or bound to another endpoint; None while unverified.
    binding_id: str | None
    observation: DeviceObservation | None
    last_error: str | None = None


class DeviceTransport(Protocol):
    """The connection to one device. Tests use doubles; real adapters come later."""

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def read(self) -> DeviceObservation: ...

    async def send(self, command: Command) -> SendReport: ...


#: The last look before a send: the binding ID that was checked, or None when the send is no longer allowed.
SendPermit = Callable[[], Awaitable[str | None]]


class DeviceSession(Protocol):
    device_id: str

    def status(self) -> SessionStatus: ...

    async def refresh(self) -> SessionStatus:
        """Read the device now and return the new status."""

    async def send(self, command: Command, permit: SendPermit) -> SendReport:
        """Only the command gate calls this. Send once, if ``permit`` still allows it.

        ``permit`` is asked when nothing else uses the device any more, and nothing is awaited between its yes and
        the send. No permit, another binding or a session that is not ready gives "not_sent".
        """


class SessionDirectory(Protocol):
    def session(self, device_id: str) -> DeviceSession | None:
        """The device's session, or None. Never another device's."""


@dataclass(frozen=True)
class SendRequest:
    """One planned step of an accepted run, on its way to the gate."""

    run_id: str
    step: PlannedStep
    plan: ScenePlan


@dataclass(frozen=True)
class SendResult:
    outcome: Outcome
    detail: str = ""


class CurrentState(Protocol):
    """What is true now, read again for every send."""

    def installation_id(self) -> str: ...

    def authority(self) -> Authority: ...

    def principal(self, principal_id: str) -> Principal | None: ...

    def topology_revision(self) -> str: ...

    def policy_revision(self) -> str: ...

    def scene_revision(self, scene_id: str) -> str | None: ...


class CommandGate(Protocol):
    async def send(self, request: SendRequest) -> SendResult:
        """Check everything again, send at most once, read back, and say what is proven."""

    def turn(self, device_id: str) -> AbstractAsyncContextManager[Any]:
        """Held around the attempt of a step, from before it begins. Whoever waits for it has not begun yet.

        One gate may give several turns at a time, and another one a single turn per device.
        """


class SceneExecutor(Protocol):
    async def execute(self, plan: ScenePlan, key: ReceiptKey) -> Receipt:
        """Run the plan and return the finished receipt. A known key returns its receipt and sends nothing."""

    async def cancel(self, run_id: str) -> Receipt:
        """Stop before the next step. A send that has begun is allowed to finish."""


class SceneRunner(Protocol):
    """What a button, schedule or client calls: plan a saved scene now and execute it."""

    async def run(
        self, scene_id: str, key: ReceiptKey, *, pressed_by: str | None = None, expected_digest: str | None = None
    ) -> Receipt: ...
