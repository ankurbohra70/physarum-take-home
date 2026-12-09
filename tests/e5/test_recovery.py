import json
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from threading import Barrier, Event

import pytest

from physarum.db import connect
from physarum.e5 import ci_git
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import ActionError, ActionView, Decision, OutcomeUnknown, Proposal, Refund, State, WorkflowPatch
from physarum.e5.refunds import RefundProvider
from physarum.e5.service import ApprovalService
from physarum.e5.worker import run_once
from physarum.local_git import git


def approve(service: ApprovalService, proposal: Proposal, key: str = "action") -> ActionView:
    action, created = service.create("alice", key, proposal)
    assert created
    return service.decide("ravi", action.id, Decision(decision="approve", review_digest=action.review_digest))


def refund_rows(settings: ApprovalSettings) -> list[tuple[int, str | None]]:
    with connect(settings.provider_database) as connection:
        return [tuple(row) for row in connection.execute("SELECT amount_minor, decline_reason FROM refunds ORDER BY rowid")]


def main_sha(settings: ApprovalSettings) -> str:
    return git(settings.repository, "rev-parse", ci_git.TARGET_REF).stdout.strip()


@pytest.mark.parametrize("before_expiry", ["pending", "approved"])
def test_expiry_before_first_claim_prevents_execution(approval_settings: ApprovalSettings, refund: Proposal,
                                                      before_expiry: str) -> None:
    now = 1000.0
    service = ApprovalService(approval_settings, lambda: now)
    if before_expiry == "approved":
        action = approve(service, refund)
    else:
        action, _ = service.create("alice", "still-pending", refund)
    now = action.expires_at
    with pytest.raises(ActionError, match="no longer awaiting"):
        service.decide("jules", action.id, Decision(decision="approve", review_digest=action.review_digest))
    assert service.claim() is None
    view = service.get("alice", action.id)
    assert view.state == State.EXPIRED and view.attempts == 0 and view.authorized_at is None
    assert refund_rows(approval_settings) == []


def test_cancellation_and_denial_leave_no_claimable_action(approval_settings: ApprovalSettings, refund: Proposal) -> None:
    service = ApprovalService(approval_settings)
    ready = approve(service, refund, "ready")
    assert service.cancel("alice", ready.id).state == State.CANCELLED
    pending, _ = service.create("alice", "pending", refund)
    assert service.cancel("alice", pending.id).state == State.CANCELLED
    denied, _ = service.create("alice", "deny", refund)
    assert service.decide("ravi", denied.id, Decision(decision="deny", review_digest=denied.review_digest)).state == State.DENIED
    assert service.claim() is None
    assert refund_rows(approval_settings) == []


def test_cancel_racing_first_claim_has_one_winner(approval_settings: ApprovalSettings, refund: Proposal) -> None:
    service = ApprovalService(approval_settings)
    action = approve(service, refund)
    turn = Barrier(2, timeout=10)

    def claim():
        turn.wait()
        return service.claim()

    def cancel() -> bool:
        turn.wait()
        try:
            service.cancel("alice", action.id)
        except ActionError as exc:
            assert exc.status == 409
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        claimed = workers.submit(claim)
        cancelled = workers.submit(cancel)
        won_cancel = cancelled.result()
        assert (claimed.result() is None) == won_cancel
    assert service.get("alice", action.id).state == (State.CANCELLED if won_cancel else State.EXECUTING)


@pytest.mark.parametrize("example", ["refund", "ci_proposal"])
def test_tampered_persisted_payload_fails_closed(approval_settings: ApprovalSettings, request: pytest.FixtureRequest,
                                               example: str) -> None:
    proposal: Proposal = request.getfixturevalue(example)
    service = ApprovalService(approval_settings)
    action = approve(service, proposal)
    with connect(approval_settings.database, write=True) as connection:
        canonical = json.loads(connection.execute("SELECT proposal FROM approval_actions WHERE id = ?",
                                                   (action.id,)).fetchone()[0])
        if isinstance(proposal.payload, Refund):
            canonical["proposal"]["payload"]["amount_minor"] = 50000
        else:
            canonical["proposal"]["payload"]["patch"] = proposal.payload.patch.replace("Approved CI demo", "Unreviewed edit")
        connection.execute("UPDATE approval_actions SET proposal = ? WHERE id = ?",
                           (json.dumps(canonical, sort_keys=True, separators=(",", ":")), action.id))
    assert run_once(service, RefundProvider(approval_settings.provider_database), ci_git.WorkflowRepository(approval_settings.repository))
    result = service.get("alice", action.id)
    assert result.state == State.REVIEW_REQUIRED and result.proposal is None and result.receipt is None
    assert refund_rows(approval_settings) == []
    if isinstance(proposal.payload, WorkflowPatch):
        assert main_sha(approval_settings) == proposal.payload.base_sha


CRASH_WORKER = """
import os
import sys
from physarum.config import Settings
from physarum.e5.ci_git import WorkflowRepository
from physarum.e5.config import ApprovalSettings
from physarum.e5.refunds import RefundProvider
from physarum.e5.service import ApprovalService
from physarum.e5.worker import run_once

class CrashAfterRefund(RefundProvider):
    def refund(self, *arguments):
        super().refund(*arguments)
        os._exit(17)

class CrashAtGitUpdate(WorkflowRepository):
    def apply(self, *arguments):
        if sys.argv[1] == 'ci-after':
            super().apply(*arguments)
        os._exit(17)

settings = ApprovalSettings.from_env(Settings.from_env())
provider_type = CrashAfterRefund if sys.argv[1] == 'refund-after' else RefundProvider
run_once(ApprovalService(settings, lambda: 1000.0), provider_type(settings.provider_database),
         CrashAtGitUpdate(settings.repository))
"""


@pytest.mark.parametrize("boundary", ["refund-after", "ci-before", "ci-after"])
def test_restart_after_process_exit_reuses_the_authorized_effect(
    approval_settings: ApprovalSettings, request: pytest.FixtureRequest, boundary: str,
    process: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    proposal: Proposal = request.getfixturevalue("refund" if boundary == "refund-after" else "ci_proposal")
    service = ApprovalService(approval_settings, lambda: 1000.0)
    action = approve(service, proposal)
    process("-c", CRASH_WORKER, boundary, expected=17)
    interrupted = service.get("alice", action.id)
    assert interrupted.state == State.EXECUTING and interrupted.receipt is None
    assert interrupted.authorized_at == 1000.0 and interrupted.attempts == 1
    with pytest.raises(ActionError, match="no longer be cancelled"):
        service.cancel("alice", action.id)

    if isinstance(proposal.payload, Refund):
        assert refund_rows(approval_settings) == [(5000, None)]
    else:
        assert interrupted.prepared_sha is not None
        assert main_sha(approval_settings) == (interrupted.prepared_sha if boundary == "ci-after" else proposal.payload.base_sha)

    # The actual CLI clock is later than both the crashed worker's lease and the approval deadline.
    process("-m", "physarum.e5.worker", "run", "--once")
    recovered = service.get("alice", action.id)
    assert recovered.state == State.SUCCEEDED, recovered
    assert recovered.attempts == 2 and recovered.authorized_at == interrupted.authorized_at
    assert recovered.receipt is not None
    if isinstance(proposal.payload, Refund):
        assert recovered.receipt["amount_minor"] == 5000
        assert refund_rows(approval_settings) == [(5000, None)]
    else:
        assert main_sha(approval_settings) == recovered.receipt["commit_sha"] == interrupted.prepared_sha
        prepared = git(approval_settings.repository, "for-each-ref", "refs/physarum/e5/prepared").stdout.splitlines()
        assert len(prepared) == 1  # The replacement reused the persisted commit, including before any ref update.


def test_stale_and_replacement_workers_share_provider_idempotency_key(approval_settings: ApprovalSettings,
                                                                     refund: Proposal) -> None:
    now = 1000.0
    service = ApprovalService(approval_settings, lambda: now)
    action = approve(service, refund)
    stale = service.claim()
    assert stale is not None
    stale_work = service.work(stale)
    assert stale_work is not None and isinstance(stale_work.payload, Refund)
    now += approval_settings.lease_seconds
    current = service.claim()
    assert current is not None and current != stale
    work = service.work(current)
    assert work == stale_work
    provider = RefundProvider(approval_settings.provider_database)
    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(provider.refund, stale.action_id, stale_work.payload, stale_work.digest)
        two = workers.submit(provider.refund, current.action_id, stale_work.payload, stale_work.digest)
        outcome = one.result()
        assert two.result() == outcome
    assert not service.finish(stale, State.SUCCEEDED, receipt=outcome)
    assert service.finish(current, State.SUCCEEDED, receipt=outcome)
    assert service.get("alice", action.id).receipt == outcome
    assert refund_rows(approval_settings) == [(5000, None)]


def test_provider_enforces_balance_across_different_approved_actions(approval_settings: ApprovalSettings,
                                                                   refund: Proposal) -> None:
    service = ApprovalService(approval_settings)
    amount = refund.model_dump()
    amount["payload"]["amount_minor"] = 60000
    proposal = Proposal.model_validate(amount)
    first, second = approve(service, proposal, "first"), approve(service, proposal, "second")
    provider = RefundProvider(approval_settings.provider_database)
    repository = ci_git.WorkflowRepository(approval_settings.repository)
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(lambda _: run_once(service, provider, repository), range(2))) == [True, True]
    states = {service.get("alice", action.id).state for action in (first, second)}
    assert states == {State.SUCCEEDED, State.FAILED}
    assert sum(amount for amount, decline in refund_rows(approval_settings) if decline is None) == 60000


def test_unknown_refund_outcome_stays_executing_until_reconciled(approval_settings: ApprovalSettings,
                                                              refund: Proposal) -> None:
    class LostReply(RefundProvider):
        def refund(self, action_id: str, payload: Refund, digest: str) -> dict[str, str | int]:
            super().refund(action_id, payload, digest)
            raise OutcomeUnknown("Provider reply was lost")

    now = 1000.0
    service = ApprovalService(approval_settings, lambda: now)
    action = approve(service, refund)
    repo = ci_git.WorkflowRepository(approval_settings.repository)
    assert run_once(service, LostReply(approval_settings.provider_database), repo)
    assert refund_rows(approval_settings) == [(5000, None)]
    waiting = service.get("alice", action.id)
    assert waiting.state == State.EXECUTING and waiting.reason == "Provider reply was lost" and waiting.receipt is None
    assert service.claim() is None
    now += approval_settings.approval_seconds + 1
    assert run_once(service, RefundProvider(approval_settings.provider_database), repo)
    assert service.get("alice", action.id).state == State.SUCCEEDED
    assert refund_rows(approval_settings) == [(5000, None)]


def test_active_worker_keeps_its_claim_during_a_slow_effect(approval_settings: ApprovalSettings,
                                                         refund: Proposal) -> None:
    now = 1000.0
    renewed = Event()

    class ObservedService(ApprovalService):
        def renew(self, claim):
            result = super().renew(claim)
            if result and now >= 1000.8:
                renewed.set()
            return result

    class SlowProvider(RefundProvider):
        def refund(self, action_id: str, payload: Refund, digest: str) -> dict[str, str | int]:
            nonlocal now
            now = 1000.8
            renewed.wait(timeout=3)
            now = 1001.1  # Past the initial lease, within a renewed lease.
            return super().refund(action_id, payload, digest)

    service = ObservedService(replace(approval_settings, lease_seconds=1), lambda: now)
    action = approve(service, refund)
    assert run_once(service, SlowProvider(approval_settings.provider_database),
                    ci_git.WorkflowRepository(approval_settings.repository))
    result = service.get("alice", action.id)
    assert result.state == State.SUCCEEDED and result.attempts == 1
    assert refund_rows(approval_settings) == [(5000, None)]


def test_git_reconciles_a_timeout_after_the_ref_update(approval_settings: ApprovalSettings, ci_proposal: Proposal,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    service = ApprovalService(approval_settings)
    action = approve(service, ci_proposal)

    def lose_git_reply(workspace, *arguments, **options):
        result = git(workspace, *arguments, **options)
        if arguments[:2] == ("update-ref", "--no-deref"):
            assert result.returncode == 0
            raise subprocess.TimeoutExpired("git update-ref", 30)
        return result

    monkeypatch.setattr(ci_git, "git", lose_git_reply)
    assert run_once(service, RefundProvider(approval_settings.provider_database), ci_git.WorkflowRepository(approval_settings.repository))
    updated = service.get("alice", action.id)
    assert updated.state == State.SUCCEEDED and updated.prepared_sha == main_sha(approval_settings)


def test_stale_git_worker_can_only_apply_the_same_prepared_commit(
    approval_settings: ApprovalSettings, ci_proposal: Proposal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    service = ApprovalService(approval_settings, lambda: now)
    action = approve(service, ci_proposal)
    stale = service.claim()
    assert stale is not None
    work = service.work(stale)
    assert work is not None and isinstance(work.payload, WorkflowPatch)
    repo = ci_git.WorkflowRepository(approval_settings.repository)
    prepared = repo.prepare(stale, work.payload, work.digest)
    assert service.record_prepared(stale, prepared)
    now += approval_settings.lease_seconds
    replacement = service.claim()
    assert replacement is not None and replacement != stale
    current = service.work(replacement)
    assert current is not None and current.prepared_sha == prepared
    assert not service.record_prepared(stale, prepared)
    assert not service.record_prepared(replacement, "f" * 40)

    # Both workers passed the initial branch read before either conditional write runs.
    before_ref_write = Barrier(2, timeout=10)

    def race_git_write(workspace, *arguments, **options):
        if arguments[:2] == ("update-ref", "--no-deref"):
            before_ref_write.wait()
        return git(workspace, *arguments, **options)

    monkeypatch.setattr(ci_git, "git", race_git_write)
    arguments = (action.id, work.payload, prepared, work.digest)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(repo.apply, *arguments)
        second = workers.submit(repo.apply, *arguments)
        wait((first, second))
    assert main_sha(approval_settings) == prepared
    outcomes = []
    for update in (first, second):
        try:
            outcomes.append(update.result())
        except OutcomeUnknown:
            outcomes.append(repo.apply(*arguments))
    receipt = outcomes[0]
    assert outcomes[1] == receipt
    assert not service.finish(stale, State.SUCCEEDED, receipt=receipt)
    assert service.finish(replacement, State.SUCCEEDED, receipt=receipt)
    assert git(approval_settings.repository, "rev-list", "--count", f"{work.payload.base_sha}..{ci_git.TARGET_REF}").stdout.strip() == "1"


def test_git_cas_refuses_a_branch_move_between_preflight_and_write(
    approval_settings: ApprovalSettings, ci_proposal: Proposal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ApprovalService(approval_settings)
    action = approve(service, ci_proposal)
    payload = ci_proposal.payload
    assert isinstance(payload, WorkflowPatch)
    tree = git(approval_settings.repository, "rev-parse", f"{payload.base_sha}^{{tree}}").stdout.strip()
    newer = git(approval_settings.repository, "commit-tree", tree, "-p", payload.base_sha,
                "-m", "Simulate an intervening Git commit").stdout.strip()

    def move_then_update(workspace, *arguments, **options):
        if arguments[:2] == ("update-ref", "--no-deref"):
            git(workspace, "update-ref", ci_git.TARGET_REF, newer, payload.base_sha)
        return git(workspace, *arguments, **options)

    monkeypatch.setattr(ci_git, "git", move_then_update)
    assert run_once(service, RefundProvider(approval_settings.provider_database), ci_git.WorkflowRepository(approval_settings.repository))
    result = service.get("alice", action.id)
    assert result.state == State.FAILED and "base advanced" in result.reason
    assert result.prepared_sha != newer and main_sha(approval_settings) == newer
