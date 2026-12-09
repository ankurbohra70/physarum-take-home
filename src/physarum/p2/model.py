from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


WORKFLOW_VERSION = 1
ARTIFACT_VERSION = 1
STEP_ORDER = ("tool", "memory", "model", "response")
Day = Literal["Monday", "Friday"]


class FixtureRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID | None = None
    task_id: UUID | None = None
    capture: Literal["metadata", "synthetic"] = "metadata"
    retry_model_once: Annotated[bool, Field(strict=True)] = False


class ToolInput(FixtureRecord):
    tool: Literal["resolve_fixture_date"] = "resolve_fixture_date"
    version: Literal[1] = 1


class ToolOutput(FixtureRecord):
    day: Literal["2026-12-08"] = "2026-12-08"


class MemoryInput(FixtureRecord):
    day: Literal["2026-12-08"]


class SourceSnapshot(FixtureRecord):
    snapshot_id: Literal["launch-plan-v1", "launch-plan-v2"]
    revision: Literal[1, 2]
    launch_day: Day


class MemoryOutput(FixtureRecord):
    selected: SourceSnapshot
    current: SourceSnapshot


class ModelInput(FixtureRecord):
    snapshot: SourceSnapshot
    model: Literal["fixture-summarizer"] = "fixture-summarizer"
    version: Literal["1"] = "1"
    prompt_version: Literal["launch-summary-v1"] = "launch-summary-v1"
    temperature: Literal[0] = 0


class ModelOutput(FixtureRecord):
    provider_call_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    launch_day: Day
    input_tokens: Annotated[int, Field(ge=0, le=4096)]
    output_tokens: Annotated[int, Field(ge=0, le=4096)]
    estimated_cost_microusd: Annotated[int, Field(ge=0, le=100000)]
    usage_source: Literal["simulated"] = "simulated"
    pricing_version: Literal["fixture-v1"] = "fixture-v1"


class ResponseOutput(FixtureRecord):
    answer: Annotated[str, Field(max_length=120)]


class ToolStep(FixtureRecord):
    kind: Literal["tool"] = "tool"
    input: ToolInput
    output: ToolOutput


class MemoryStep(FixtureRecord):
    kind: Literal["memory"] = "memory"
    input: MemoryInput
    output: MemoryOutput


class ModelStep(FixtureRecord):
    kind: Literal["model"] = "model"
    input: ModelInput
    output: ModelOutput


class ResponseStep(FixtureRecord):
    kind: Literal["response"] = "response"
    input: ModelOutput
    output: ResponseOutput


Step = ToolStep | MemoryStep | ModelStep | ResponseStep
STEP_SCHEMA: TypeAdapter[Step] = TypeAdapter(Annotated[Step, Field(discriminator="kind")])


def assemble(model_output: ModelOutput) -> ResponseOutput:
    return ResponseOutput(answer=f"We agreed to launch on {model_output.launch_day}.")


def assess(memory: MemoryOutput, model_input: ModelInput, model_output: ModelOutput) -> dict[str, str | int]:
    stale = (model_input.snapshot == memory.selected and memory.selected.revision < memory.current.revision
             and model_output.launch_day == memory.selected.launch_day != memory.current.launch_day)
    return {
        "finding": "stale_memory_used_by_model" if stale else "stale_memory_cause_unconfirmed",
        "selected_snapshot": memory.selected.snapshot_id, "selected_revision": memory.selected.revision,
        "reference_snapshot": memory.current.snapshot_id, "reference_revision": memory.current.revision,
        "correctness": ("matches_fixture_reference" if model_output.launch_day == memory.current.launch_day
                        else "differs_from_fixture_reference"),
    }


class InvestigationError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
