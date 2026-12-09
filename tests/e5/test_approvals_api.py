import asyncio
import subprocess
from collections.abc import Callable
from pathlib import Path

from httpx import ASGITransport, AsyncClient, Response

from physarum.app import create_app
from physarum.config import Settings
from physarum.db import connect
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import Proposal
from physarum.local_git import git


APPROVAL_API = "/v1/approval-actions"
TOKENS = {principal: f"{principal}-test-token" for principal in ("alice", "ravi", "jules", "outsider")}


def auth(actor: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[actor]}"}


def client(tmp_path: Path, approvals: ApprovalSettings) -> AsyncClient:
    app = create_app(Settings(tmp_path / "e1", owner_tokens=TOKENS), approvals)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def submit(api: AsyncClient, proposal: Proposal, key: str = "proposal-1", actor: str = "alice") -> Response:
    return await api.post(APPROVAL_API, headers={**auth(actor), "Idempotency-Key": key}, json=proposal.model_dump())


async def decide(api: AsyncClient, url: str, digest: str, actor: str = "ravi", decision: str = "approve") -> Response:
    return await api.post(f"{url}/decision", headers=auth(actor), json={"decision": decision, "review_digest": digest})


def test_api_authorizes_requester_and_scoped_reviewer(tmp_path: Path, approval_settings: ApprovalSettings,
                                                     refund: Proposal) -> None:
    async def scenario() -> None:
        async with client(tmp_path, approval_settings) as api:
            assert (await api.post(APPROVAL_API, headers={"Idempotency-Key": "no-auth"},
                                   json=refund.model_dump())).status_code == 401
            assert (await submit(api, refund, actor="outsider")).status_code == 403
            first, second = await asyncio.gather(submit(api, refund), submit(api, refund))
            assert sorted((first.status_code, second.status_code)) == [200, 201]
            assert first.json() == second.json()
            url, digest = first.headers["Location"], first.json()["review_digest"]
            assert (await api.get(url, headers=auth("outsider"))).status_code == 404
            assert (await decide(api, url, digest, "outsider")).status_code == 404
            assert (await decide(api, url, digest, "alice")).status_code == 403
            assert (await decide(api, url, "f" * 64)).status_code == 409
            assert (await api.post(f"{url}/cancel", headers=auth("ravi"))).status_code == 403
            modified = refund.model_dump()
            modified["payload"]["amount_minor"] = 50000
            assert (await submit(api, Proposal.model_validate(modified))).status_code == 409
            new_action = await submit(api, Proposal.model_validate(modified), "different-refund")
            assert new_action.status_code == 201
            assert (await decide(api, new_action.headers["Location"], digest)).status_code == 409
            modified["payload"]["amount_minor"] = 5000.0
            assert (await api.post(APPROVAL_API, headers={**auth("alice"), "Idempotency-Key": "float"},
                                   json=modified)).status_code == 422

    asyncio.run(scenario())


def test_concurrent_decisions_record_one_verdict(tmp_path: Path, approval_settings: ApprovalSettings,
                                                  refund: Proposal) -> None:
    async def scenario() -> None:
        async with client(tmp_path, approval_settings) as api:
            action = await submit(api, refund)
            url, digest = action.headers["Location"], action.json()["review_digest"]
            decisions = await asyncio.gather(decide(api, url, digest), decide(api, url, digest, "jules", "deny"))
            assert sorted(response.status_code for response in decisions) == [200, 409]
            result = next(response.json() for response in decisions if response.status_code == 200)
            assert (result["reviewer"], result["decision"], result["state"]) in {
                ("ravi", "approve", "READY"), ("jules", "deny", "DENIED"),
            }
            replay = await decide(api, url, digest, result["reviewer"], result["decision"])
            assert replay.status_code == 200 and replay.json() == result

    asyncio.run(scenario())


def test_ci_proposal_requires_human_readable_patch_text(tmp_path: Path, approval_settings: ApprovalSettings,
                                                     ci_proposal: Proposal) -> None:
    async def scenario() -> None:
        async with client(tmp_path, approval_settings) as api:
            body = ci_proposal.model_dump()
            patch = body["payload"]["patch"]
            for opaque in (
                "GIT binary patch\n", patch.replace("Approved CI", "Approved\u202e CI"),
                patch.replace("Approved CI", "Approved\r CI"),
            ):
                body["payload"]["patch"] = opaque
                result = await api.post(APPROVAL_API, headers={**auth("alice"), "Idempotency-Key": "opaque"}, json=body)
                assert result.status_code == 422

    asyncio.run(scenario())


def test_api_pauses_both_workflows_and_separate_worker_resumes(
    tmp_path: Path, approval_settings: ApprovalSettings, refund: Proposal, ci_proposal: Proposal,
    process: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    async def scenario() -> list[dict]:
        async with client(tmp_path, approval_settings) as api:
            proposals = [await submit(api, refund, "refund"), await submit(api, ci_proposal, "ci")]
            assert [proposal.status_code for proposal in proposals] == [201, 201]
            run_worker = ("-m", "physarum.e5.worker", "run", "--once")
            process(*run_worker)
            with connect(approval_settings.provider_database) as connection:
                assert connection.execute("SELECT COUNT(*) FROM refunds").fetchone()[0] == 0
            assert git(approval_settings.repository, "rev-parse", "refs/heads/main").stdout.strip() == ci_proposal.payload.base_sha
            for proposal in proposals:
                url, digest = proposal.headers["Location"], proposal.json()["review_digest"]
                assert (await api.get(url, headers=auth("alice"))).json()["state"] == "PENDING"
                assert (await decide(api, url, digest)).json()["state"] == "READY"
                process(*run_worker)
            return [(await api.get(item.headers["Location"], headers=auth("alice"))).json() for item in proposals]

    refund_result, ci_result = asyncio.run(scenario())
    assert refund_result["state"] == ci_result["state"] == "SUCCEEDED", (refund_result, ci_result)
    assert refund_result["receipt"]["amount_minor"] == 5000
    sha = ci_result["receipt"]["commit_sha"]
    assert ci_result["prepared_sha"] == sha
    assert git(approval_settings.repository, "rev-parse", f"{sha}^").stdout.strip() == ci_proposal.payload.base_sha
    assert git(approval_settings.repository, "show", f"{sha}:.github/workflows/ci.yml").stdout.startswith("name: Approved CI demo\n")
