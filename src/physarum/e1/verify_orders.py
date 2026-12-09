"""Worker-owned checks against an orders demo checkout."""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestSuite, TextTestRunner


PASS_RECEIPT = "Orders verification completed"


class OrdersChecks(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory(dir=Path.cwd()))
        self.database = Path(directory) / "orders.sqlite3"
        create_app = run_path(str(Path.cwd() / "orders.py"))["create_app"]
        self.app = create_app(self.database)

    def test_new_orders_use_default(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO orders (id) VALUES (1)")
            row = connection.execute("SELECT delivery_status FROM orders WHERE id = 1").fetchone()
            self.assertEqual(row, ("pending",))

    def test_migrates_existing_orders(self) -> None:
        migrations = Path.cwd() / "migrations"
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript((migrations / "001_create_orders.sql").read_text(encoding="utf-8"))
            connection.execute("INSERT INTO orders (id) VALUES (42)")
            connection.executescript((migrations / "002_add_delivery_status.sql").read_text(encoding="utf-8"))
            row = connection.execute("SELECT id, delivery_status FROM orders").fetchone()
            self.assertEqual(row, (42, "pending"))

    async def test_delivery_endpoint_reads_new_column(self) -> None:
        from httpx import ASGITransport, AsyncClient

        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO orders (id, delivery_status) VALUES (1, 'shipped')")
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://orders.test") as client:
            response = await client.get("/orders/1/delivery")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"delivery_status": "shipped"})
            self.assertEqual((await client.get("/orders/2/delivery")).status_code, 404)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", action="store_true")
    options = parser.parse_args()
    names = ["test_new_orders_use_default", "test_migrates_existing_orders"]
    if options.endpoint:
        names.append("test_delivery_endpoint_reads_new_column")
    suite = TestSuite(OrdersChecks(name) for name in names)
    result = TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful() and result.testsRun == len(names) and not result.skipped:
        print(PASS_RECEIPT)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
