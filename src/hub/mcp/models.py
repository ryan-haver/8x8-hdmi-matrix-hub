"""What the tools take and return. The fields are those of ``docs/api/MULTI_MATRIX_API_V1.md``.

Models of answers name what is passed on. Everything else, such as the address of a matrix, stays out.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Id = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
RunId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", description="The run_id that run_scene returned")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", description="The digest of the preview that the user agreed to")]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", description="The revision that came with the scene you read")]
Key = Annotated[str, Field(min_length=1, max_length=200)]


class Strict(BaseModel):
    """A field that is not known is refused, so a spelling mistake never gets lost."""

    model_config = ConfigDict(extra="forbid")


class PortRef(Strict):
    device_id: Id
    port_id: Id


class ShowSource(Strict):
    """Bring the picture of a source to a screen. The hub finds the way through the matrices."""

    kind: Literal["show_source"]
    source: PortRef = Field(description="The output port of the source device")
    destination: PortRef = Field(description="The input port of the screen")
    via: list[Id] = Field(default=[], max_length=256,
                          description="connection_id of cables on the way. Only needed when more than one path exists")


class Route(Strict):
    """Show one input of a matrix on one output of the same matrix."""

    kind: Literal["route"]
    device_id: Id
    source_port_id: Id = Field(description="An input port of the matrix")
    destination_port_id: Id = Field(description="An output port of the matrix")


class SetLayout(Strict):
    """Show one input or all inputs of a multiviewer."""

    kind: Literal["set_layout"]
    device_id: Id
    output_port_id: Id
    mode: Literal["single", "quad"]
    input_port_id: Id | None = Field(default=None, description="The input for single, null for quad")


class Wait(Strict):
    kind: Literal["wait"]
    milliseconds: int = Field(ge=0, lt=2**53)


class RunScene(Strict):
    """Do the steps of another scene here."""

    kind: Literal["run_scene"]
    scene_id: Id


Step = Annotated[ShowSource | Route | SetLayout | Wait | RunScene, Field(discriminator="kind")]


class Scene(Strict):
    scene_id: Id = Field(description="Lower-case letters, digits, - and _. It never changes; the name may")
    name: str = Field(min_length=1, max_length=80)
    scope: Literal["local", "global"] = Field(description="local for exactly one matrix, otherwise global")
    device_ids: list[Id] = Field(max_length=256, description="Every matrix that the scene may change, also those on the way")
    steps: list[Step] = Field(min_length=1, max_length=128)


# ---------------------------------------------------------------- answers


class HubStatus(BaseModel):
    enabled: bool
    running: bool
    api_key_configured: bool = Field(description="Whether this server sends an API key. Not whether the hub knows the key")
    message: str


class BlockedOutput(BaseModel):
    """The last command to this output may still arrive. Only a person can release it, in the hub, after making sure that
    it cannot arrive any more, for example by switching the matrix off and on. What the screen shows is no proof."""

    port_id: str
    run_id: str
    step_id: str


class MatrixState(BaseModel):
    device_id: str
    state: str = Field(description="not_connected, connecting, ready or offline")
    problem: str | None
    observed_at: str | None = Field(description="When the hub last read the matrix. null: never since it started")
    blocked_outputs: list[BlockedOutput]


class NamedMatrix(MatrixState):
    name: str


class Matrices(BaseModel):
    matrices: list[NamedMatrix]


class NamedPort(BaseModel):
    port_id: str
    name: str


class Output(NamedPort):
    shows: NamedPort | None = Field(description="The input that this output showed at observed_at. null: unknown")


class Matrix(NamedMatrix):
    up_to_date: bool = Field(description="false: the matrix is not ready, so the outputs may show something else by now")
    inputs: list[NamedPort]
    outputs: list[Output]


class SetupPort(NamedPort):
    direction: str
    number: int


class SetupDevice(BaseModel):
    device_id: str
    name: str
    model_id: str
    controlled: bool = Field(description="true: a matrix the hub connects to. false: a source, a screen or a splitter")
    ports: list[SetupPort]


class Cable(BaseModel):
    connection_id: str
    start: PortRef = Field(alias="from")
    end: PortRef = Field(alias="to")


class Rules(BaseModel):
    private_sources: list[PortRef] = Field(description="Their picture never reaches a capture input")
    capture_inputs: list[PortRef]
    protected_inputs: list[PortRef] = Field(description="No scene changes the picture here")


class Setup(BaseModel):
    time_zone: str
    devices: list[SetupDevice]
    cables: list[Cable]
    rules: Rules


class SavedScene(BaseModel):
    revision: str = Field(description="Send it back with update_scene or delete_scene")
    scene: Scene


class SceneSummary(BaseModel):
    scene_id: str
    name: str
    scope: str
    device_ids: list[str]
    step_count: int
    revision: str


class Scenes(BaseModel):
    scenes: list[SceneSummary]


class DeletedScene(BaseModel):
    deleted: Literal[True] = True
    scene_id: str


class PlannedStep(BaseModel):
    step_id: str
    command: dict[str, Any] | None = Field(description="null for a pause")
    wait_ms: int
    after: list[str] = Field(description="Steps that must be confirmed first")


class Preview(BaseModel):
    digest: str = Field(description="Send it to run_scene or press_button as preview_digest")
    expires_at: str
    steps: list[PlannedStep]
    changes: list[PortRef] = Field(description="Outputs that the scene sets")
    depends_on: list[PortRef] = Field(description="Other outputs that the pictures rely on")
    matrices: list[MatrixState] = Field(description="The state of every matrix that takes part")
    idempotency_key: str = Field(description="A new key for one run of this preview. Send it to run_scene")
    message: str


class RunStep(BaseModel):
    step_id: str
    state: str = Field(description="pending, attempting, confirmed, failed, skipped, cancelled or unknown")
    outcome: str | None
    detail: str


class Run(BaseModel):
    run_id: str
    scene_id: str
    finished: bool
    cancel_requested: bool
    steps: list[RunStep]
    result: Literal["running", "done", "not_done"] = Field(description="done only when every step is confirmed")
    message: str


class StartedRun(Run):
    idempotency_key: str = Field(description="Send the same key again only to repeat this same request")


class AskedRun(BaseModel):
    scene_id: str | None = Field(description="null for a button press")
    trigger_id: str | None = Field(description="null for run_scene")
    key: str = Field(description="The idempotency_key of run_scene or the event_id of press_button")
    run_id: str | None = Field(description="null: the hub did not tell it. Then it is unknown whether a run began")
    asked_at: str


class AskedRuns(BaseModel):
    runs: list[AskedRun]


class Trigger(BaseModel):
    trigger_id: str
    name: str
    scene_id: str
    enabled: bool
    when: dict[str, Any] = Field(description="Days count from 0 for Monday. Times are in the time zone of the setup")
    next_run_at: str | None = Field(description="null for a button, an event, or when nothing is due")


class Triggers(BaseModel):
    triggers: list[Trigger]


class Occurrence(BaseModel):
    scene_id: str
    state: str = Field(description="claimed: it began and its end is not known yet. finished, refused, missed or interrupted")
    recorded_at: str
    event_id: str | None
    due_at: str | None
    outcome: str | None
    detail: str
    run: Run | None = Field(description="How the steps ended. null while the run goes on, when nothing ran, "
                                             "or when the run belongs to another client: then its result is unknown here")


class History(BaseModel):
    occurrences: list[Occurrence] = Field(description="Newest first")
