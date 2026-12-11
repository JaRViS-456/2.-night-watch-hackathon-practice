"""Dependency-free checks for the engine below the FastAPI boundary."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from night_watch.compiler import compile_rule
from night_watch.contracts import ApiError
from night_watch.evaluator import compare
from night_watch.features import Facts
from night_watch.sequencing import Pending, Sequencer
from night_watch.storage import SQLiteStore, encode


FIXTURE = json.loads((Path(__file__).parents[1] / "spec" / "Night_Watch_Night_0.json").read_text(encoding="utf-8"))
DELIVERIES = {row["event"]["seq"]: row for row in FIXTURE["deliveries"]}
ORIGIN = datetime.fromisoformat(DELIVERIES[1]["event"]["ts"])


def event(seq, kind, session="domain", **fields):
    ts = (ORIGIN + timedelta(seconds=seq)).isoformat()
    return {"session_id": session, "seq": seq, "type": kind, "ts": ts, "received_at": ts, **fields}


def start(session="domain", *, gap=200, default="APPROVE"):
    return event(1, "SESSION_START", session, config={
        "night_start": ORIGIN.isoformat(),
        "night_end": (ORIGIN + timedelta(hours=4)).isoformat(),
        "hold_capacity_per_hour": 1,
        "gap_timeout_ms": gap,
        "accounts": [
            {"account_id": "A-113", "customer_id": "C-113", "balance": 100},
            {"account_id": "A-200", "customer_id": "C-200", "balance": 0},
        ],
        "rules": {"version": "empty", "default": {"decision": default, "reason": "NONE"}, "rules": []},
    })


def transfer(seq, amount, session="domain", *, destination="X-1"):
    example = DELIVERIES[6]["event"]
    payee = {**example["counterparty"], "account_id": destination}
    return event(seq, "TRANSFER", session, customer=deepcopy(example["customer"]), account_id="A-113",
                 amount=amount, rail="INTERNAL" if destination.startswith("A-") else "NPSB",
                 device_id="D-1", geo="Dhaka", counterparty=payee)


class SQLiteDomainTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = str(Path(directory) / "bank.sqlite3")
        self.store = SQLiteStore(self.path)
        self.store.initialize()
        self.engine = Sequencer(self.store)

    async def submit(self, delivery, expected_status=200):
        answer = await self.engine.submit(delivery)
        self.assertEqual(answer.status, expected_status, answer.body)
        return answer.body

    async def assert_error(self, delivery, status, code):
        try:
            answer = await self.engine.submit(delivery)
        except ApiError as exc:
            answer = exc.reply
        self.assertEqual((answer.status, answer.body), (status, {"error": code}))

    async def test_fixture_reverse_wave_and_restarted_replay(self):
        async def replay(seq):
            row = DELIVERIES[seq]
            self.assertEqual(await self.submit(row["event"], row["status"]), row["body"])

        await replay(1)
        await replay(2)
        high, low = FIXTURE["waves"][0]["order"]
        buffered = asyncio.create_task(replay(high))
        await asyncio.sleep(0.02)
        self.assertFalse(buffered.done())
        await replay(low)
        await buffered
        for seq in (5, 6, 7):
            await replay(seq)
        self.engine = Sequencer(SQLiteStore(self.path))
        await replay(6)
        conflicting = {**DELIVERIES[6]["event"], "amount": 1}
        await self.assert_error(conflicting, 409, "PAYLOAD_MISMATCH")

    async def test_only_deliveries_waiting_at_expiry_can_close_the_gap(self):
        await self.submit(start())
        queue = self.engine.sessions["domain"]
        loop = asyncio.get_running_loop()
        now = loop.time()
        futures = {}
        # Force admission order independently of Windows scheduler and SQLite timing.
        for seq, arrived in ((5, now - 1), (3, now)):
            delivery = transfer(seq, 30)
            futures[seq] = loop.create_future()
            queue.pending[seq] = Pending(delivery, encode(delivery, sorted_keys=True), arrived, futures[seq])
        await self.engine._drain(queue)
        self.assertEqual(futures[3].result().body, {"error": "STALE_SEQ"})
        self.assertEqual(futures[5].result().body["balance_after"], 70)
        await self.assert_error(transfer(3, 30), 409, "STALE_SEQ")
        self.assertEqual((await self.submit(transfer(6, 40)))["balance_after"], 30)

    async def test_invalid_delivery_leaves_its_turn_available(self):
        await self.submit(start(gap=10))
        swap = event(2, "SIM_SWAP", customer=deepcopy(DELIVERIES[4]["event"]["customer"]))
        await self.submit(swap)
        future = transfer(4, 5)
        future["ts"] = swap["ts"]
        await self.assert_error(future, 400, "INVALID_FIELD")
        self.assertEqual((await self.submit(transfer(3, 20)))["balance_after"], 80)
        self.assertEqual((await self.submit(transfer(5, 40)))["balance_after"], 40)
        await self.assert_error(transfer(4, 5), 409, "STALE_SEQ")

    async def test_legacy_session_recovers_its_last_timestamp(self):
        initial = start()
        await self.submit(initial)
        with self.store.connection() as conn:
            raw = conn.execute("SELECT state FROM sessions WHERE id = 'domain'").fetchone()[0]
            state = json.loads(raw)
            del state["last_ts"]
            conn.execute("UPDATE sessions SET state = ? WHERE id = 'domain'", (encode(state),))
        invalid = {**transfer(2, 10), "ts": initial["ts"]}
        await self.assert_error(invalid, 400, "INVALID_FIELD")
        self.assertEqual((await self.submit(transfer(2, 10)))["balance_after"], 90)

    async def test_database_failure_rolls_back_and_retry_debits_once(self):
        await self.submit(start())
        payment = transfer(2, 35)
        with self.store.connection() as conn:
            conn.execute("""
                CREATE TRIGGER fail_response_insert
                BEFORE INSERT ON events WHEN NEW.seq = '2'
                BEGIN SELECT RAISE(ABORT, 'simulated response write failure'); END;
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated response write failure"):
            await self.submit(payment)
        with self.store.connection() as conn:
            conn.execute("DROP TRIGGER fail_response_insert")
        result = await self.submit(payment)
        self.assertEqual(result["balance_after"], 65)
        self.assertEqual(await self.submit(payment), result)
        self.assertEqual((await self.submit(transfer(3, 10)))["balance_after"], 55)

    async def test_concurrent_nights_and_duplicate_spending(self):
        sessions = ("one", "two")
        for session in sessions:
            await self.submit(start(session, gap=1500))
        wave = [transfer(seq, 60, session) for seq in range(30, 1, -1) for session in sessions]
        wave.extend(transfer(2, 60, session) for session in sessions)
        replies = await asyncio.wait_for(asyncio.gather(*(self.submit(item) for item in wave)), timeout=8)
        for delivery, reply in zip(wave, replies, strict=True):
            expected = "APPROVE" if delivery["seq"] == 2 else "DECLINE"
            self.assertEqual((reply["decision"], reply["balance_after"]), (expected, 40))
        self.assertEqual(replies[-4:-2], replies[-2:])

    async def test_internal_hold_capture_and_session_scoped_history(self):
        await self.submit(start(default="HOLD"))
        await self.submit(start("other"))
        payment = transfer(2, 60, destination="A-200")
        held = await self.submit(payment)
        self.assertEqual((held["decision"], held["balance_after"]), ("HOLD", 40))
        self.assertEqual((await self.submit(transfer(2, 90, "other")))["decision"], "APPROVE")
        await self.submit(event(3, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
        await self.submit(event(4, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
        customer = {**DELIVERIES[6]["event"]["customer"], "id": "C-200"}
        credit = event(5, "SALARY_CREDIT", customer=customer, account_id="A-200", amount=1, source="Employer")
        self.assertEqual((await self.submit(credit))["balance_after"], 61)
        after_capacity = await self.submit(transfer(6, 40, destination="A-200"))
        self.assertEqual((after_capacity["reason_codes"], after_capacity["balance_after"]),
                         (["HOLD_CAPACITY_EXCEEDED"], 0))
        self.assertEqual(await self.submit(payment), held)

    async def test_fraud_releases_hold_and_freeze_does_not_block_credits(self):
        initial = start(default="HOLD")
        initial["config"]["rules"]["rules"] = [{
            "id": "freeze", "priority": 1, "enabled": True,
            "text": "If the payee is confirmed fraud, decline it as mule activity, freeze the account, "
                    "and don't check any further rules.",
        }]
        await self.submit(initial)
        self.assertEqual((await self.submit(transfer(2, 70)))["balance_after"], 30)
        await self.submit(event(3, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        await self.submit(event(4, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
        frozen = await self.submit(transfer(5, 100))
        self.assertEqual((frozen["decision"], frozen["balance_after"]), ("DECLINE", 100))
        self.assertEqual(frozen["actions"], [{"type": "FREEZE", "account_id": "A-113"}])
        credit = event(6, "REMITTANCE_IN", customer=DELIVERIES[6]["event"]["customer"],
                       account_id="A-113", amount=20, source_country="GB")
        credited = await self.submit(credit)
        self.assertEqual((credited["decision"], credited["balance_after"]), ("APPROVE", 120))
        later = await self.submit(transfer(7, 121))
        self.assertEqual(later["reason_codes"], ["ACCOUNT_FROZEN"])


class RuleDomainTests(TestCase):
    def test_literal_types_and_unicode(self):
        self.assertTrue(compare(4_000_000_000, "gte", 3_000_000_000))
        self.assertFalse(compare(True, "eq", 1))
        self.assertFalse(compare(None, "not_in", []))
        self.assertTrue(compare("CAFE\u0301", "contains_any", ["café"]))
        self.assertFalse(compare("CASH", "eq", "cash"))

    def test_long_flat_group_preserves_order_and_all_the_conditions(self):
        values = list(range(40))
        for label, operator in (("all of these", "all"), ("any one of these", "any")):
            with self.subTest(operator=operator):
                conditions = ", ".join(f"the amount is not equal to {value}" for value in values)
                rule = compile_rule(f"If {label}: {conditions}, hold it as mule activity and don't check any further rules.")
                self.assertEqual(rule["when"], {
                    operator: [{"fact": "event.amount", "op": "neq", "value": value} for value in values],
                })

    def test_natural_list_conjunction_and_nested_branch_keep_outer_disjunction(self):
        cases = (
            (
                "the amount equals 1, the amount equals 2 and the amount equals 3",
                [{"fact": "event.amount", "op": "eq", "value": value} for value in (1, 2, 3)],
            ),
            (
                "the amount equals 1, both the amount is at least 2 and the amount is no more than 3, the amount equals 4",
                [
                    {"fact": "event.amount", "op": "eq", "value": 1},
                    {"all": [
                        {"fact": "event.amount", "op": "gte", "value": 2},
                        {"fact": "event.amount", "op": "lte", "value": 3},
                    ]},
                    {"fact": "event.amount", "op": "eq", "value": 4},
                ],
            ),
        )
        for conditions, branches in cases:
            with self.subTest(conditions=conditions):
                rule = compile_rule(
                    f"If any one of these: {conditions}, hold it as mule activity and don't check any further rules."
                )
                self.assertEqual(rule["when"], {"any": branches})

    def test_explicit_feature_wording(self):
        cases = (
            (
                "the number of distinct customer identifiers in earlier logins or transfers of the same device "
                "in the last 60 minutes is at least 3",
                "f.dev_people_60m", "gte", 3,
            ),
            (
                "the sum of amounts of earlier transfers of this account to payees whose first payment date "
                "is missing or null in the last 90 minutes is at least 10000",
                "f.out_new_sum_90m", "gte", 10000,
            ),
            (
                "the number of earlier logins of the same device whose success equals false in the 30 minutes "
                "before this event is at least 2",
                "f.dev_fail_30m", "gte", 2,
            ),
            (
                "the number of earlier logins of the same customer whose success is equal to false in the "
                "45 minutes before this event equals 2",
                "f.failed_logins_45m", "eq", 2,
            ),
        )
        for phrase, keyword, operator, value in cases:
            with self.subTest(keyword=keyword):
                rule = compile_rule(f"If {phrase}, hold it as mule activity and don't check any further rules.")
                self.assertEqual(rule["when"], {"fact": keyword, "op": operator, "value": value})

    def test_features_load_history_once_and_skip_absent_keys(self):
        current = transfer(4, 10)
        history = [transfer(2, 25), transfer(3, 20)]
        calls = []

        def load_history():
            calls.append(True)
            return history

        facts = Facts(current, load_history, 100, {})
        self.assertEqual(facts.get("account.balance"), 100)
        self.assertIsNone(facts.get("f.card_count_10m"))
        self.assertFalse(calls)
        self.assertEqual(facts.get("f.out_count_10m"), 2)
        self.assertEqual(facts.get("f.out_new_sum_90m"), 45)
        self.assertEqual(calls, [True])

    def test_feature_table_uses_its_published_keys_filters_and_windows(self):
        profile = DELIVERIES[6]["event"]["customer"]
        payee = {"account_id": "X-1", "first_seen": None}
        counter = iter(range(2, 30))

        def at(minute, kind, *, owner="113", **fields):
            ts = (ORIGIN + timedelta(minutes=minute)).isoformat()
            return event(next(counter), kind, ts=ts, received_at=ts,
                         customer={**profile, "id": "C-" + owner}, **fields)

        def login(minute, owner, device, success):
            return at(minute, "LOGIN", owner=owner, device_id=device, success=success)

        def txn(minute, owner, amount, **fields):
            return at(minute, "TRANSFER", owner=owner, account_id="A-" + owner, device_id="D-1",
                      geo="Dhaka", amount=amount, **{"counterparty": payee, **fields})

        def debit(minute, kind, amount, **fields):
            return at(minute, kind, account_id="A-113", amount=amount, **fields)

        history = [
            login(20, "113", "D-1", False),
            txn(59, "113", 400),
            login(60, "113", "D-1", False),
            login(74, "113", "D-1", False),
            at(75, "SIM_SWAP"),
            at(80, "BENEFICIARY_ADD", owner="222", beneficiary={"account_id": "X-1"}),
            at(85, "DEVICE_CHANGE", new_device_id="D-1"),
            at(87, "PASSWORD_RESET", method="CALL_CENTER"),
            login(90, "222", "D-1", False),
            txn(93, "200", 10000),
            login(95, "113", "D-3", False),
            login(100, "113", "D-1", True),
            at(101, "BENEFICIARY_ADD", beneficiary={"account_id": "X-1"}),
            txn(105, "113", 10000, counterparty={**payee, "first_seen": "2026-12-01"}, memo="Prior transfer"),
            debit(108, "BILL_PAY", 500),
            debit(110, "MFS_CASHOUT", 200, agent_id="AG-1", memo=None),
            debit(111, "CARD_TXN", 300, card_id="K-1"),
            txn(115, "300", 50),
            debit(117, "CARD_TXN", 50, card_id="K-1"),
            debit(119, "MFS_CASHOUT", 100, agent_id="AG-2"),
        ]
        payment = txn(120, "113", 15000, counterparty={**payee, "first_seen": "2026-12-10"})
        facts = Facts(payment, history, 20000, {"X-1": True})
        expected = {
            "account.balance": 20000,
            "txn.hour": 0,
            "txn.geo_is_home": False,
            "txn.amount_pct_of_monthly_avg": 50,
            "counterparty.first_seen_days": 1,
            "counterparty.is_new": False,
            "counterparty.confirmed_fraud": True,
            "counterparty.mins_since_beneficiary_add": 19,
            "f.agents_90m": 2,
            "f.bills_20m": 1,
            "f.cash_count_60m": 2,
            "f.cash_max_45m": 200,
            "f.cashouts_10m": 2,
            "f.cp_senders_30m": 3,
            "f.cust_amt_60m": 10000,
            "f.dev_big_60m": 2,
            "f.dev_fail_30m": 1,
            "f.dev_people_60m": 4,
            "f.devices_60m": 2,
            "f.failed_25m": 1,
            "f.failed_logins_20m": 0,
            "f.failed_logins_30m": 1,
            "f.failed_logins_45m": 1,
            "f.failed_logins_60m": 3,
            "f.last_memo": "Prior transfer",
            "f.last_out_memo": None,
            "f.last_reset_method": "CALL_CENTER",
            "f.mins_since_device_change": 35,
            "f.mins_since_fail": 25,
            "f.mins_since_login": 20,
            "f.mins_since_out": 1,
            "f.mins_since_reset": 33,
            "f.mins_since_sim_swap": 45,
            "f.new_device": "D-1",
            "f.out_cnt_60m": 6,
            "f.out_count_10m": 4,
            "f.out_count_15m": 6,
            "f.out_count_20m": 6,
            "f.out_count_25m": 6,
            "f.out_count_30m": 6,
            "f.out_new_sum_90m": 400,
            "f.out_sum_15m": 11150,
            "f.out_sum_30m": 11150,
            "f.out_sum_30m_inc": 26150,
            "f.out_sum_60m": 11150,
            "f.out_sum_90m": 11550,
            "f.payers_60m": 3,
            "f.senders_15m": 2,
            "f.senders_to_cp_60m": 3,
            "f.tr_max_60m": 10000,
        }
        self.assertEqual({name: facts.get(name) for name in expected}, expected)

        card = Facts(debit(120, "CARD_TXN", 500, card_id="K-1"), history, 20000, {})
        card_expected = {
            "f.card_30m": 2,
            "f.card_cnt_5m": 1,
            "f.card_count_10m": 2,
            "f.card_max_120m": 500,
            "f.card_max_30m": 300,
            "f.card_txn_15m": 2,
            "f.small_card_10m": 1,
            "counterparty.confirmed_fraud": None,
            "txn.geo_is_home": None,
        }
        self.assertEqual({name: card.get(name) for name in card_expected}, card_expected)
