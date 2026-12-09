from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import subprocess
import sys
from threading import Barrier
from typing import TypeVar

import pytest

from physarum.config import Settings
from physarum.e1.git_runner import GitRunner, git, init_demo
from physarum.e1.model import Conflict, PublishedCommit, Recipe, RunResult, State, Submission
from physarum.e1.service import TaskService
from physarum.e1.worker import run_once


R = TypeVar("R")


def simultaneously(*operations: Callable[[], R]) -> list[R]:
    barrier = Barrier(len(operations), timeout=10)

    def start(operation: Callable[[], R]) -> R:
        barrier.wait()
        return operation()

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(start, operations))


def test_j1_simultaneous_parent_completions_release_one_child(settings: Settings, service: TaskService) -> None:
    init_demo(settings)
    runner = GitRunner(settings)
    a, _ = service.submit("alice", "a", Submission(Recipe.ADD_COLUMN))
    c, _ = service.submit("alice", "c", Submission(Recipe.ADD_COLUMN))
    d, _ = service.submit("alice", "d", Submission(Recipe.ADD_COLUMN))
    b, _ = service.submit("alice", "b", Submission(Recipe.ADD_ENDPOINT, (a.id, c.id, d.id), base_from=a.id))

    completed = {}
    for _ in range(3):
        claim = service.claim()
        assert claim is not None
        result = runner.run(claim, lambda: service.renew(claim))
        assert result.error is None
        completed[claim.task_id] = (claim, result)
    assert set(completed) == {a.id, c.id, d.id}
    assert service.claim() is None  # Publishing alone does not release B.

    assert service.complete(*completed[a.id])
    assert service.get("alice", b.id).state == State.WAITING
    assert service.claim() is None
    assert simultaneously(lambda: service.complete(*completed[c.id]),
                          lambda: service.complete(*completed[d.id])) == [True, True]
    ready = service.get("alice", b.id)
    assert ready.state == State.READY and len(ready.attempts) == 1
    assert ready.attempts[0].base_sha == service.get("alice", a.id).attempts[0].checked_sha
    for verdict in completed.values():
        assert not service.complete(*verdict)
    assert run_once(service, runner)
    assert not run_once(service, runner)
    assert service.get("alice", b.id).state == State.SUCCEEDED
    later, _ = service.submit("alice", "later", Submission(Recipe.ADD_ENDPOINT, (a.id,), a.id))
    assert later.state == State.READY and later.attempts[0].base_sha == ready.attempts[0].base_sha


def test_j1_competing_workers_only_one_claims_ready_attempt(settings: Settings, service: TaskService) -> None:
    init_demo(settings)
    runner = GitRunner(settings)
    root, _ = service.submit("alice", "root", Submission(Recipe.ADD_COLUMN))
    other_worker = TaskService(settings.database, settings.lease_seconds)
    ran = simultaneously(lambda: run_once(service, runner), lambda: run_once(other_worker, runner))
    assert sorted(ran) == [False, True]
    assert not run_once(service, runner)
    result = service.get("alice", root.id)
    assert result.state == State.SUCCEEDED and len(result.attempts) == 1
    attempt = result.attempts[0]
    assert attempt.id == root.attempts[0].id
    refs = git(settings.repository, "for-each-ref", "--format=%(refname)", "refs/heads/attempts").stdout.splitlines()
    assert refs == [attempt.branch_ref]


@pytest.mark.parametrize("evidence", ["missing_checks", "failed_checks", "different_sha", "unpublished"])
def test_j1_rejects_incorrect_completion_criteria(service: TaskService, evidence: str) -> None:
    parent, _ = service.submit("alice", "parent", Submission(Recipe.ADD_COLUMN))
    child, _ = service.submit("alice", "child", Submission(Recipe.ADD_ENDPOINT, (parent.id,), parent.id))
    claim = service.claim()
    assert claim is not None
    sha = "c" * 40
    result = RunResult("b" * 40, PublishedCommit.for_attempt(claim.attempt_id, sha), sha, True)
    bad_results = {
        "missing_checks": replace(result, checks_passed=None),
        "failed_checks": replace(result, checks_passed=False),
        "different_sha": replace(result, checked_sha="d" * 40),
        "unpublished": replace(result, published=None),
    }
    assert service.complete(claim, bad_results[evidence])
    failed = service.get("alice", parent.id)
    skipped = service.get("alice", child.id)
    assert failed.state == State.FAILED
    assert failed.attempts[0].published_sha is None
    assert "passing checks on that exact SHA" in failed.attempts[0].reason
    assert skipped.state == State.SKIPPED and skipped.attempts[0].blocked_by == parent.id
    assert service.claim() is None


def test_real_checks_fail_when_endpoint_does_not_have_migration(settings: Settings, service: TaskService) -> None:
    init_demo(settings)
    bad, _ = service.submit("alice", "missing-column", Submission(Recipe.ADD_ENDPOINT))
    child, _ = service.submit("alice", "child", Submission(Recipe.ADD_COLUMN, (bad.id,)))
    leaf, _ = service.submit("alice", "leaf", Submission(Recipe.ADD_COLUMN, (child.id,)))
    assert run_once(service, GitRunner(settings))
    failure = service.get("alice", bad.id).attempts[0]
    assert failure.state == State.FAILED and failure.checks_passed is False
    assert failure.checked_sha and failure.published_sha is None
    assert service.get("alice", child.id).attempts[0].blocked_by == bad.id
    assert service.get("alice", leaf.id).attempts[0].blocked_by == child.id
    assert service.get("alice", leaf.id).state == State.SKIPPED
    assert not git(settings.repository, "for-each-ref", "refs/physarum/verified").stdout


def test_candidate_cannot_pass_when_it_skips_all_checks(settings: Settings, service: TaskService) -> None:
    init_demo(settings)
    fixture = settings.data_dir / "fixture-edit"
    git(settings.repository, "worktree", "add", str(fixture), "main")
    checks = fixture / "check_orders.py"
    checks.write_text(
        "from unittest import FunctionTestCase, SkipTest\n\n"
        "def skip_check():\n    raise SkipTest('Fixture skips all verification')\n\n"
        "def load_tests(loader, tests, pattern):\n    return loader.suiteClass([FunctionTestCase(skip_check)])\n",
        encoding="utf-8",
    )
    git(fixture, "add", "check_orders.py")
    git(fixture, "commit", "-m", "Fixture with no executed checks")

    parent, _ = service.submit("alice", "endpoint-without-column", Submission(Recipe.ADD_ENDPOINT))
    child, _ = service.submit("alice", "dependent", Submission(Recipe.ADD_COLUMN, (parent.id,)))
    assert run_once(service, GitRunner(settings))
    attempt = service.get("alice", parent.id).attempts[0]
    assert attempt.state == State.FAILED and attempt.checks_passed is False
    assert attempt.published_sha is None
    assert service.get("alice", child.id).state == State.SKIPPED


def test_unavailable_verified_commit_fails_without_default_branch_fallback(
    settings: Settings, service: TaskService,
) -> None:
    init_demo(settings)
    parent, _ = service.submit("alice", "parent", Submission(Recipe.ADD_COLUMN))
    child, _ = service.submit("alice", "child", Submission(Recipe.ADD_ENDPOINT, (parent.id,), parent.id))
    assert run_once(service, GitRunner(settings))
    pinned = service.get("alice", child.id).attempts[0].base_sha
    assert pinned is not None

    # An initialized origin without the parent artifact simulates actual object loss.
    replacement = Settings(settings.data_dir / "empty-origin")
    init_demo(replacement)
    assert git(replacement.repository, "cat-file", "-e", pinned, check=False).returncode != 0
    assert run_once(service, GitRunner(replacement))
    failed = service.get("alice", child.id).attempts[0]
    assert failed.state == State.FAILED and failed.reason == "Verified prerequisite commit is unavailable"
    assert failed.base_sha == pinned and failed.started_sha is None


def test_cancel_running_task_fences_result_and_skips_descendants(service: TaskService) -> None:
    parent, _ = service.submit("alice", "parent", Submission(Recipe.ADD_COLUMN))
    child, _ = service.submit("alice", "child", Submission(Recipe.ADD_ENDPOINT, (parent.id,), parent.id))
    leaf, _ = service.submit("alice", "leaf", Submission(Recipe.ADD_COLUMN, (child.id,)))
    claim = service.claim()
    assert claim is not None

    assert service.cancel("alice", parent.id, claim.attempt_id).state == State.CANCELLED
    assert service.cancel("alice", parent.id, claim.attempt_id).state == State.CANCELLED
    assert not service.renew(claim)
    assert not service.complete(claim, RunResult(error="Late result"))
    for descendant in (child, leaf):
        assert service.get("alice", descendant.id).state == State.SKIPPED
    assert service.claim() is None


def test_crash_after_git_publication_never_releases_dependents(
    settings: Settings, service: TaskService, worker_env: dict[str, str],
    worker_cli: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    init_demo(settings)
    parent, _ = service.submit("alice", "parent", Submission(Recipe.ADD_COLUMN))
    child, _ = service.submit("alice", "child", Submission(Recipe.ADD_ENDPOINT, (parent.id,), parent.id))
    leaf, _ = service.submit("alice", "leaf", Submission(Recipe.ADD_COLUMN, (child.id,)))
    crash = """
import os
from physarum.config import Settings
from physarum.e1.git_runner import GitRunner
from physarum.e1.service import TaskService

settings = Settings.from_env()
service = TaskService(settings.database, lease_seconds=30, clock=lambda: 1000)
claim = service.claim()
assert claim is not None
result = GitRunner(settings).run(claim, lambda: service.renew(claim))
assert result.published is not None, result.error
os._exit(17)
"""
    exited = subprocess.run([sys.executable, "-B", "-c", crash], env=worker_env, timeout=40)
    assert exited.returncode == 17
    original = parent.attempts[0]
    ref = f"refs/physarum/verified/{original.id}"
    sha = git(settings.repository, "rev-parse", "--verify", ref).stdout.strip()
    assert git(settings.repository, "rev-parse", f"refs/heads/attempts/{original.id}").stdout.strip() == sha
    running = service.get("alice", parent.id).attempts[0]
    assert running.state == State.RUNNING and running.published_sha is None
    assert service.get("alice", child.id).state == State.WAITING
    assert service.claim() is None

    worker_cli("run", "--once")
    assert service.get("alice", parent.id).state == State.ABANDONED
    assert service.get("alice", child.id).state == State.SKIPPED
    assert service.get("alice", leaf.id).state == State.SKIPPED
    assert git(settings.repository, "rev-parse", ref).stdout.strip() == sha
    retry = service.retry("alice", parent.id, original.id).attempts[1]
    assert retry.state == State.READY and retry.id != original.id


def test_abandoned_attempt_cannot_replace_newer_git_artifacts(settings: Settings, service: TaskService) -> None:
    init_demo(settings)
    runner = GitRunner(settings)
    now = 1000.0
    scheduler = TaskService(settings.database, 30, lambda: now)
    task, _ = service.submit("alice", "parent", Submission(Recipe.ADD_COLUMN))
    child, _ = scheduler.submit("alice", "child", Submission(Recipe.ADD_ENDPOINT, (task.id,), task.id))
    old = scheduler.claim()
    assert old is not None
    assert not scheduler.complete(replace(old, claim_token="wrong-claim"), RunResult())

    def lose_claim_after_prepublication_check() -> bool:
        nonlocal now
        assert scheduler.renew(old)
        now += 30
        assert not scheduler.complete(old, RunResult())  # Expired even before recovery runs.
        restarted_worker = TaskService(settings.database, 30, lambda: now)
        assert restarted_worker.recover_expired() == 1
        assert restarted_worker.recover_expired() == 0
        assert restarted_worker.get("alice", child.id).state == State.SKIPPED
        with pytest.raises(Conflict, match="prerequisites first"):
            restarted_worker.retry("alice", child.id, child.attempts[0].id)
        retry = restarted_worker.retry("alice", task.id, old.attempt_id)
        assert retry.attempts[0].state == State.ABANDONED
        assert retry.attempts[1].id != old.attempt_id
        assert run_once(restarted_worker, runner)
        return True  # Simulate resuming the old worker after the last ownership check.

    stale = runner.run(old, lose_claim_after_prepublication_check)
    assert stale.published is not None
    assert not scheduler.complete(old, stale)
    winner = scheduler.get("alice", task.id).attempts[1]
    assert winner.state == State.SUCCEEDED and winner.published_sha != stale.published.sha
    assert git(settings.repository, "rev-parse", winner.branch_ref).stdout.strip() == winner.published_sha
    assert git(settings.repository, "rev-parse", winner.retained_ref).stdout.strip() == winner.published_sha
    assert git(settings.repository, "rev-parse", stale.published.retained_ref).stdout.strip() == stale.published.sha

    assert scheduler.get("alice", child.id).state == State.SKIPPED
    ready = scheduler.retry("alice", child.id, child.attempts[0].id)
    assert ready.state == State.READY and ready.attempts[1].base_sha == winner.published_sha
    assert run_once(scheduler, runner)
    successor = scheduler.get("alice", child.id).attempts[1]
    assert successor.state == State.SUCCEEDED

    # Even a fast-forward cannot overwrite an existing attempt branch in a create transaction.
    other_ref = "refs/heads/should-not-exist"
    rejected = git(settings.repository, "update-ref", "--stdin", "-z", check=False, input_text=(
        f"create {other_ref}\0{successor.published_sha}\0"
        f"create {winner.branch_ref}\0{successor.published_sha}\0"
    ))
    assert rejected.returncode != 0
    assert git(settings.repository, "rev-parse", winner.branch_ref).stdout.strip() == winner.published_sha
    assert git(settings.repository, "show-ref", "--verify", other_ref, check=False).returncode != 0
