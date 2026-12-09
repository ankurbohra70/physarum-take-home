import hashlib
import json
import sqlite3
from collections import deque
from collections.abc import Callable, Iterable
from pathlib import Path
from time import time
from uuid import uuid4

from physarum.db import connect
from physarum.e1.model import (
    ACTIVE_STATES, UNSUCCESSFUL_STATES, AttemptView, ClaimedAttempt, Conflict,
    InvalidSubmission, PublishedCommit, Recipe, RunResult, State, Submission, TaskNotFound, TaskView,
)
from physarum.e1.store import Store


class TaskService:
    def __init__(self, database: Path, lease_seconds: float, clock: Callable[[], float] = time) -> None:
        self.database = database
        self.lease_seconds = lease_seconds
        self.clock = clock

    def submit(self, owner: str, key: str, submission: Submission) -> tuple[TaskView, bool]:
        if not key.strip() or len(key) > 128:
            raise InvalidSubmission("Idempotency-Key must contain 1 to 128 characters")
        parents = tuple(sorted(submission.depends_on))
        if len(set(parents)) != len(parents):
            raise InvalidSubmission("depends_on contains duplicate tasks")
        if submission.base_from is not None and submission.base_from not in parents:
            raise InvalidSubmission("base_from must be one of depends_on")
        request = json.dumps([submission.recipe, parents, submission.base_from])
        request_hash = hashlib.sha256(request.encode()).hexdigest()

        with connect(self.database, write=True) as connection:
            store = Store(connection)
            existing = store.submission(owner, key)
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise Conflict("Idempotency-Key was used for a different submission")
                return self._view(store, existing), False

            # Parents must predate the new task and edges are immutable. Every edge points backward.
            for parent_id in parents:
                self._owned_task(store, owner, parent_id)
            task_id = str(uuid4())
            store.insert_task(task_id, owner, key, request_hash, submission.recipe, submission.base_from, parents)
            task = self._owned_task(store, owner, task_id)
            self._new_attempt(store, task, 1)
            return self._view(store, task), True

    def get(self, owner: str, task_id: str) -> TaskView:
        with connect(self.database) as connection:
            store = Store(connection)
            return self._view(store, self._owned_task(store, owner, task_id))

    def cancel(self, owner: str, task_id: str, attempt_id: str) -> TaskView:
        with connect(self.database, write=True) as connection:
            store = Store(connection)
            task = self._owned_task(store, owner, task_id)
            current = store.attempt_history(task_id)[-1]
            if current["id"] != attempt_id:
                raise Conflict("Attempt is no longer current")
            if current["state"] == State.CANCELLED:
                return self._view(store, task)
            if current["state"] not in ACTIVE_STATES:
                raise Conflict("Only a waiting, ready or running task can be cancelled")
            store.cancel(current["id"])
            self._reconcile_children(store, [task_id], self.clock())
            return self._view(store, task)

    def retry(self, owner: str, task_id: str, attempt_id: str) -> TaskView:
        with connect(self.database, write=True) as connection:
            store = Store(connection)
            task = self._owned_task(store, owner, task_id)
            current = store.attempt_history(task_id)[-1]
            if current["id"] != attempt_id:
                raise Conflict("Attempt is no longer current")
            if current["state"] not in UNSUCCESSFUL_STATES:
                raise Conflict("Only an unsuccessful task can be retried")
            if any(parent["state"] in UNSUCCESSFUL_STATES for parent in store.prerequisites(task_id)):
                raise Conflict("Retry unsuccessful prerequisites first")
            self._new_attempt(store, task, current["number"] + 1)
            return self._view(store, task)

    def claim(self) -> ClaimedAttempt | None:
        with connect(self.database, write=True) as connection:
            token = str(uuid4())
            attempt = Store(connection).claim_next(token, self.clock() + self.lease_seconds)
            if attempt is None:
                return None
            return ClaimedAttempt(
                attempt["task_id"], attempt["id"], token, Recipe(attempt["recipe"]), attempt["base_sha"],
            )

    def renew(self, claim: ClaimedAttempt) -> bool:
        with connect(self.database, write=True) as connection:
            now = self.clock()
            return Store(connection).renew(claim, now, now + self.lease_seconds)

    def complete(self, claim: ClaimedAttempt, result: RunResult) -> bool:
        with connect(self.database, write=True) as connection:
            store = Store(connection)
            now = self.clock()
            attempt = store.running_claim(claim, now)
            if attempt is None:
                return False

            published = result.published
            reason = result.error
            if reason is None and (not result.started_sha or (
                attempt["base_sha"] is not None and result.started_sha != attempt["base_sha"]
            )):
                reason = "Worker did not start from the required Git base"
            if reason is None and (published is None or not published.sha
                                   or published != PublishedCommit.for_attempt(claim.attempt_id, published.sha)
                                   or result.checks_passed is not True or result.checked_sha != published.sha):
                reason = "Success requires a published attempt commit with passing checks on that exact SHA"

            state = State.SUCCEEDED if reason is None else State.FAILED
            store.finish(attempt["id"], state, result, published if state == State.SUCCEEDED else None, reason)
            self._reconcile_children(store, [claim.task_id], now)
            return True

    def recover_expired(self) -> int:
        with connect(self.database, write=True) as connection:
            store = Store(connection)
            now = self.clock()
            abandoned = store.abandon_expired(now)
            self._reconcile_children(store, abandoned, now)
            return len(abandoned)

    def _new_attempt(self, store: Store, task: sqlite3.Row, number: int) -> None:
        attempt_id = str(uuid4())
        store.insert_attempt(task["id"], number, attempt_id)
        self._evaluate(store, task["id"], attempt_id, task["base_from"], self.clock())

    def _reconcile_children(self, store: Store, parent_ids: Iterable[str], now: float) -> None:
        pending = deque(parent_ids)
        while pending:
            for child in store.waiting_children(pending.popleft()):
                if self._evaluate(store, child["task_id"], child["attempt_id"], child["base_from"], now):
                    pending.append(child["task_id"])

    @staticmethod
    def _evaluate(store: Store, task_id: str, attempt_id: str, base_from: str | None, now: float) -> bool:
        """Transition a waiting attempt and report whether a skip needs propagation."""
        parents = store.prerequisites(task_id)
        for parent in parents:
            if parent["state"] in UNSUCCESSFUL_STATES:
                return store.skip(attempt_id, parent["task_id"], f"Prerequisite is {parent['state']}")
        if all(parent["state"] == State.SUCCEEDED for parent in parents):
            base = next((parent for parent in parents if parent["task_id"] == base_from), None)
            store.ready(attempt_id, now, base["published_sha"] if base else None)
        return False

    @staticmethod
    def _owned_task(store: Store, owner: str, task_id: str) -> sqlite3.Row:
        task = store.task(task_id)
        if task is None or task["owner"] != owner:
            raise TaskNotFound("Task not found")
        return task

    @staticmethod
    def _view(store: Store, task: sqlite3.Row) -> TaskView:
        attempts = [
            AttemptView(
                id=row["id"], number=row["number"], state=State(row["state"]), base_sha=row["base_sha"],
                started_sha=row["started_sha"], published_sha=row["published_sha"], branch_ref=row["branch_ref"],
                retained_ref=row["retained_ref"], checked_sha=row["checked_sha"],
                checks_passed=bool(row["checks_passed"]) if row["checks_passed"] is not None else None,
                reason=row["reason"], blocked_by=row["blocked_by"],
            )
            for row in store.attempt_history(task["id"])
        ]
        return TaskView(
            task["id"], Recipe(task["recipe"]), attempts[-1].state,
            [parent["task_id"] for parent in store.prerequisites(task["id"])], task["base_from"], attempts,
        )
