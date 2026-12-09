import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from physarum.db import connect
from physarum.e5 import ci_git, refunds
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import Decision, Proposal
from physarum.e5.service import ApprovalService
from physarum.local_git import git
from physarum.p2.store import Artifact, TraceStore


API = "/v1/p2/requests"
OWNER_TOKEN = "owner-fixture-token"
OTHER_TOKEN = "other-fixture-token"
GATEWAY_TOKEN = "gateway-fixture-token"
WRONG = "We agreed to launch on Friday."


def _port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        if os.name == "nt":
            # A Windows venv's python.exe launches a child interpreter that owns the HTTP listener.
            subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=10, check=False)
        else:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def _start(stack: ExitStack, port: int, factory: str, env: dict[str, str], directory: Path,
           readiness: str) -> subprocess.Popen:
    log_path = directory / f"{readiness.replace('/', '')}-{port}.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", factory, "--factory", "--host", "127.0.0.1", "--port", str(port)],
            stdout=log, stderr=log, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    stack.callback(_stop, process)
    deadline = monotonic() + 15
    with httpx.Client(trust_env=False, timeout=0.5) as client:
        while monotonic() < deadline and process.poll() is None:
            try:
                if client.get(f"http://127.0.0.1:{port}{readiness}").status_code == 200:
                    return process
            except httpx.TransportError:
                sleep(0.05)
    pytest.fail(f"Could not reach {factory} over loopback HTTP.\n{log_path.read_text(encoding='utf-8', errors='replace')}")


@dataclass
class RunningP2:
    client: httpx.Client
    gateway_url: str
    gateway: subprocess.Popen
    app: subprocess.Popen
    database: Path

    def run(self, **body: object) -> dict:
        response = self.client.post(API, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def detail(self, run: dict) -> dict:
        return self.client.get(f"{API}/{run['request_id']}").raise_for_status().json()


@pytest.fixture
def services(tmp_path: Path) -> Iterator[RunningP2]:
    with ExitStack() as stack:
        app_port, gateway_port = _port(), _port()
        while app_port == gateway_port:
            gateway_port = _port()
        gateway_url = f"http://127.0.0.1:{gateway_port}"
        shared_env = {
            **os.environ, "PHYSARUM_DATA_DIR": str(tmp_path / "base"), "PHYSARUM_E5_DATA_DIR": str(tmp_path / "e5"),
            "PHYSARUM_P2_DATA_DIR": str(tmp_path / "p2"), "PHYSARUM_P2_GATEWAY_TOKEN": GATEWAY_TOKEN,
            "PHYSARUM_P2_GATEWAY_URL": gateway_url,
            "PYTHONPATH": os.pathsep.join(filter(None, (str(Path("src").resolve()), os.environ.get("PYTHONPATH")))),
        }
        app_env = {**shared_env, "PHYSARUM_OWNER_TOKENS": json.dumps({"owner": OWNER_TOKEN, "other": OTHER_TOKEN})}
        gateway_env = {name: value for name, value in shared_env.items() if name != "PHYSARUM_OWNER_TOKENS"}
        gateway = _start(stack, gateway_port, "physarum.p2.gateway:create_gateway", gateway_env, tmp_path, "/health")
        app = _start(stack, app_port, "physarum.app:create_app", app_env, tmp_path, "/openapi.json")
        client = stack.enter_context(httpx.Client(base_url=f"http://127.0.0.1:{app_port}", trust_env=False, timeout=8,
                                                 headers={"Authorization": f"Bearer {OWNER_TOKEN}"}))
        yield RunningP2(client, gateway_url, gateway, app, tmp_path / "p2/investigation.sqlite3")


def test_real_http_joins_the_server_spans_to_each_client_attempt(services: RunningP2) -> None:
    fixture_task = services.client.post("/v1/tasks", headers={"Idempotency-Key": "linked-task"},
                                        json={"recipe": "add_column"}).raise_for_status().json()
    session_id = str(uuid4())
    incoming = "00-" + "f" * 32 + "-" + "a" * 16 + "-01"
    created = services.client.post(API, headers={"traceparent": incoming}, json={
        "session_id": session_id, "task_id": fixture_task["id"], "retry_model_once": True,
    }).raise_for_status().json()
    view = services.detail(created)
    assert services.app.pid != services.gateway.pid
    assert created["answer"] == WRONG
    assert view["execution_status"] == "SUCCEEDED" and view["trace_status"] == "complete"
    assert view["replay_eligibility"]["eligible"] is False
    assert view["artifacts"] == []
    assert view["trace_id"] != "f" * 32
    assert view["assessment"] == {
        "finding": "stale_memory_used_by_model", "selected_snapshot": "launch-plan-v1", "selected_revision": 1,
        "reference_snapshot": "launch-plan-v2", "reference_revision": 2, "correctness": "differs_from_fixture_reference",
    }

    spans = view["spans"]
    clients = [span for span in spans if span["kind"] == "CLIENT"]
    assert len(clients) == 4 and len(spans) == 10  # root, response and four client/server pairs
    assert {span["trace_id"] for span in spans} == {view["trace_id"]}
    assert {span["attributes"]["request.id"] for span in spans} == {created["request_id"]}
    assert {span["attributes"]["task.id"] for span in spans} == {fixture_task["id"]}
    root = next(span for span in spans if span["span_id"] == view["root_span_id"])
    assert root["parent_span_id"] is None and root["kind"] == "SERVER"
    for outbound in clients:
        assert outbound["parent_span_id"] == root["span_id"]
        inbound = [span for span in spans if span["parent_span_id"] == outbound["span_id"]]
        assert len(inbound) == 1
        server = inbound[0]
        assert server["kind"] == "SERVER" and server["service"] != outbound["service"]
        assert server["name"] == outbound["name"].replace("client.", "gateway.")
        assert server["attributes"]["call.id"] == outbound["attributes"]["call.id"]
        assert server["attributes"]["call.attempt"] == outbound["attributes"]["call.attempt"]
    models = [span for span in spans if span["name"] == "gateway.model"]
    assert [span["status"] for span in models] == ["ERROR", "OK"]
    assert models[0]["attributes"]["error.type"] == "fixture_transient_error"
    assert models[1]["attributes"]["memory.snapshot.id"] == "launch-plan-v1"
    assert models[1]["attributes"]["model.usage.source"] == "simulated"
    assert models[1]["attributes"]["model.cost.estimated_microusd"] == 40

    start = datetime.fromisoformat(view["started_at"]).astimezone(timezone(timedelta(hours=5, minutes=30)))
    criteria = {"start": start.isoformat(), "end": (start + timedelta(seconds=1)).isoformat()}
    for query in (criteria, {"session_id": session_id}, {"request_id": created["request_id"]}, {"user_id": "owner"}):
        result = services.client.get(API, params=query).raise_for_status().json()
        assert [found["request_id"] for found in result["requests"]] == [created["request_id"]]
    assert services.client.get(API, params={"start": "2026-12-08T15:10:00", "end": criteria["end"]}).status_code == 422
    assert services.client.post(f"{API}/{created['request_id']}/replays").status_code == 409


def test_owner_and_service_credentials_are_distinct_and_metadata_is_scrubbed(services: RunningP2) -> None:
    original = services.run()
    url = f"{API}/{original['request_id']}"
    other = {"Authorization": f"Bearer {OTHER_TOKEN}"}
    assert services.client.get(url, headers=other).status_code == 404
    assert services.client.get(API, headers=other).raise_for_status().json()["requests"] == []
    assert services.client.get(API, headers=other, params={"user_id": "owner"}).status_code == 404
    assert services.client.post(f"{url}/replays", headers=other).status_code == 404
    assert services.client.get(API, headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}).status_code == 401
    with httpx.Client(trust_env=False, base_url=services.gateway_url) as caller:
        assert caller.post("/internal/p2/tool", json={}, headers={"Authorization": f"Bearer {OWNER_TOKEN}"}).status_code == 401
        assert caller.post("/internal/p2/tool", json={}, headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}).status_code == 400
    with connect(services.database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM p2_artifacts").fetchone()[0] == 0
        serialized = " ".join(row[0] for row in connection.execute("SELECT attributes FROM p2_spans"))
    for secret_or_content in (OWNER_TOKEN, OTHER_TOKEN, GATEWAY_TOKEN, WRONG, "Friday", "Monday"):
        assert secret_or_content not in serialized


def test_partial_telemetry_and_replay_without_any_live_gateway(services: RunningP2, tmp_path: Path) -> None:
    original = services.run(capture="synthetic")
    scopes = frozenset({"refund:demo-account", "ci:ci-demo"})
    approvals = ApprovalSettings(tmp_path / "e5", proposers={"owner": scopes}, reviewers={"other": scopes})
    provider_db, ci_repo = approvals.provider_database, approvals.repository
    refunds.initialize(provider_db)
    ci_git.initialize(ci_repo)
    ref_snapshot = git(ci_repo, "show-ref").stdout
    actions = ApprovalService(approvals)
    refund, _ = actions.create("owner", "replay-decoy", Proposal.model_validate({"payload": {
        "kind": "refund.v1", "charge_id": "charge-001", "account_id": "demo-account",
        "currency": "USD", "amount_minor": 5000,
    }}))
    actions.decide("other", refund.id, Decision(decision="approve", review_digest=refund.review_digest))
    with connect(services.database, write=True) as connection:
        span = connection.execute("SELECT * FROM p2_spans WHERE name = 'gateway.memory'").fetchone()
        count = connection.execute("SELECT COUNT(*) FROM p2_spans").fetchone()[0]
    TraceStore(services.database).export_span(tuple(span))
    with connect(services.database, write=True) as connection:
        assert connection.execute("SELECT COUNT(*) FROM p2_spans").fetchone()[0] == count
        connection.execute("DELETE FROM p2_spans WHERE span_id = ?", (span["span_id"],))

    _stop(services.gateway)
    details = services.detail(original)
    assert details["execution_status"] == "SUCCEEDED"
    assert details["trace_status"] == "partial"
    assert details["replay_eligibility"] == {"eligible": True, "reason": None}
    assert details["missing_evidence"] == [{"name": "gateway.memory", "parent_span_id": span["parent_span_id"]}]
    assert len(details["artifacts"]) == 4
    replay = services.client.post(f"{API}/{original['request_id']}/replays").raise_for_status().json()
    assert replay["answer"] == original["answer"] == WRONG and replay["reproduced_original"] is True
    assert replay["correctness"] == "differs_from_fixture_reference"
    assert replay["trace_id"] != original["trace_id"]
    replay_trace = services.detail(replay)
    assert replay_trace["trace_status"] == "complete" and len(replay_trace["spans"]) == 1
    assert replay_trace["spans"][0]["links"] == [{"trace_id": details["trace_id"], "span_id": details["root_span_id"]}]
    assert services.detail(original)["trace_status"] == "partial"

    failed = services.client.post(API, json={})
    assert failed.status_code == 502
    failure = services.detail(failed.json())
    assert failure["execution_status"] == "FAILED" and failure["trace_status"] == "partial"
    assert {gap["name"] for gap in failure["missing_evidence"]} == {"gateway.tool"}
    with connect(provider_db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 0
    assert actions.get("owner", refund.id).state == "READY"
    assert git(ci_repo, "show-ref").stdout == ref_snapshot


def test_replay_fails_closed_on_corrupt_incompatible_missing_or_write_steps(services: RunningP2) -> None:
    original = services.run(capture="synthetic")
    url = f"{API}/{original['request_id']}/replays"
    with connect(services.database) as connection:
        artifact = Artifact(**dict(connection.execute("SELECT * FROM p2_artifacts WHERE kind = 'model'").fetchone()))
    assert services.client.post(url, headers={"Authorization": f"Bearer {OTHER_TOKEN}"}).status_code == 404

    for changed, rehash, reason in (
        (replace(artifact, payload=artifact.payload.replace("Friday", "Monday")), False, "integrity"),
        (replace(artifact, version=2), True, "schema version"),
        (replace(artifact, payload="{}"), True, "does not match its schema"),
        (replace(artifact, kind="refund"), True, "supported read-only step sequence"),
        (replace(artifact, kind="git_update"), True, "supported read-only step sequence"),
    ):
        with connect(services.database, write=True) as connection:
            connection.execute("UPDATE p2_artifacts SET version = ?, payload = ?, digest = ?, kind = ? WHERE id = ?",
                               (changed.version, changed.payload, changed.expected_digest() if rehash else changed.digest,
                                changed.kind, changed.id))
        blocked = services.client.post(url)
        assert blocked.status_code == 409 and reason in blocked.json()["detail"]
        detail = services.detail(original)
        assert detail["trace_status"] == "complete"
        assert detail["replay_eligibility"] == {"eligible": False, "reason": blocked.json()["detail"]}
    with connect(services.database, write=True) as connection:
        connection.execute("DELETE FROM p2_artifacts WHERE id = ?", (artifact.id,))
        assert connection.execute("SELECT COUNT(*) FROM p2_runs WHERE kind = 'replay'").fetchone()[0] == 0
    assert services.client.post(url).status_code == 409
    inspection = services.detail(original)
    assert inspection["execution_status"] == "SUCCEEDED" and inspection["missing_artifacts"] == ["model"]
