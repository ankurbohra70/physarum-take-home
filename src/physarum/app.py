from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from physarum.config import Settings
from physarum.e1.api import task_routes
from physarum.e1.model import Conflict, InvalidSubmission, TaskNotFound
from physarum.e1.service import TaskService
from physarum.e1.store import initialize as initialize_tasks
from physarum.e5.api import approval_routes
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import ActionError
from physarum.e5.service import ApprovalService
from physarum.e5.store import initialize as initialize_approvals
from physarum.p2.api import investigation_routes
from physarum.p2.config import TraceSettings
from physarum.p2.model import InvestigationError
from physarum.p2.store import TraceStore, initialize as initialize_investigation
from physarum.p2.telemetry import API_SERVICE, provider


def create_app(settings: Settings | None = None, approval_settings: ApprovalSettings | None = None,
               trace_settings: TraceSettings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if not settings.owner_tokens:
        raise ValueError("Set PHYSARUM_OWNER_TOKENS before starting the API")
    initialize_tasks(settings.database)
    service = TaskService(settings.database, settings.lease_seconds)
    approval_settings = approval_settings or ApprovalSettings.from_env(settings)
    initialize_approvals(approval_settings.database)
    approvals = ApprovalService(approval_settings)
    trace_settings = trace_settings or TraceSettings.from_env(settings)
    tracing = None
    if trace_settings.gateway_token:
        if trace_settings.gateway_token in settings.owner_tokens.values():
            raise ValueError("Use a separate service token for the P2 gateway")
        initialize_investigation(trace_settings.database)
        traces = TraceStore(trace_settings.database)
        tracing = provider(traces, API_SERVICE)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if tracing is not None:
                tracing.shutdown()

    app = FastAPI(title="Physarum take-home", lifespan=lifespan)

    @app.exception_handler(TaskNotFound)
    @app.exception_handler(Conflict)
    @app.exception_handler(InvalidSubmission)
    async def handle_task_error(_request: Request, exc: Exception) -> JSONResponse:
        status = 404 if isinstance(exc, TaskNotFound) else 409 if isinstance(exc, Conflict) else 422
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.exception_handler(ActionError)
    async def handle_approval_error(_request: Request, exc: ActionError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    @app.exception_handler(InvestigationError)
    async def handle_investigation_error(_request: Request, exc: InvestigationError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    app.include_router(task_routes(service, settings.owner_tokens))
    app.include_router(approval_routes(approvals, settings.owner_tokens))
    if tracing is not None:
        app.include_router(investigation_routes(trace_settings, traces, tracing.get_tracer(__name__),
                                                settings.owner_tokens, service.get))
    return app
