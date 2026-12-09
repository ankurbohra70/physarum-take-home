import hashlib
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from physarum.db import connect
from physarum.p2.model import ARTIFACT_VERSION, WORKFLOW_VERSION, Step


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database, write=True) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS p2_runs (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, session_id TEXT NOT NULL, task_id TEXT,
            trace_id TEXT NOT NULL UNIQUE, root_span_id TEXT NOT NULL, started_ms INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('live', 'replay')), original_id TEXT REFERENCES p2_runs(id),
            capture TEXT NOT NULL, workflow_version INTEGER NOT NULL, status TEXT NOT NULL,
            expected TEXT NOT NULL DEFAULT '[]', assessment TEXT, error TEXT
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS p2_by_owner_time ON p2_runs(owner, started_ms, id)")
        connection.execute("CREATE INDEX IF NOT EXISTS p2_by_session ON p2_runs(owner, session_id, started_ms, id)")
        connection.execute("""CREATE TABLE IF NOT EXISTS p2_spans (
            trace_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_span_id TEXT,
            request_id TEXT NOT NULL REFERENCES p2_runs(id), service TEXT NOT NULL,
            name TEXT NOT NULL, kind TEXT NOT NULL, started_ns INTEGER NOT NULL, ended_ns INTEGER NOT NULL,
            status TEXT NOT NULL, attributes TEXT NOT NULL, links TEXT NOT NULL, PRIMARY KEY (trace_id, span_id)
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS p2_spans_by_request ON p2_spans(request_id, started_ns, span_id)")
        connection.execute("""CREATE TABLE IF NOT EXISTS p2_artifacts (
            id TEXT PRIMARY KEY, request_id TEXT NOT NULL REFERENCES p2_runs(id), ordinal INTEGER NOT NULL,
            kind TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
            UNIQUE (request_id, ordinal)
        )""")


@dataclass(frozen=True)
class Run:
    id: str
    owner: str
    session_id: str
    task_id: str | None
    trace_id: str
    root_span_id: str
    started_ms: int
    capture: str
    original_id: str | None = None


@dataclass(frozen=True)
class Artifact:
    id: str
    request_id: str
    ordinal: int
    kind: str
    version: int
    payload: str
    digest: str

    def expected_digest(self) -> str:
        encoded = json.dumps([self.id, self.request_id, self.ordinal, self.kind, self.version, self.payload],
                             separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def from_step(cls, artifact_id: str, request_id: str, ordinal: int, step: Step) -> "Artifact":
        artifact = cls(artifact_id, request_id, ordinal, step.kind, ARTIFACT_VERSION, step.model_dump_json(), "")
        return cls(artifact_id, request_id, ordinal, step.kind, ARTIFACT_VERSION, artifact.payload, artifact.expected_digest())


class TraceStore:
    def __init__(self, database: Path) -> None:
        self.database = database

    def begin(self, run: Run) -> None:
        with connect(self.database, write=True) as connection:
            connection.execute("""INSERT INTO p2_runs (id, owner, session_id, task_id, trace_id, root_span_id,
                started_ms, kind, original_id, capture, workflow_version, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING')""",
                (run.id, run.owner, run.session_id, run.task_id, run.trace_id, run.root_span_id, run.started_ms,
                 "replay" if run.original_id else "live", run.original_id, run.capture, WORKFLOW_VERSION),
            )

    def finish(self, request_id: str, expected: list[dict[str, str]], *,
               status: str, assessment: dict[str, str | int | bool] | None = None,
               artifacts: Sequence[Artifact] = (), error: str | None = None) -> None:
        with connect(self.database, write=True) as connection:
            connection.executemany("INSERT INTO p2_artifacts VALUES (?, ?, ?, ?, ?, ?, ?)",
                ((a.id, a.request_id, a.ordinal, a.kind, a.version, a.payload, a.digest) for a in artifacts),
            )
            connection.execute("""UPDATE p2_runs SET status = ?, expected = ?, assessment = ?, error = ?
                                  WHERE id = ?""",
                (status, json.dumps(expected), json.dumps(assessment) if assessment is not None else None, error, request_id),
            )

    def export_span(self, values: tuple[str | int | None, ...]) -> None:
        with connect(self.database, write=True) as connection:
            connection.execute("""INSERT INTO p2_spans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                  ON CONFLICT(trace_id, span_id) DO NOTHING""", values)

    def gateway_run(self, request_id: str, trace_id: str) -> sqlite3.Row | None:
        with connect(self.database) as connection:
            return connection.execute("""SELECT * FROM p2_runs WHERE id = ? AND trace_id = ?
                                         AND kind = 'live' AND status = 'RUNNING'""", (request_id, trace_id)).fetchone()

    def search(self, owner: str, *, session_id: str | None, request_id: str | None,
               start_ms: int | None, end_ms: int | None, limit: int) -> list[sqlite3.Row]:
        query = "SELECT * FROM p2_runs WHERE owner = ?"
        values: list[str | int] = [owner]
        for clause, value in (("session_id = ?", session_id), ("id = ?", request_id),
                              ("started_ms >= ?", start_ms), ("started_ms < ?", end_ms)):
            if value is not None:
                query += f" AND {clause}"
                values.append(value)
        with connect(self.database) as connection:
            return connection.execute(query + " ORDER BY started_ms DESC, id DESC LIMIT ?", (*values, limit)).fetchall()

    def load(self, owner: str, request_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row], list[Artifact]]:
        with connect(self.database) as connection:
            run = connection.execute("SELECT * FROM p2_runs WHERE owner = ? AND id = ?", (owner, request_id)).fetchone()
            if run is None:
                return None, [], []
            spans = connection.execute("""SELECT * FROM p2_spans WHERE request_id = ? AND trace_id = ?
                                          ORDER BY started_ns, span_id""", (request_id, run["trace_id"])).fetchall()
            rows = connection.execute("SELECT * FROM p2_artifacts WHERE request_id = ? ORDER BY ordinal", (request_id,))
            return run, spans, [Artifact(**dict(row)) for row in rows]
