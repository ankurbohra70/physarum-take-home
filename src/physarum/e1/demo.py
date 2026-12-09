from pathlib import Path
from textwrap import dedent, indent

from physarum.e1.model import Recipe


ORDERS_APP = """\
from contextlib import closing
from pathlib import Path
import sqlite3

from fastapi import FastAPI, HTTPException


def create_app(database: Path) -> FastAPI:
    migrations = Path(__file__).with_name("migrations")
    with closing(sqlite3.connect(database)) as connection:
        for migration in sorted(migrations.glob("*.sql")):
            connection.executescript(migration.read_text(encoding="utf-8"))

    app = FastAPI()
    return app
"""

ENDPOINT = dedent('''\
    @app.get("/orders/{order_id}/delivery")
    def delivery(order_id: int) -> dict[str, str]:
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute(
                "SELECT delivery_status FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found")
        return {"delivery_status": row[0]}
''')

def seed(workspace: Path) -> None:
    migrations = workspace / "migrations"
    migrations.mkdir()
    (migrations / "001_create_orders.sql").write_text(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
    )
    (workspace / "orders.py").write_text(ORDERS_APP, encoding="utf-8")


def apply_recipe(workspace: Path, recipe: Recipe) -> None:
    if recipe == Recipe.ADD_COLUMN:
        (workspace / "migrations" / "002_add_delivery_status.sql").write_text(
            "ALTER TABLE orders ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending';\n",
            encoding="utf-8",
        )
    else:
        app = workspace / "orders.py"
        route = indent(ENDPOINT, "    ")
        source = app.read_text(encoding="utf-8")
        app.write_text(source.replace("    return app", f"\n{route}    return app"), encoding="utf-8")
