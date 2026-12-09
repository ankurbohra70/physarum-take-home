from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from opentelemetry.trace import Tracer

from physarum.auth import bearer_owner
from physarum.p2.config import TraceSettings
from physarum.p2.investigate import Investigation, summarize
from physarum.p2.model import InvestigationError, RunInput
from physarum.p2.store import TraceStore
from physarum.p2.workflow import FixtureWorkflow


def _milliseconds(text: str) -> int:
    try:
        value = datetime.fromisoformat(text)
        if value.utcoffset() is None:
            raise ValueError
        delta = value - datetime(1970, 1, 1, tzinfo=UTC)
    except (OverflowError, ValueError):
        raise InvestigationError(422, "Time filters require ISO-8601 timestamps with an explicit UTC offset") from None
    # The interval operates on stored millisecond instants. Round fractional bounds up for [start, end).
    milliseconds, remainder = divmod(delta, timedelta(milliseconds=1))
    return milliseconds + bool(remainder)


def investigation_routes(settings: TraceSettings, store: TraceStore, tracer: Tracer, tokens: dict[str, str],
                         verify_task: Callable[[str, str], object]) -> APIRouter:
    router = APIRouter(prefix="/v1/p2/requests", tags=["P2 investigation"])
    get_owner = bearer_owner(tokens)
    workflow = FixtureWorkflow(settings, store, tracer)
    investigation = Investigation(store, tracer)

    @router.post("", status_code=201)
    def run(body: RunInput, owner: Annotated[str, Depends(get_owner)]) -> JSONResponse:
        if body.task_id:
            verify_task(owner, str(body.task_id))
        result = workflow.run(owner, body)
        return JSONResponse(result, status_code=201 if result["execution_status"] == "SUCCEEDED" else 502,
                            headers={"Location": f"/v1/p2/requests/{result['request_id']}"})

    @router.get("")
    def search(owner: Annotated[str, Depends(get_owner)], user_id: str | None = None, session_id: UUID | None = None,
               request_id: UUID | None = None, start: str | None = None, end: str | None = None,
               limit: Annotated[int, Query(ge=1, le=100)] = 50) -> dict:
        if user_id is not None and user_id != owner:
            raise InvestigationError(404, "User history not found")
        if (start is None) != (end is None):
            raise InvestigationError(422, "Supply both the start and end of the time window")
        start_ms = _milliseconds(start) if start is not None else None
        end_ms = _milliseconds(end) if end is not None else None
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise InvestigationError(422, "The end of the time window must follow its start")
        runs = store.search(owner, session_id=str(session_id) if session_id else None,
                            request_id=request_id.hex if request_id else None, start_ms=start_ms, end_ms=end_ms,
                            limit=limit + 1)
        return {"requests": [summarize(row) for row in runs[:limit]], "has_more": len(runs) > limit}

    @router.get("/{request_id}")
    def inspect(request_id: UUID, owner: Annotated[str, Depends(get_owner)]) -> dict:
        return investigation.inspect(owner, request_id.hex)

    @router.post("/{request_id}/replays", status_code=201)
    def replay(request_id: UUID, owner: Annotated[str, Depends(get_owner)]) -> dict:
        return investigation.replay(owner, request_id.hex)

    return router
