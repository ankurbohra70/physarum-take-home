import asyncio
from collections.abc import Callable
from subprocess import CompletedProcess
from uuid import uuid4

from httpx import ASGITransport, AsyncClient, Response
import pytest

from physarum.app import create_app
from physarum.config import Settings
from physarum.e1.git_runner import git


ALICE = {"Authorization": "Bearer alice-test-only"}
BOB = {"Authorization": "Bearer bob-test-only"}
API = "/v1/tasks"


def client(settings: Settings) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app(settings)), base_url="http://test")


async def submit(api: AsyncClient, key: str, *, recipe: str = "add_column", headers: dict[str, str] = ALICE,
                 **fields: object) -> Response:
    return await api.post(API, headers={**headers, "Idempotency-Key": key}, json={"recipe": recipe, **fields})


def test_dependency_validation_ownership_and_cycle_prevention(settings: Settings) -> None:
    async def scenario() -> None:
        async with client(settings) as api:
            assert (await api.get(f"{API}/{uuid4()}")).status_code == 401
            unknown = str(uuid4())
            assert (await submit(api, "forward-ref", depends_on=[unknown])).status_code == 404
            assert (await submit(api, "client-id", id=unknown)).status_code == 422

            parent_task = (await submit(api, "parent")).json()
            parent = parent_task["id"]
            assert (await submit(api, "missing-base", base_from=parent)).status_code == 422
            assert (await submit(api, "duplicates", depends_on=[parent, parent])).status_code == 422
            assert (await submit(api, "graft", headers=BOB, depends_on=[parent])).status_code == 404
            assert (await api.get(f"{API}/{parent}", headers=BOB)).status_code == 404
            for action in ("cancel", "retry"):
                assert (await api.post(f"{API}/{parent}/{action}", headers=BOB,
                                       json={"attempt_id": parent_task["attempts"][0]["id"]})).status_code == 404

            child = (await submit(api, "child", depends_on=[parent])).json()["id"]
            assert (await api.patch(f"{API}/{parent}", headers=ALICE,
                                    json={"depends_on": [child]})).status_code == 405
            assert (await submit(api, "parent", depends_on=[child])).status_code == 409
            assert (await api.get(f"{API}/{parent}", headers=ALICE)).json()["depends_on"] == []

    asyncio.run(scenario())


def test_concurrent_identical_submissions_create_one_attempt(settings: Settings) -> None:
    async def scenario() -> None:
        async with client(settings) as api:
            first, second = await asyncio.gather(submit(api, "same"), submit(api, "same"))
            assert sorted((first.status_code, second.status_code)) == [200, 201]
            assert first.json() == second.json()
            assert len(first.json()["attempts"]) == 1
            assert first.headers["Location"] == second.headers["Location"]
            assert (await submit(api, "same", recipe="add_endpoint")).status_code == 409
            assert (await submit(api, "same", headers=BOB)).status_code == 201
            assert (await api.post(API, headers=ALICE, json={"recipe": "add_column"})).status_code == 422

            a = first.json()["id"]
            b = (await submit(api, "another")).json()["id"]
            assert (await submit(api, "ordered", depends_on=[a, b])).status_code == 201
            assert (await submit(api, "ordered", depends_on=[b, a])).status_code == 200

    asyncio.run(scenario())


def test_delayed_mutations_cannot_cancel_or_retry_a_newer_attempt(settings: Settings) -> None:
    async def scenario() -> None:
        async with client(settings) as api:
            created = (await submit(api, "attempt-fence")).json()
            url = f"{API}/{created['id']}"
            original = {"attempt_id": created["attempts"][0]["id"]}
            assert (await api.post(f"{url}/cancel", headers=ALICE)).status_code == 422
            assert (await api.post(f"{url}/cancel", headers=ALICE, json=original)).status_code == 200
            replacement = await api.post(f"{url}/retry", headers=ALICE, json=original)
            assert replacement.status_code == 201
            assert (await api.post(f"{url}/cancel", headers=ALICE, json=original)).status_code == 409
            assert (await api.get(url, headers=ALICE)).json()["state"] == "READY"

            current = {"attempt_id": replacement.json()["attempts"][-1]["id"]}
            assert (await api.post(f"{url}/cancel", headers=ALICE, json=current)).status_code == 200
            assert (await api.post(f"{url}/cancel", headers=ALICE, json=current)).status_code == 200
            assert (await api.post(f"{url}/retry", headers=ALICE, json=original)).status_code == 409
            state = (await api.get(url, headers=ALICE)).json()
            assert state["state"] == "CANCELLED" and len(state["attempts"]) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("branch_change", ["moved", "deleted", "both_refs_deleted"])
def test_cli_worker_starts_b_from_a_verified_commit(
    settings: Settings, worker_cli: Callable[..., CompletedProcess[str]], branch_change: str,
) -> None:
    worker_cli("init-demo")

    async def scenario() -> None:
        async with client(settings) as api:
            a = await submit(api, "migration")
            assert a.status_code == 201
            a_id = a.json()["id"]
            b = await submit(api, "endpoint", recipe="add_endpoint", depends_on=[a_id], base_from=a_id)
            assert b.status_code == 201 and b.json()["state"] == "WAITING"

            worker_cli("run", "--once")
            parent = (await api.get(a.headers["Location"], headers=ALICE)).json()["attempts"][0]
            assert parent["state"] == "SUCCEEDED" and parent["checks_passed"] is True
            assert parent["published_sha"] == parent["checked_sha"]
            if branch_change == "moved":
                git(settings.repository, "update-ref", parent["branch_ref"], "refs/heads/main")
            else:
                git(settings.repository, "update-ref", "-d", parent["branch_ref"])
            if branch_change == "both_refs_deleted":
                git(settings.repository, "update-ref", "-d", parent["retained_ref"])
                assert git(settings.repository, "cat-file", "-t", parent["checked_sha"]).stdout.strip() == "commit"
            else:
                assert git(settings.repository, "rev-parse", parent["retained_ref"]).stdout.strip() == parent["checked_sha"]

            worker_cli("run", "--once")
            child = (await api.get(b.headers["Location"], headers=ALICE)).json()["attempts"][0]
            assert child["state"] == "SUCCEEDED", child
            assert child["base_sha"] == child["started_sha"] == parent["checked_sha"]
            assert child["checked_sha"] == child["published_sha"]
            assert git(settings.repository, "rev-parse", f"{child['published_sha']}^").stdout.strip() == parent["checked_sha"]
            assert "/orders/{order_id}/delivery" in git(settings.repository, "show", f"{child['published_sha']}:orders.py").stdout

    asyncio.run(scenario())
