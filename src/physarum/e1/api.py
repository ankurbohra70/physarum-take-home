from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field

from physarum.auth import bearer_owner
from physarum.e1.model import Recipe, Submission, TaskView
from physarum.e1.service import TaskService


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recipe: Recipe
    depends_on: list[UUID] = Field(default_factory=list)
    base_from: UUID | None = None


class AttemptTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_id: UUID


def task_routes(service: TaskService, owner_tokens: dict[str, str]) -> APIRouter:
    router = APIRouter(prefix="/v1/tasks", tags=["E1 tasks"])
    get_owner = bearer_owner(owner_tokens)

    @router.post("", status_code=201, responses={200: {"model": TaskView, "description": "Idempotent replay"}})
    def submit(
        body: TaskInput, response: Response, owner: Annotated[str, Depends(get_owner)],
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    ) -> TaskView:
        submission = Submission(body.recipe, tuple(map(str, body.depends_on)),
                                str(body.base_from) if body.base_from else None)
        task, created = service.submit(owner, key, submission)
        if not created:
            response.status_code = 200
        response.headers["Location"] = f"/v1/tasks/{task.id}"
        return task

    @router.get("/{task_id}")
    def get(task_id: UUID, owner: Annotated[str, Depends(get_owner)]) -> TaskView:
        return service.get(owner, str(task_id))

    @router.post("/{task_id}/cancel")
    def cancel(task_id: UUID, body: AttemptTarget, owner: Annotated[str, Depends(get_owner)]) -> TaskView:
        return service.cancel(owner, str(task_id), str(body.attempt_id))

    @router.post("/{task_id}/retry", status_code=201)
    def retry(task_id: UUID, body: AttemptTarget, owner: Annotated[str, Depends(get_owner)]) -> TaskView:
        return service.retry(owner, str(task_id), str(body.attempt_id))

    return router
