import hashlib
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Literal
from unicodedata import category

from pydantic import BaseModel, ConfigDict, Field, field_validator


Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
ResourceId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class Refund(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["refund.v1"]
    charge_id: ResourceId
    account_id: ResourceId
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    amount_minor: Annotated[int, Field(strict=True, gt=0, le=1_000_000_000)]


class WorkflowPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["apply_ci_patch.v1"]
    repository_id: Literal["ci-demo"]
    target_ref: Literal["refs/heads/main"]
    base_sha: Sha
    patch: Annotated[str, Field(min_length=1, max_length=32768)]

    @field_validator("patch")
    @classmethod
    def require_reviewable_text(cls, patch: str) -> str:
        if any(line == "GIT binary patch" or line.startswith("Binary files ") for line in patch.splitlines()):
            raise ValueError("CI proposals must use a readable text diff")
        if "\r" in patch.replace("\r\n", "") or any(
            char not in "\t\r\n" and category(char) in {"Cc", "Cf", "Cs"} for char in patch
        ):
            raise ValueError("CI proposals must omit hidden formatting and control characters")
        return patch


Payload = Annotated[Refund | WorkflowPatch, Field(discriminator="kind")]


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_ref: Annotated[str | None, Field(max_length=128)] = None
    payload: Payload

    @property
    def scope(self) -> str:
        if isinstance(self.payload, Refund):
            return f"refund:{self.payload.account_id}"
        return f"ci:{self.payload.repository_id}"

    def canonical(self, requester: str) -> str:
        return json.dumps({"version": 1, "requester": requester, "proposal": self.model_dump(mode="json")},
                          sort_keys=True, separators=(",", ":"))


def digest_for(action_id: str, canonical: str) -> str:
    return hashlib.sha256(f"{action_id}\n{canonical}".encode("utf-8")).hexdigest()


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Literal["approve", "deny"]
    review_digest: Digest


class State(StrEnum):
    PENDING = "PENDING"
    READY = "READY"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    DENIED = "DENIED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class ActionView(BaseModel):
    id: str
    requester: str
    scope: str
    state: State
    proposal: Proposal | None
    review_digest: str
    expires_at: float
    reviewer: str | None
    decision: str | None
    decided_at: float | None
    authorized_at: float | None
    attempts: int
    prepared_sha: str | None
    receipt: dict[str, str | int] | None
    reason: str | None


@dataclass(frozen=True)
class Claim:
    action_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Work:
    payload: Refund | WorkflowPatch
    digest: str
    prepared_sha: str | None


class ActionError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DefinitiveFailure(RuntimeError):
    pass


class OutcomeUnknown(RuntimeError):
    pass


class ReviewRequired(RuntimeError):
    pass
