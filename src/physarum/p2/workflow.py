from typing import TypeVar
from uuid import uuid4

import httpx
from opentelemetry.context import Context
from opentelemetry.trace import SpanKind, Status, StatusCode, Tracer, format_span_id
from pydantic import ValidationError

from physarum.p2.config import TraceSettings
from physarum.p2.model import (
    FixtureRecord, MemoryInput, MemoryOutput, MemoryStep, ModelInput, ModelOutput, ModelStep, ResponseStep,
    RunInput, ToolInput, ToolOutput, ToolStep, assemble, assess,
)
from physarum.p2.store import Artifact, Run, TraceStore
from physarum.p2.telemetry import PROPAGATOR, SPAN_OPTIONS, correlations, mark_error, run_for


ResponseType = TypeVar("ResponseType", bound=FixtureRecord)


class GatewayFailure(RuntimeError):
    pass


class FixtureWorkflow:
    def __init__(self, settings: TraceSettings, store: TraceStore, tracer: Tracer) -> None:
        self.settings = settings
        self.store = store
        self.tracer = tracer

    def run(self, owner: str, request: RunInput) -> dict:
        with self.tracer.start_as_current_span("request.run", context=Context(), kind=SpanKind.SERVER,
                                               **SPAN_OPTIONS) as root:
            run = run_for(root, owner=owner, session=str(request.session_id or uuid4()),
                          task=str(request.task_id) if request.task_id else None, capture=request.capture)
            root.set_attributes(correlations(run))
            self.store.begin(run)
            result = {"request_id": run.id, "session_id": run.session_id, "trace_id": run.trace_id}
            expected: list[dict[str, str]] = []
            references = [uuid4().hex if run.capture == "synthetic" else None for _ in range(4)]
            try:
                with httpx.Client(base_url=self.settings.gateway_url, timeout=self.settings.timeout_seconds,
                                  trust_env=False, follow_redirects=False) as client:
                    tool_input = ToolInput()
                    tool = self._call(client, run, expected, "tool", tool_input, ToolOutput, references[0])
                    memory_input = MemoryInput(day=tool.day)
                    memory = self._call(client, run, expected, "memory", memory_input, MemoryOutput, references[1])
                    model_input = ModelInput(snapshot=memory.selected)
                    model = self._call(client, run, expected, "model", model_input, ModelOutput, references[2],
                                       retry_fixture=request.retry_model_once)
                with self.tracer.start_as_current_span("response.assemble", attributes=correlations(run),
                                                       **SPAN_OPTIONS) as span:
                    expected.append({"span_id": format_span_id(span.get_span_context().span_id), "name": "response.assemble"})
                    if references[3]:
                        span.set_attribute("artifact.id", references[3])
                    answer = assemble(model)
                    span.set_status(Status(StatusCode.OK))
            except GatewayFailure as exc:
                mark_error(root, str(exc))
                self.store.finish(run.id, expected, status="FAILED", error=str(exc))
                return {**result, "execution_status": "FAILED", "error": str(exc)}

            assessment = assess(memory, model_input, model)
            steps = (ToolStep(input=tool_input, output=tool), MemoryStep(input=memory_input, output=memory),
                     ModelStep(input=model_input, output=model), ResponseStep(input=model, output=answer))
            artifacts = [Artifact.from_step(ref, run.id, index, step)
                         for index, (ref, step) in enumerate(zip(references, steps, strict=True)) if ref is not None]
            self.store.finish(run.id, expected, status="SUCCEEDED", assessment=assessment, artifacts=artifacts)
            root.set_status(Status(StatusCode.OK))
            return {**result, "execution_status": "SUCCEEDED", "answer": answer.answer}

    def _call(self, client: httpx.Client, run: Run, expected: list[dict[str, str]], name: str, payload: FixtureRecord,
              response_type: type[ResponseType], artifact_ref: str | None, *, retry_fixture: bool = False) -> ResponseType:
        call_id = uuid4().hex
        span_name = f"client.{name}"
        for attempt in (1, 2):
            attributes = {**correlations(run), "call.id": call_id, "call.attempt": attempt}
            with self.tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT, attributes=attributes,
                                                   **SPAN_OPTIONS) as span:
                expected.append({"span_id": format_span_id(span.get_span_context().span_id), "name": span_name,
                                 "server_name": f"gateway.{name}"})
                headers = {"authorization": f"Bearer {self.settings.gateway_token}", "x-physarum-request-id": run.id,
                           "x-physarum-call-id": call_id, "x-physarum-attempt": str(attempt)}
                if retry_fixture:
                    headers["x-physarum-fixture-retry"] = "1"
                PROPAGATOR.inject(headers)
                try:
                    response = client.post(f"/internal/p2/{name}", headers=headers, json=payload.model_dump(mode="json"))
                except httpx.TransportError:
                    mark_error(span, "gateway_transport_error")
                    continue
                span.set_attribute("http.response.status_code", response.status_code)
                if response.status_code == 200:
                    try:
                        result = response_type.model_validate_json(response.content)
                    except ValidationError:
                        mark_error(span, "invalid_gateway_response")
                        raise GatewayFailure("invalid_gateway_response") from None
                    if artifact_ref:
                        span.set_attribute("artifact.id", artifact_ref)
                    span.set_status(Status(StatusCode.OK))
                    return result
                if response.status_code == 503:
                    mark_error(span, "gateway_unavailable")
                    continue
                mark_error(span, "gateway_rejected_request")
                raise GatewayFailure("gateway_rejected_request")
        raise GatewayFailure("gateway_retries_exhausted")
