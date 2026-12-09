import json
import sqlite3
from datetime import UTC, datetime

from opentelemetry.context import Context
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags, Tracer

from physarum.p2.model import STEP_ORDER, InvestigationError
from physarum.p2.replay import Recording, play, validate_recording
from physarum.p2.store import Artifact, TraceStore
from physarum.p2.telemetry import API_SERVICE, GATEWAY_SERVICE, SPAN_OPTIONS, correlations, run_for


def summarize(run: sqlite3.Row) -> dict:
    return {
        "request_id": run["id"], "user_id": run["owner"], "session_id": run["session_id"], "task_id": run["task_id"],
        "trace_id": run["trace_id"], "root_span_id": run["root_span_id"], "kind": run["kind"],
        "original_request_id": run["original_id"], "execution_status": run["status"], "capture": run["capture"],
        "started_at": datetime.fromtimestamp(run["started_ms"] / 1000, UTC).isoformat(timespec="milliseconds"),
    }


class Investigation:
    def __init__(self, store: TraceStore, tracer: Tracer) -> None:
        self.store = store
        self.tracer = tracer

    def inspect(self, owner: str, request_id: str) -> dict:
        run, exported, artifacts = self.store.load(owner, request_id)
        if run is None:
            raise InvestigationError(404, "Request not found")
        spans = [dict(row) for row in exported]
        for span in spans:
            span["attributes"] = json.loads(span["attributes"])
            span["links"] = json.loads(span["links"])
            span["duration_ms"] = (span["ended_ns"] - span["started_ns"]) / 1_000_000
        missing = self._missing(run, spans)
        recorded_steps = {(artifact.ordinal, artifact.kind) for artifact in artifacts}
        missing_artifacts = ([step for ordinal, step in enumerate(STEP_ORDER) if (ordinal, step) not in recorded_steps]
                             if run["capture"] == "synthetic" else [])
        reason = None
        try:
            self._recording(run, artifacts)
        except InvestigationError as exc:
            reason = str(exc)
        return {
            **summarize(run), "trace_status": "partial" if missing or run["status"] == "RUNNING" else "complete",
            "missing_evidence": missing, "spans": spans, "error": run["error"],
            "assessment": json.loads(run["assessment"]) if run["assessment"] is not None else None,
            "artifacts": [{"id": a.id, "kind": a.kind, "schema_version": a.version} for a in artifacts],
            "missing_artifacts": missing_artifacts,
            "replay_eligibility": {"eligible": reason is None, "reason": reason},
        }

    @staticmethod
    def _missing(run: sqlite3.Row, spans: list[dict]) -> list[dict[str, str]]:
        known = {span["span_id"]: span for span in spans}
        missing = []
        root = known.get(run["root_span_id"])
        if root is None or root["parent_span_id"] is not None or root["service"] != API_SERVICE or root["kind"] != "SERVER":
            missing.append({"name": "root", "span_id": run["root_span_id"]})
        for expected in json.loads(run["expected"]):
            span_id = expected["span_id"]
            observed = known.get(span_id)
            expected_kind = "CLIENT" if "server_name" in expected else "INTERNAL"
            if (observed is None or observed["name"] != expected["name"] or observed["kind"] != expected_kind
                    or observed["service"] != API_SERVICE or observed["parent_span_id"] != run["root_span_id"]):
                missing.append({"name": expected["name"], "span_id": span_id})
            if "server_name" in expected and not any(
                span["parent_span_id"] == span_id and span["kind"] == "SERVER"
                and span["name"] == expected["server_name"] and span["service"] == GATEWAY_SERVICE for span in spans
            ):
                missing.append({"name": expected["server_name"], "parent_span_id": span_id})
        known_missing = {item["span_id"] for item in missing if "span_id" in item}
        for parent in sorted({span["parent_span_id"] for span in spans if span["parent_span_id"] is not None}):
            if parent not in known and parent not in known_missing:
                missing.append({"name": "parent", "span_id": parent})
        return missing

    @staticmethod
    def _recording(original: sqlite3.Row, artifacts: list[Artifact]) -> Recording:
        if original["kind"] != "live" or original["capture"] != "synthetic" or original["status"] != "SUCCEEDED":
            raise InvestigationError(409, "Replay requires a completed original request with synthetic capture")
        return validate_recording(original["id"], original["workflow_version"], artifacts)

    def replay(self, owner: str, request_id: str) -> dict:
        original, _spans, artifacts = self.store.load(owner, request_id)
        if original is None:
            raise InvestigationError(404, "Request not found")
        recording = self._recording(original, artifacts)
        link = Link(SpanContext(trace_id=int(original["trace_id"], 16), span_id=int(original["root_span_id"], 16),
                                is_remote=True, trace_flags=TraceFlags(TraceFlags.SAMPLED)))
        with self.tracer.start_as_current_span("request.replay", context=Context(), links=[link], kind=SpanKind.SERVER,
                                               **SPAN_OPTIONS) as span:
            outcome = play(recording)
            run = run_for(span, owner=owner, session=original["session_id"], task=original["task_id"], capture="metadata",
                          original_id=request_id)
            span.set_attributes(correlations(run))
            self.store.begin(run)
            assessment = {**outcome.assessment, "reproduced_original": outcome.reproduced}
            self.store.finish(run.id, [], status="SUCCEEDED", assessment=assessment)
            span.set_status(Status(StatusCode.OK))
            return {"request_id": run.id, "original_request_id": request_id, "trace_id": run.trace_id,
                    "answer": outcome.answer, **assessment}
