import json
import sqlite3
from collections.abc import Callable
from time import time
from uuid import uuid4

from physarum.db import connect
from physarum.e5.config import ApprovalSettings
from physarum.e5.model import ActionError, ActionView, Claim, Decision, Proposal, ReviewRequired, State, Work, digest_for
from physarum.e5.store import Store


class ApprovalService:
    def __init__(self, settings: ApprovalSettings, clock: Callable[[], float] = time) -> None:
        self.settings = settings
        self.clock = clock

    def create(self, requester: str, key: str, proposal: Proposal) -> tuple[ActionView, bool]:
        if not key.strip() or len(key) > 128:
            raise ActionError(422, "Idempotency-Key must contain 1 to 128 characters")
        if proposal.scope not in self.settings.proposers.get(requester, ()):
            raise ActionError(403, "Principal cannot propose actions for this resource")
        canonical = proposal.canonical(requester)
        with connect(self.settings.database, write=True) as connection:
            store = Store(connection)
            now = self.clock()
            previous = store.replay(requester, key)
            if previous is not None:
                if previous["proposal"] != canonical:
                    raise ActionError(409, "Idempotency-Key was used for a different proposal")
                return self._view(previous, now), False
            action_id = str(uuid4())
            store.insert(action_id, requester, proposal.scope, key, canonical, digest_for(action_id, canonical),
                         now, now + self.settings.approval_seconds)
            return self._view(self._find(store, action_id), now), True

    def get(self, actor: str, action_id: str) -> ActionView:
        with connect(self.settings.database) as connection:
            row = self._visible(Store(connection), action_id, actor)
            return self._view(row, self.clock())

    def decide(self, actor: str, action_id: str, decision: Decision) -> ActionView:
        with connect(self.settings.database, write=True) as connection:
            store = Store(connection)
            row = self._visible(store, action_id, actor)
            now = self.clock()
            if actor == row["requester"] or row["scope"] not in self.settings.reviewers.get(actor, ()):
                raise ActionError(403, "This action requires a different, resource-scoped reviewer")
            if decision.review_digest != row["review_digest"] or self._proposal(row) is None:
                raise ActionError(409, "Review digest does not match the stored proposal")
            if row["reviewer"] == actor and row["decision"] == decision.decision:
                return self._view(row, now)
            if row["state"] != State.PENDING or row["expires_at"] <= now:
                raise ActionError(409, "Action is no longer awaiting a decision")
            store.decide(action_id, actor, decision.decision, decision.review_digest, now)
            return self._view(self._find(store, action_id), now)

    def cancel(self, actor: str, action_id: str) -> ActionView:
        with connect(self.settings.database, write=True) as connection:
            store = Store(connection)
            row = self._visible(store, action_id, actor)
            now = self.clock()
            if row["requester"] != actor:
                raise ActionError(403, "Only the requester can cancel the action")
            if row["state"] == State.CANCELLED:
                return self._view(row, now)
            if row["state"] not in (State.PENDING, State.READY) or row["expires_at"] <= now:
                raise ActionError(409, "Action can no longer be cancelled")
            store.cancel(action_id, now)
            return self._view(self._find(store, action_id), now)

    def claim(self) -> Claim | None:
        with connect(self.settings.database, write=True) as connection:
            now = self.clock()
            return Store(connection).claim(str(uuid4()), now, now + self.settings.lease_seconds)

    def renew(self, claim: Claim) -> bool:
        with connect(self.settings.database, write=True) as connection:
            now = self.clock()
            store = Store(connection)
            if store.running(claim, now) is None:
                return False
            store.renew(claim.action_id, now + self.settings.lease_seconds)
            return True

    def work(self, claim: Claim) -> Work | None:
        """Load and recheck the approved input while renewing the current lease."""
        with connect(self.settings.database, write=True) as connection:
            now = self.clock()
            store = Store(connection)
            row = store.running(claim, now)
            if row is None:
                return None
            proposal = self._proposal(row)
            if (proposal is None or row["decision"] != "approve" or row["reviewer"] in (None, row["requester"])
                    or row["approved_digest"] != row["review_digest"]
                    or row["decided_at"] is None
                    or not row["decided_at"] <= row["authorized_at"] < row["expires_at"]):
                raise ReviewRequired("Approval evidence or stored payload does not match the authorized action")
            store.renew(claim.action_id, now + self.settings.lease_seconds)
            return Work(proposal.payload, row["review_digest"], row["prepared_sha"])

    def record_prepared(self, claim: Claim, sha: str) -> bool:
        with connect(self.settings.database, write=True) as connection:
            store = Store(connection)
            row = store.running(claim, self.clock())
            if row is None or row["prepared_sha"] not in (None, sha):
                return False
            store.prepare(claim.action_id, sha)
            return True

    def finish(self, claim: Claim, state: State, *, reason: str | None = None,
               receipt: dict[str, str | int] | None = None) -> bool:
        if state not in (State.SUCCEEDED, State.FAILED, State.REVIEW_REQUIRED):
            raise ValueError("Expected a terminal execution state")
        if state == State.SUCCEEDED and not receipt:
            raise ValueError("Successful completion requires an effect receipt")
        with connect(self.settings.database, write=True) as connection:
            store = Store(connection)
            if store.running(claim, self.clock()) is None:
                return False
            store.complete(claim.action_id, state, reason, json.dumps(receipt) if receipt is not None else None)
            return True

    def defer(self, claim: Claim, reason: str) -> bool:
        with connect(self.settings.database, write=True) as connection:
            now = self.clock()
            store = Store(connection)
            if store.running(claim, now) is None:
                return False
            store.defer(claim.action_id, reason, now + self.settings.poll_seconds)
            return True

    @staticmethod
    def _find(store: Store, action_id: str) -> sqlite3.Row:
        row = store.action(action_id)
        if row is None:
            raise ActionError(404, "Action not found")
        return row

    def _visible(self, store: Store, action_id: str, actor: str) -> sqlite3.Row:
        row = self._find(store, action_id)
        if actor != row["requester"] and row["scope"] not in self.settings.reviewers.get(actor, ()):
            raise ActionError(404, "Action not found")
        return row

    @staticmethod
    def _proposal(row: sqlite3.Row) -> Proposal | None:
        canonical = row["proposal"]
        if digest_for(row["id"], canonical) != row["review_digest"]:
            return None
        try:
            proposal = Proposal.model_validate(json.loads(canonical)["proposal"])
        except (ValueError, KeyError, TypeError):
            return None
        if proposal.scope != row["scope"] or proposal.canonical(row["requester"]) != canonical:
            return None
        return proposal

    @classmethod
    def _view(cls, row: sqlite3.Row, now: float) -> ActionView:
        state = State(row["state"])
        if state in (State.PENDING, State.READY) and row["expires_at"] <= now:
            state = State.EXPIRED
        return ActionView(
            id=row["id"], requester=row["requester"], scope=row["scope"], state=state, proposal=cls._proposal(row),
            review_digest=row["review_digest"], expires_at=row["expires_at"], reviewer=row["reviewer"],
            decision=row["decision"], decided_at=row["decided_at"], authorized_at=row["authorized_at"],
            attempts=row["attempts"], prepared_sha=row["prepared_sha"],
            receipt=json.loads(row["receipt"]) if row["receipt"] else None, reason=row["reason"],
        )
