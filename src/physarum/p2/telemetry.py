import json
import logging
from collections.abc import Sequence
from time import time_ns
from uuid import uuid4

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Span, Status, StatusCode, format_span_id, format_trace_id
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from physarum.p2.store import Run, TraceStore


API_SERVICE = "physarum.p2.api"
GATEWAY_SERVICE = "physarum.p2.gateway"
PROPAGATOR = TraceContextTextMapPropagator()
SPAN_OPTIONS = {"record_exception": False, "set_status_on_exception": False}
ATTRIBUTES = frozenset({
    "request.id", "session.id", "task.id", "artifact.id", "call.id", "call.attempt", "error.type",
    "http.response.status_code", "tool.name", "tool.version", "tool.outcome", "memory.snapshot.id",
    "memory.snapshot.version", "memory.reference.id", "memory.reference.version", "model.name", "model.version",
    "model.temperature", "model.prompt.version", "model.provider_call.id", "model.tokens.input", "model.tokens.output",
    "model.cost.estimated_microusd", "model.usage.source", "model.pricing.version",
})
logger = logging.getLogger(__name__)


class SQLiteSpanExporter(SpanExporter):
    def __init__(self, store: TraceStore) -> None:
        self.store = store

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        failed = False
        for span in spans:
            context = span.context
            attributes = {
                key: value for key, value in (span.attributes or {}).items()
                if key in ATTRIBUTES and (isinstance(value, int) or isinstance(value, str) and len(value) <= 128)
            }
            if context is None or "request.id" not in attributes:
                continue
            parent_id = format_span_id(span.parent.span_id) if span.parent and span.parent.is_valid else None
            links = [{"trace_id": format_trace_id(link.context.trace_id), "span_id": format_span_id(link.context.span_id)}
                     for link in span.links or ()]
            try:
                self.store.export_span((
                    format_trace_id(context.trace_id), format_span_id(context.span_id), parent_id,
                    attributes["request.id"], span.resource.attributes["service.name"], span.name, span.kind.name,
                    span.start_time, span.end_time, span.status.status_code.name, json.dumps(attributes), json.dumps(links),
                ))
            except Exception:
                # Keep serving the request. Inspection will show the missing span instead of inventing it.
                logger.warning("A P2 span could not be exported")
                failed = True
        return SpanExportResult.FAILURE if failed else SpanExportResult.SUCCESS


def provider(store: TraceStore, service: str) -> TracerProvider:
    result = TracerProvider(resource=Resource.create({"service.name": service}), shutdown_on_exit=False)
    result.add_span_processor(SimpleSpanProcessor(SQLiteSpanExporter(store)))
    return result


def mark_error(span: Span, code: str) -> None:
    span.set_attribute("error.type", code)
    span.set_status(Status(StatusCode.ERROR))


def run_for(span: Span, *, owner: str, session: str, task: str | None, capture: str,
            original_id: str | None = None) -> Run:
    context = span.get_span_context()
    return Run(uuid4().hex, owner, session, task, format_trace_id(context.trace_id), format_span_id(context.span_id),
               time_ns() // 1_000_000, capture, original_id)


def correlations(run: Run) -> dict[str, str]:
    attributes = {"request.id": run.id, "session.id": run.session_id}
    if run.task_id:
        attributes["task.id"] = run.task_id
    return attributes
