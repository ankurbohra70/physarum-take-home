from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response

from physarum.auth import bearer_owner
from physarum.e5.model import ActionView, Decision, Proposal
from physarum.e5.service import ApprovalService


def approval_routes(service: ApprovalService, owner_tokens: dict[str, str]) -> APIRouter:
    router = APIRouter(prefix="/v1/approval-actions", tags=["E5 approvals"])
    get_owner = bearer_owner(owner_tokens)

    @router.post("", status_code=201, responses={200: {"model": ActionView, "description": "Idempotent replay"}})
    def create(body: Proposal, response: Response, owner: Annotated[str, Depends(get_owner)],
               key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]) -> ActionView:
        action, created = service.create(owner, key, body)
        if not created:
            response.status_code = 200
        response.headers["Location"] = f"/v1/approval-actions/{action.id}"
        return action

    @router.get("/{action_id}")
    def get(action_id: UUID, owner: Annotated[str, Depends(get_owner)]) -> ActionView:
        return service.get(owner, str(action_id))

    @router.post("/{action_id}/decision")
    def decide(action_id: UUID, body: Decision, owner: Annotated[str, Depends(get_owner)]) -> ActionView:
        return service.decide(owner, str(action_id), body)

    @router.post("/{action_id}/cancel")
    def cancel(action_id: UUID, owner: Annotated[str, Depends(get_owner)]) -> ActionView:
        return service.cancel(owner, str(action_id))

    return router
