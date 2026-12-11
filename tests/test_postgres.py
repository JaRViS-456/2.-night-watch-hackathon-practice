import asyncio
import os
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from night_watch.contracts import ApiError
from test_domain import DELIVERIES, start, transfer


TEST_DSN = os.getenv("NIGHT_WATCH_TEST_POSTGRES_DSN")
SCHEMA = Path(__file__).parents[1] / "night_watch" / "postgres_schema.sql"


def test_startup_checkout_timeout_does_not_change_normal_checkout():
    from night_watch.postgres_storage import PostgresStore

    with patch("night_watch.postgres_storage.ConnectionPool") as pool_factory:
        store = PostgresStore("dbname=unused")

    assert pool_factory.call_args.kwargs["timeout"] == 1

    store.initialize()
    store.pool.open.assert_called_once_with()
    store.pool.connection.assert_called_once_with(timeout=5)

    store.pool.connection.reset_mock()
    with store.connection():
        pass
    store.pool.connection.assert_called_once_with(timeout=None)


@skipUnless(TEST_DSN, "NIGHT_WATCH_TEST_POSTGRES_DSN is unset")
class PostgresTests(IsolatedAsyncioTestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql

        from night_watch.postgres_storage import PostgresStore

        schema_name = "night_watch_test_" + uuid4().hex
        self.schema_name = schema_name
        schema = sql.Identifier(schema_name)
        admin = self.enterContext(psycopg.connect(TEST_DSN, autocommit=True))
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        with admin.transaction():
            admin.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
            admin.execute(SCHEMA.read_text(encoding="utf-8"))
        self.stores = [PostgresStore(TEST_DSN, schema=schema_name) for _ in range(2)]
        for store in self.stores:
            self.addCleanup(store.close)
            store.initialize()

    async def test_search_path_is_transaction_local(self):
        from psycopg.errors import DivisionByZero

        store = self.stores[0]
        with store.connection() as conn:
            self.assertEqual(conn.execute("SELECT current_schema()").fetchone(), (self.schema_name,))
        with store.pool.connection() as conn:
            self.assertNotIn(self.schema_name, conn.execute("SHOW search_path").fetchone()[0])

        with self.assertRaises(DivisionByZero):
            with store.connection() as conn:
                self.assertEqual(conn.execute("SELECT current_schema()").fetchone(), (self.schema_name,))
                conn.execute("SELECT 1 / 0")
        with store.pool.connection() as conn:
            self.assertNotIn(self.schema_name, conn.execute("SHOW search_path").fetchone()[0])

    async def test_concurrent_session_start_replays_one_result(self):
        answers = await asyncio.gather(*(asyncio.to_thread(store.admit, start()) for store in self.stores))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0].reply.body["decision"], "ACK")

    async def test_pending_duplicate_preserves_admission_and_rejects_conflict(self):
        one, two = self.stores
        one.admit(start())
        payment = transfer(3, 25)
        first = one.admit(payment)
        with one.connection() as conn:
            admitted, = conn.execute("SELECT admitted_at FROM deliveries WHERE receipt = %s",
                                     (first.receipt,)).fetchone()
        self.assertEqual(two.admit(payment), first)
        with two.connection() as conn:
            self.assertEqual(conn.execute("SELECT admitted_at FROM deliveries WHERE receipt = %s",
                                          (first.receipt,)).fetchone(), (admitted,))
        with self.assertRaises(ApiError) as error:
            two.admit(transfer(3, 26))
        self.assertEqual(error.exception.reply.body, {"error": "PAYLOAD_MISMATCH"})

    async def test_failed_reply_write_rolls_back_ledger_and_keeps_pending_receipt(self):
        from psycopg.errors import CheckViolation

        one, two = self.stores
        one.admit(start())
        payment = transfer(2, 35)
        delivery = one.admit(payment)
        with one.connection() as conn:
            conn.execute(
                "ALTER TABLE deliveries ADD CONSTRAINT fail_reply CHECK (seq <> 2 OR outcome <> 'committed')"
            )

        with self.assertRaises(CheckViolation):
            one.advance(payment["session_id"], delivery.receipt)
        self.assertEqual(two.admit(payment), delivery)
        with two.connection() as conn:
            conn.execute("ALTER TABLE deliveries DROP CONSTRAINT fail_reply")
        two.advance(payment["session_id"], delivery.receipt)
        reply = one.admit(payment).reply
        self.assertEqual(reply.body["balance_after"], 65)
        self.assertEqual(two.admit(payment).reply, reply)

    async def test_gap_filled_by_other_instance_and_original_caller_can_disappear(self):
        from night_watch.postgres_sequencing import PostgresSequencer

        one, two = self.stores
        first, second = (PostgresSequencer(store) for store in self.stores)
        await first.submit(start(gap=1500))
        high = transfer(3, 20)
        admitted = one.admit(high)
        self.assertIsNone(one.advance("domain", admitted.receipt).reply)
        one.close()
        low = await second.submit(transfer(2, 30))
        self.assertEqual(low.body["balance_after"], 70)
        result = await second.submit(high)
        self.assertEqual(result.body["balance_after"], 50)
        self.assertEqual((await second.submit(high)), result)

    async def test_gap_expiry_only_selects_receipts_admitted_by_deadline(self):
        one, two = self.stores
        one.admit(start(gap=200))
        high = one.admit(transfer(5, 30))
        # Move the first admission into the past without depending on wall-clock sleep precision.
        with one.connection() as conn:
            conn.execute("UPDATE deliveries SET admitted_at = clock_timestamp() - interval '1 second' WHERE receipt = %s",
                         (high.receipt,))
        late = two.admit(transfer(3, 20))
        advanced = two.advance("domain", late.receipt)
        self.assertEqual((advanced.reply.status, advanced.reply.body), (409, {"error": "STALE_SEQ"}))
        self.assertEqual(one.advance("domain", high.receipt).reply.body["balance_after"], 70)

    async def test_rejected_pending_receipt_stays_readable_after_corrected_request(self):
        one, two = self.stores
        one.admit(start(gap=1500))
        bad = one.admit(transfer(3, 20))
        later = transfer(4, 30)
        low = two.admit({**later, "seq": 2})
        two.advance("domain", low.receipt)
        rejected = one.advance("domain", bad.receipt).reply
        self.assertEqual((rejected.status, rejected.body), (400, {"error": "INVALID_FIELD"}))
        corrected = two.admit({**transfer(5, 20), "seq": 3})
        result = two.advance("domain", corrected.receipt).reply
        self.assertEqual(result.body["balance_after"], 50)
        self.assertNotEqual(bad.receipt, corrected.receipt)
        self.assertEqual(one.advance("domain", bad.receipt).reply, rejected)

    async def test_exact_night_zero_across_two_instances(self):
        from night_watch.postgres_sequencing import PostgresSequencer

        one, two = self.stores
        first, second = (PostgresSequencer(store) for store in self.stores)

        async def check(seq, sequencer):
            delivery = DELIVERIES[seq]
            reply = await sequencer.submit(delivery["event"])
            self.assertEqual((reply.status, reply.body), (delivery["status"], delivery["body"]))

        await check(1, first)
        await check(2, second)
        self.assertIsNone(one.admit(DELIVERIES[4]["event"]).reply)
        await asyncio.gather(check(4, first), check(3, second))
        for seq in (5, 6, 7):
            await check(seq, first)
        await check(6, second)
