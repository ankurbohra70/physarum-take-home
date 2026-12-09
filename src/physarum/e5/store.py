import sqlite3
from pathlib import Path

from physarum.db import connect
from physarum.e5.model import Claim, State


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database, write=True) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS approval_actions (
            id TEXT PRIMARY KEY,
            requester TEXT NOT NULL,
            scope TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            proposal TEXT NOT NULL,
            review_digest TEXT NOT NULL,
            state TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            reviewer TEXT,
            decision TEXT,
            decided_at REAL,
            approved_digest TEXT,
            authorized_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0,
            claim_token TEXT,
            lease_until REAL,
            prepared_sha TEXT,
            receipt TEXT,
            reason TEXT,
            UNIQUE (requester, idempotency_key),
            CHECK (state IN ('PENDING', 'READY', 'EXECUTING', 'SUCCEEDED', 'FAILED',
                             'DENIED', 'EXPIRED', 'CANCELLED', 'REVIEW_REQUIRED')),
            CHECK (state <> 'EXECUTING' OR (authorized_at IS NOT NULL AND lease_until IS NOT NULL))
        )""")
        connection.execute("""CREATE INDEX IF NOT EXISTS e5_pending_expiry
            ON approval_actions(expires_at) WHERE state IN ('PENDING', 'READY')""")
        connection.execute("""CREATE INDEX IF NOT EXISTS e5_worker_queue
            ON approval_actions(state, lease_until, created_at) WHERE state IN ('READY', 'EXECUTING')""")


class Store:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def action(self, action_id: str) -> sqlite3.Row | None:
        return self.connection.execute("SELECT * FROM approval_actions WHERE id = ?", (action_id,)).fetchone()

    def replay(self, requester: str, key: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM approval_actions WHERE requester = ? AND idempotency_key = ?", (requester, key),
        ).fetchone()

    def insert(self, action_id: str, requester: str, scope: str, key: str, proposal: str,
               digest: str, now: float, deadline: float) -> None:
        self.connection.execute(
            """INSERT INTO approval_actions (id, requester, scope, idempotency_key, proposal,
                      review_digest, state, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
            (action_id, requester, scope, key, proposal, digest, now, deadline),
        )

    def decide(self, action_id: str, reviewer: str, decision: str, digest: str, now: float) -> None:
        state = State.READY if decision == "approve" else State.DENIED
        self.connection.execute(
            """UPDATE approval_actions SET state = ?, reviewer = ?, decision = ?, decided_at = ?, approved_digest = ?
               WHERE id = ? AND state = 'PENDING' AND expires_at > ?""",
            (state, reviewer, decision, now, digest if state == State.READY else None, action_id, now),
        )

    def cancel(self, action_id: str, now: float) -> None:
        self.connection.execute(
            """UPDATE approval_actions SET state = 'CANCELLED' WHERE id = ?
               AND state IN ('PENDING', 'READY') AND expires_at > ?""", (action_id, now),
        )

    def claim(self, token: str, now: float, lease_until: float) -> Claim | None:
        self.connection.execute(
            """UPDATE approval_actions SET state = 'EXPIRED'
               WHERE state IN ('PENDING', 'READY') AND expires_at <= ?""", (now,),
        )
        ready = self.connection.execute(
            """SELECT id FROM approval_actions WHERE state = 'READY'
               OR (state = 'EXECUTING' AND lease_until <= ?) ORDER BY created_at, id LIMIT 1""", (now,),
        ).fetchone()
        if ready is None:
            return None
        # This runs inside BEGIN IMMEDIATE, serialized with decision, cancellation and lease renewal.
        self.connection.execute(
            """UPDATE approval_actions SET state = 'EXECUTING', authorized_at = COALESCE(authorized_at, ?),
               attempts = attempts + 1, claim_token = ?, lease_until = ? WHERE id = ?""",
            (now, token, lease_until, ready["id"]),
        )
        return Claim(ready["id"], token)

    def running(self, claim: Claim, now: float) -> sqlite3.Row | None:
        return self.connection.execute(
            """SELECT * FROM approval_actions WHERE id = ? AND claim_token = ?
               AND state = 'EXECUTING' AND lease_until > ?""", (claim.action_id, claim.token, now),
        ).fetchone()

    def renew(self, action_id: str, lease_until: float) -> None:
        self.connection.execute("UPDATE approval_actions SET lease_until = ? WHERE id = ?", (lease_until, action_id))

    def prepare(self, action_id: str, sha: str) -> None:
        self.connection.execute(
            "UPDATE approval_actions SET prepared_sha = ? WHERE id = ? AND prepared_sha IS NULL", (sha, action_id),
        )

    def complete(self, action_id: str, state: State, reason: str | None, receipt: str | None) -> None:
        self.connection.execute(
            """UPDATE approval_actions SET state = ?, reason = ?, receipt = ?, claim_token = NULL, lease_until = NULL
               WHERE id = ?""", (state, reason, receipt, action_id),
        )

    def defer(self, action_id: str, reason: str, retry_at: float) -> None:
        self.connection.execute(
            "UPDATE approval_actions SET reason = ?, claim_token = NULL, lease_until = ? WHERE id = ?",
            (reason, retry_at, action_id),
        )
