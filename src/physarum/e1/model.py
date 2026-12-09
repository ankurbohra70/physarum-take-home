from dataclasses import dataclass, field
from enum import StrEnum


class Recipe(StrEnum):
    ADD_COLUMN = "add_column"
    ADD_ENDPOINT = "add_endpoint"


class State(StrEnum):
    WAITING = "WAITING"
    READY = "READY"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    ABANDONED = "ABANDONED"
    SKIPPED = "SKIPPED"


ACTIVE_STATES = frozenset({State.WAITING, State.READY, State.RUNNING})
UNSUCCESSFUL_STATES = frozenset({State.FAILED, State.CANCELLED, State.ABANDONED, State.SKIPPED})


@dataclass(frozen=True)
class Submission:
    recipe: Recipe
    depends_on: tuple[str, ...] = ()
    base_from: str | None = None


@dataclass(frozen=True)
class ClaimedAttempt:
    task_id: str
    attempt_id: str
    claim_token: str = field(repr=False)
    recipe: Recipe
    base_sha: str | None


@dataclass(frozen=True)
class PublishedCommit:
    sha: str
    branch_ref: str
    retained_ref: str

    @classmethod
    def for_attempt(cls, attempt_id: str, sha: str) -> "PublishedCommit":
        return cls(sha, f"refs/heads/attempts/{attempt_id}", f"refs/physarum/verified/{attempt_id}")


@dataclass(frozen=True)
class RunResult:
    started_sha: str | None = None
    published: PublishedCommit | None = None
    checked_sha: str | None = None
    checks_passed: bool | None = None
    error: str | None = None


@dataclass(frozen=True)
class AttemptView:
    id: str
    number: int
    state: State
    base_sha: str | None
    started_sha: str | None
    published_sha: str | None
    branch_ref: str | None
    retained_ref: str | None
    checked_sha: str | None
    checks_passed: bool | None
    reason: str | None
    blocked_by: str | None


@dataclass(frozen=True)
class TaskView:
    id: str
    recipe: Recipe
    state: State
    depends_on: list[str]
    base_from: str | None
    attempts: list[AttemptView]


class InvalidSubmission(ValueError):
    pass


class TaskNotFound(LookupError):
    pass


class Conflict(RuntimeError):
    pass
