from pathlib import Path

from physarum.db import connect
from physarum.e5.model import DefinitiveFailure, Refund, ReviewRequired


def initialize(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    with connect(database, write=True) as connection:
        connection.execute("""CREATE TABLE IF NOT EXISTS charges (
            id TEXT PRIMARY KEY, account_id TEXT NOT NULL, currency TEXT NOT NULL, amount_minor INTEGER NOT NULL
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS refunds (
            action_id TEXT PRIMARY KEY, digest TEXT NOT NULL, charge_id TEXT NOT NULL, account_id TEXT NOT NULL,
            currency TEXT NOT NULL, amount_minor INTEGER NOT NULL, decline_reason TEXT
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS refunds_by_charge ON refunds(charge_id)")
        connection.execute("INSERT OR IGNORE INTO charges VALUES ('charge-001', 'demo-account', 'USD', 100000)")


class RefundProvider:
    """A separate SQLite ledger with provider-side idempotency and balance enforcement."""

    def __init__(self, database: Path) -> None:
        self.database = database

    def refund(self, action_id: str, payload: Refund, digest: str) -> dict[str, str | int]:
        fields = (digest, payload.charge_id, payload.account_id, payload.currency, payload.amount_minor)
        with connect(self.database, write=True) as connection:
            prior = connection.execute(
                """SELECT digest, charge_id, account_id, currency, amount_minor, decline_reason
                   FROM refunds WHERE action_id = ?""", (action_id,),
            ).fetchone()
            if prior is not None:
                if tuple(prior)[:-1] != fields:
                    raise ReviewRequired("Provider idempotency key is bound to different inputs")
                decline = prior["decline_reason"]
            else:
                charge = connection.execute(
                    "SELECT * FROM charges WHERE id = ?", (payload.charge_id,),
                ).fetchone()
                decline = None
                if charge is None or (charge["account_id"], charge["currency"]) != (payload.account_id, payload.currency):
                    decline = "Charge, account and currency do not match"
                else:
                    refunded = connection.execute(
                        "SELECT COALESCE(SUM(amount_minor), 0) FROM refunds WHERE charge_id = ? AND decline_reason IS NULL",
                        (payload.charge_id,),
                    ).fetchone()[0]
                    if payload.amount_minor > charge["amount_minor"] - refunded:
                        decline = "Refund exceeds the remaining refundable balance"
                connection.execute("INSERT INTO refunds VALUES (?, ?, ?, ?, ?, ?, ?)", (action_id, *fields, decline))

        if decline is not None:
            raise DefinitiveFailure(decline)
        return {"refund_id": f"refund-{action_id}", "charge_id": payload.charge_id,
                "currency": payload.currency, "amount_minor": payload.amount_minor}
