from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from hmac import compare_digest
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from opentelemetry.trace import Span, SpanKind, Status, StatusCode, format_trace_id, get_current_span

from physarum.config import Settings
from physarum.p2.config import TraceSettings
from physarum.p2.model import MemoryInput, MemoryOutput, ModelInput, ModelOutput, SourceSnapshot, ToolInput, ToolOutput
from physarum.p2.store import TraceStore, initialize
from physarum.p2.telemetry import GATEWAY_SERVICE, PROPAGATOR, SPAN_OPTIONS, mark_error, provider


def create_gateway(settings: TraceSettings | None = None) -> FastAPI:
    settings = settings or TraceSettings.from_env(Settings.from_env())
    if not settings.gateway_token:
        raise ValueError("Configure PHYSARUM_P2_GATEWAY_TOKEN before starting the P2 gateway")
    initialize(settings.database)
    store = TraceStore(settings.database)
    tracing = provider(store, GATEWAY_SERVICE)
    tracer = tracing.get_tracer(__name__)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            tracing.shutdown()

    app = FastAPI(title="P2 local fixture gateway", lifespan=lifespan)

    @contextmanager
    def incoming(request: Request, operation: str) -> Iterator[tuple[Span, int]]:
        authorization = request.headers.get("authorization", "")
        if not authorization.isascii() or not compare_digest(authorization, f"Bearer {settings.gateway_token}"):
            raise HTTPException(401, "Invalid gateway credentials")
        parent = PROPAGATOR.extract(carrier=request.headers)
        parent_span = get_current_span(parent).get_span_context()
        request_id = request.headers.get("x-physarum-request-id", "")
        call_id = request.headers.get("x-physarum-call-id", "")
        attempt = request.headers.get("x-physarum-attempt", "")
        if not parent_span.is_valid or len(call_id) != 32 or any(c not in "0123456789abcdef" for c in call_id) or attempt not in {"1", "2"}:
            raise HTTPException(400, "Missing or invalid gateway trace context")
        run = store.gateway_run(request_id, format_trace_id(parent_span.trace_id))
        if run is None:
            raise HTTPException(400, "Trace context does not match an active request")
        attributes = {"request.id": request_id, "session.id": run["session_id"], "call.id": call_id, "call.attempt": int(attempt)}
        if run["task_id"]:
            attributes["task.id"] = run["task_id"]
        with tracer.start_as_current_span(f"gateway.{operation}", context=parent, kind=SpanKind.SERVER,
                                          attributes=attributes, **SPAN_OPTIONS) as span:
            try:
                yield span, int(attempt)
            except HTTPException as exc:
                span.set_attribute("http.response.status_code", exc.status_code)
                mark_error(span, "fixture_transient_error" if exc.status_code == 503 else "gateway_error")
                raise
            else:
                span.set_attribute("http.response.status_code", 200)
                span.set_status(Status(StatusCode.OK))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ready"}

    @app.post("/internal/p2/tool")
    def tool(payload: ToolInput, request: Request) -> ToolOutput:
        with incoming(request, "tool") as (span, _attempt):
            span.set_attributes({"tool.name": payload.tool, "tool.version": payload.version, "tool.outcome": "resolved"})
            return ToolOutput()

    @app.post("/internal/p2/memory")
    def memory(_payload: MemoryInput, request: Request) -> MemoryOutput:
        with incoming(request, "memory") as (span, _attempt):
            selected = SourceSnapshot(snapshot_id="launch-plan-v1", revision=1, launch_day="Friday")
            current = SourceSnapshot(snapshot_id="launch-plan-v2", revision=2, launch_day="Monday")
            span.set_attributes({"memory.snapshot.id": selected.snapshot_id, "memory.snapshot.version": selected.revision,
                                 "memory.reference.id": current.snapshot_id, "memory.reference.version": current.revision})
            return MemoryOutput(selected=selected, current=current)

    @app.post("/internal/p2/model")
    def model(payload: ModelInput, request: Request) -> ModelOutput:
        with incoming(request, "model") as (span, attempt):
            span.set_attributes({"model.name": payload.model, "model.version": payload.version,
                                 "model.temperature": payload.temperature, "model.prompt.version": payload.prompt_version,
                                 "memory.snapshot.id": payload.snapshot.snapshot_id,
                                 "memory.snapshot.version": payload.snapshot.revision})
            if attempt == 1 and request.headers.get("x-physarum-fixture-retry") == "1":
                raise HTTPException(503, "Simulated transient model error")
            input_tokens, output_tokens = 24, 8
            result = ModelOutput(provider_call_id=uuid4().hex, launch_day=payload.snapshot.launch_day,
                                 input_tokens=input_tokens, output_tokens=output_tokens,
                                 estimated_cost_microusd=input_tokens + 2 * output_tokens)
            span.set_attributes({"model.provider_call.id": result.provider_call_id, "model.tokens.input": result.input_tokens,
                                 "model.tokens.output": result.output_tokens, "model.cost.estimated_microusd": result.estimated_cost_microusd,
                                 "model.usage.source": result.usage_source, "model.pricing.version": result.pricing_version})
            return result

    return app
