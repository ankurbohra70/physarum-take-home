import sqlite3
from pathlib import Path

from physarum.db import connect
from physarum.e1.model import ClaimedAttempt, PublishedCommit, RunResult, State


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        recipe TEXT NOT NULL,
        base_from TEXT REFERENCES tasks(id),
        current_attempt INTEGER NOT NULL DEFAULT 1,
        UNIQUE (owner, idempotency_key)
    )""",
    """CREATE TABLE IF NOT EXISTS dependencies (
        child_id TEXT NOT NULL REFERENCES tasks(id),
        parent_id TEXT NOT NULL REFERENCES tasks(id),
        PRIMARY KEY (child_id, parent_id),
        CHECK (child_id <> parent_id)
    )""",
    "CREATE INDEX IF NOT EXISTS dependents ON dependencies(parent_id, child_id)",
    """CREATE TABLE IF NOT EXISTS attempts (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        number INTEGER NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'WAITING', 'READY', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED', 'ABANDONED', 'SKIPPED'
        )),
        ready_at REAL,
        claim_token TEXT,
        lease_until REAL,
        base_sha TEXT,
        started_sha TEXT,
        published_sha TEXT,
        branch_ref TEXT,
        retained_ref TEXT,
        checked_sha TEXT,
        checks_passed INTEGER CHECK (checks_passed IN (0, 1)),
        reason TEXT,
        blocked_by TEXT REFERENCES tasks(id),
        UNIQUE (task_id, number),
        CHECK (state <> 'RUNNING' OR (claim_token IS NOT NULL AND lease_until IS NOT NULL)),
        CHECK (state <> 'SUCCEEDED' OR (
            started_sha IS NOT NULL AND published_sha IS NOT NULL AND checked_sha IS published_sha
            AND checks_passed IS 1 AND branch_ref IS NOT NULL AND retained_ref IS NOT NULL
            AND (base_sha IS NULL OR started_sha = base_sha)
        ))
    )""",
    "CREATE INDEX IF NOT EXISTS ready_attempts ON attempts(ready_at, id) WHERE state = 'READY'",
    "CREATE INDEX IF NOT EXISTS expired_attempts ON attempts(lease_until) WHERE state = 'RUNNING'",
)


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database, write=True) as connection:
        for statement in SCHEMA:
            connection.execute(statement)


class Store:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def task(self, task_id: str) -> sqlite3.Row | None:
        return self.connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    def submission(self, owner: str, key: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM tasks WHERE owner = ? AND idempotency_key = ?", (owner, key)
        ).fetchone()

    def insert_task(
        self, task_id: str, owner: str, key: str, request_hash: str,
        recipe: str, base_from: str | None, depends_on: tuple[str, ...],
    ) -> None:
        self.connection.execute(
            """INSERT INTO tasks (id, owner, idempotency_key, request_hash, recipe, base_from)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (task_id, owner, key, request_hash, recipe, base_from),
        )
        self.connection.executemany(
            "INSERT INTO dependencies (child_id, parent_id) VALUES (?, ?)",
            ((task_id, parent_id) for parent_id in depends_on),
        )

    def insert_attempt(self, task_id: str, number: int, attempt_id: str) -> None:
        self.connection.execute(
            "INSERT INTO attempts (id, task_id, number, state) VALUES (?, ?, ?, 'WAITING')",
            (attempt_id, task_id, number),
        )
        self.connection.execute("UPDATE tasks SET current_attempt = ? WHERE id = ?", (number, task_id))

    def attempt_history(self, task_id: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            "SELECT * FROM attempts WHERE task_id = ? ORDER BY number", (task_id,)
        ).fetchall()

    def prerequisites(self, task_id: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            """SELECT a.* FROM dependencies d JOIN tasks t ON t.id = d.parent_id
               JOIN attempts a ON a.task_id = t.id AND a.number = t.current_attempt
               WHERE d.child_id = ? ORDER BY d.parent_id""",
            (task_id,),
        ).fetchall()

    def waiting_children(self, parent_id: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            """SELECT t.id AS task_id, t.base_from, a.id AS attempt_id
               FROM dependencies d JOIN tasks t ON t.id = d.child_id
               JOIN attempts a ON a.task_id = t.id AND a.number = t.current_attempt
               WHERE d.parent_id = ? AND a.state = 'WAITING' ORDER BY t.id""",
            (parent_id,),
        ).fetchall()

    def ready(self, attempt_id: str, now: float, base_sha: str | None) -> None:
        self.connection.execute(
            """UPDATE attempts SET state = 'READY', ready_at = ?, base_sha = ?
               WHERE id = ? AND state = 'WAITING'""",
            (now, base_sha, attempt_id),
        )

    def skip(self, attempt_id: str, parent_id: str, reason: str) -> bool:
        return self.connection.execute(
            """UPDATE attempts SET state = 'SKIPPED', blocked_by = ?, reason = ?
               WHERE id = ? AND state = 'WAITING'""",
            (parent_id, reason, attempt_id),
        ).rowcount == 1

    def claim_next(self, token: str, lease_until: float) -> sqlite3.Row | None:
        attempt = self.connection.execute(
            """SELECT a.*, t.recipe FROM attempts a JOIN tasks t ON t.id = a.task_id
               WHERE a.state = 'READY' AND a.number = t.current_attempt
               ORDER BY a.ready_at, a.id LIMIT 1"""
        ).fetchone()
        if attempt is None:
            return None
        claimed = self.connection.execute(
            """UPDATE attempts SET state = 'RUNNING', claim_token = ?, lease_until = ?
               WHERE id = ? AND state = 'READY'""",
            (token, lease_until, attempt["id"]),
        ).rowcount == 1
        return attempt if claimed else None

    def running_claim(self, claim: ClaimedAttempt, now: float) -> sqlite3.Row | None:
        return self.connection.execute(
            """SELECT a.* FROM attempts a JOIN tasks t ON t.id = a.task_id
               WHERE t.id = ? AND a.id = ? AND a.number = t.current_attempt
               AND a.state = 'RUNNING' AND a.claim_token = ? AND a.lease_until > ?""",
            (claim.task_id, claim.attempt_id, claim.claim_token, now),
        ).fetchone()

    def renew(self, claim: ClaimedAttempt, now: float, lease_until: float) -> bool:
        return self.connection.execute(
            """UPDATE attempts SET lease_until = ? WHERE id = ? AND task_id = ?
               AND state = 'RUNNING' AND claim_token = ? AND lease_until > ?""",
            (lease_until, claim.attempt_id, claim.task_id, claim.claim_token, now),
        ).rowcount == 1

    def finish(
        self, attempt_id: str, state: State, result: RunResult, published: PublishedCommit | None,
        reason: str | None,
    ) -> None:
        self.connection.execute(
            """UPDATE attempts SET state = ?, started_sha = ?, published_sha = ?, branch_ref = ?,
               retained_ref = ?, checked_sha = ?, checks_passed = ?, reason = ?,
               claim_token = NULL, lease_until = NULL WHERE id = ?""",
            (state, result.started_sha, published.sha if published else None,
             published.branch_ref if published else None, published.retained_ref if published else None,
             result.checked_sha, result.checks_passed, reason, attempt_id),
        )

    def cancel(self, attempt_id: str) -> None:
        self.connection.execute(
            """UPDATE attempts SET state = 'CANCELLED', reason = 'Cancelled by task owner',
               claim_token = NULL, lease_until = NULL WHERE id = ?""",
            (attempt_id,),
        )

    def abandon_expired(self, now: float) -> list[str]:
        rows = self.connection.execute(
            """UPDATE attempts SET state = 'ABANDONED', reason = 'Worker lease expired',
               claim_token = NULL, lease_until = NULL
               WHERE state = 'RUNNING' AND lease_until <= ? RETURNING task_id""",
            (now,),
        ).fetchall()
        return [row["task_id"] for row in rows]
