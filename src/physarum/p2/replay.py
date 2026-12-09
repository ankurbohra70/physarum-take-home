"""Deterministic playback of synthetic records. This module has no client or effect adapter."""

from dataclasses import dataclass

from pydantic import ValidationError

from physarum.p2.model import (
    ARTIFACT_VERSION, STEP_ORDER, STEP_SCHEMA, WORKFLOW_VERSION, InvestigationError, MemoryStep, ModelStep,
    ResponseStep, ToolStep, assemble, assess,
)
from physarum.p2.store import Artifact


@dataclass(frozen=True)
class Playback:
    answer: str
    reproduced: bool
    assessment: dict[str, str | int]


Recording = tuple[MemoryStep, ModelStep, ResponseStep]


def validate_recording(request_id: str, workflow_version: int, artifacts: list[Artifact]) -> Recording:
    if workflow_version != WORKFLOW_VERSION:
        raise InvestigationError(409, "Unsupported recorded workflow version")
    if tuple(artifact.kind for artifact in artifacts) != STEP_ORDER:
        raise InvestigationError(409, "Replay requires the complete supported read-only step sequence")
    steps = []
    for ordinal, artifact in enumerate(artifacts):
        if artifact.version != ARTIFACT_VERSION:
            raise InvestigationError(409, "Unsupported artifact schema version")
        if artifact.request_id != request_id or artifact.ordinal != ordinal or artifact.digest != artifact.expected_digest():
            raise InvestigationError(409, "Recorded artifact failed integrity validation")
        try:
            step = STEP_SCHEMA.validate_json(artifact.payload)
        except ValidationError:
            raise InvestigationError(409, "Recorded artifact does not match its schema") from None
        if step.kind != artifact.kind:
            raise InvestigationError(409, "Artifact operation differs from the recorded step")
        steps.append(step)

    tool, memory, model, response = steps
    if not (isinstance(tool, ToolStep) and isinstance(memory, MemoryStep)
            and isinstance(model, ModelStep) and isinstance(response, ResponseStep)):
        raise InvestigationError(409, "Unsupported recorded step")
    if (tool.output.day != memory.input.day or memory.output.selected != model.input.snapshot
            or model.output != response.input):
        raise InvestigationError(409, "Recorded inputs do not match the preceding step outputs")
    return memory, model, response


def play(recording: Recording) -> Playback:
    memory, model, response = recording
    rebuilt = assemble(model.output)
    return Playback(rebuilt.answer, rebuilt == response.output, assess(memory.output, model.input, model.output))
