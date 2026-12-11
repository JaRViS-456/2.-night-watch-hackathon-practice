from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cached_property


OUTGOING = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
INCOMING = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_EVENTS = OUTGOING + INCOMING

EVENT_FACTS = frozenset("""
    type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
    customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
    counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
    merchant.id merchant.category merchant.country entry_mode biller_category source source_country
    success old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name
    ref_seq verdict
""".split())
BUILTINS = frozenset({
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
})


def get_path(event: dict, path: str):
    value = event
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


@dataclass(frozen=True)
class Feature:
    key: str
    types: tuple[str, ...]
    operation: str
    window: int | None = None
    value: str = "amount"
    include_current: bool = False
    predicate: tuple[str, str, object] | None = None

    def qualifies(self, event: dict, match_key) -> bool:
        if event["type"] not in self.types or get_path(event, self.key) != match_key:
            return False
        if self.predicate is None:
            return True
        path, op, expected = self.predicate
        value = get_path(event, path)
        if op == "eq":
            return type(value) is type(expected) and value == expected
        if type(value) is not int:
            return False
        return value >= expected if op == "gte" else value <= expected


ACCOUNT = "account_id"
CUSTOMER = "customer.id"
CARD = "card_id"
DEVICE = "device_id"
PAYEE = "counterparty.account_id"
CARD_TXN = ("CARD_TXN",)
CASH = ("MFS_CASHOUT",)
TRANSFER = ("TRANSFER",)
LOGIN = ("LOGIN",)
RESET = ("PASSWORD_RESET",)
CHANGE = ("DEVICE_CHANGE",)
FAILED = ("success", "eq", False)
SUCCEEDED = ("success", "eq", True)

FEATURES = {
    "f.agents_90m": Feature(ACCOUNT, CASH, "distinct", 90, "agent_id", True),
    "f.bills_20m": Feature(ACCOUNT, ("BILL_PAY",), "count", 20),
    "f.card_30m": Feature(CARD, CARD_TXN, "count", 30),
    "f.card_cnt_5m": Feature(CARD, CARD_TXN, "count", 5),
    "f.card_count_10m": Feature(CARD, CARD_TXN, "count", 10),
    "f.card_max_120m": Feature(CARD, CARD_TXN, "max", 120, include_current=True),
    "f.card_max_30m": Feature(CARD, CARD_TXN, "max", 30),
    "f.card_txn_15m": Feature(CARD, CARD_TXN, "count", 15),
    "f.cash_count_60m": Feature(CUSTOMER, CASH, "count", 60),
    "f.cash_max_45m": Feature(ACCOUNT, CASH, "max", 45),
    "f.cashouts_10m": Feature(ACCOUNT, CASH, "count", 10),
    "f.cp_senders_30m": Feature(PAYEE, TRANSFER, "distinct", 30, ACCOUNT, True),
    "f.cust_amt_60m": Feature(CUSTOMER, TRANSFER + LOGIN, "sum", 60),
    "f.dev_big_60m": Feature(DEVICE, TRANSFER + CASH, "count", 60, predicate=("amount", "gte", 10000)),
    "f.dev_fail_30m": Feature(DEVICE, LOGIN, "count", 30, predicate=FAILED),
    "f.dev_people_60m": Feature(DEVICE, LOGIN + TRANSFER, "distinct", 60, CUSTOMER),
    "f.devices_60m": Feature(CUSTOMER, LOGIN, "distinct", 60, DEVICE),
    "f.failed_25m": Feature(CUSTOMER, LOGIN, "count", 25, predicate=FAILED),
    "f.last_memo": Feature(ACCOUNT, TRANSFER, "latest", value="memo"),
    "f.last_out_memo": Feature(ACCOUNT, TRANSFER + CASH, "latest", value="memo"),
    "f.last_reset_method": Feature(CUSTOMER, RESET, "latest", value="method"),
    "f.mins_since_device_change": Feature(CUSTOMER, CHANGE, "minutes"),
    "f.mins_since_fail": Feature(CUSTOMER, LOGIN, "minutes", predicate=FAILED),
    "f.mins_since_login": Feature(CUSTOMER, LOGIN, "minutes", predicate=SUCCEEDED),
    "f.mins_since_out": Feature(ACCOUNT, OUTGOING, "minutes"),
    "f.mins_since_reset": Feature(CUSTOMER, RESET, "minutes"),
    "f.mins_since_sim_swap": Feature(CUSTOMER, ("SIM_SWAP",), "minutes"),
    "f.new_device": Feature(CUSTOMER, CHANGE, "latest", value="new_device_id"),
    "f.out_cnt_60m": Feature(ACCOUNT, OUTGOING, "count", 60),
    "f.out_new_sum_90m": Feature(ACCOUNT, TRANSFER, "sum", 90, predicate=("counterparty.first_seen", "eq", None)),
    "f.out_sum_30m_inc": Feature(ACCOUNT, OUTGOING, "sum", 30, include_current=True),
    "f.payers_60m": Feature(PAYEE, TRANSFER, "distinct", 60, ACCOUNT),
    "f.senders_15m": Feature(PAYEE, TRANSFER, "distinct", 15, ACCOUNT, True),
    "f.senders_to_cp_60m": Feature(PAYEE, TRANSFER, "distinct", 60, ACCOUNT, True),
    "f.small_card_10m": Feature(CARD, CARD_TXN, "count", 10, predicate=("amount", "lte", 100)),
    "f.tr_max_60m": Feature(ACCOUNT, TRANSFER, "max", 60),
}
FEATURES.update({f"f.failed_logins_{window}m": Feature(CUSTOMER, LOGIN, "count", window, predicate=FAILED)
                 for window in (20, 30, 45, 60)})
FEATURES.update({f"f.out_count_{window}m": Feature(ACCOUNT, OUTGOING, "count", window)
                 for window in (10, 15, 20, 25, 30)})
FEATURES.update({f"f.out_sum_{window}m": Feature(ACCOUNT, OUTGOING, "sum", window)
                 for window in (15, 30, 60, 90)})


class Facts:
    def __init__(self, event: dict, history: list[dict] | Callable[[], list[dict]], balance: int, confirmed: dict):
        self.event = event
        self._history = history
        self.balance = balance
        self.confirmed = confirmed
        self.now = datetime.fromisoformat(event["ts"])
        self.cache = {}

    @cached_property
    def history(self) -> list[dict]:
        if callable(self._history):
            return self._history()
        return self._history

    def get(self, keyword: str):
        if keyword not in self.cache:
            self.cache[keyword] = self._read(keyword)
        return self.cache[keyword]

    def _read(self, keyword: str):
        if keyword.startswith("event.") and keyword[6:] in EVENT_FACTS:
            return get_path(self.event, keyword[6:])
        if keyword in FEATURES:
            return self._feature(FEATURES[keyword])
        if keyword.startswith("counterparty.") and self.event["type"] == "TRANSFER":
            return self._counterparty(keyword)
        if self.event["type"] not in OUTGOING:
            return None
        if keyword == "account.balance":
            return self.balance
        if keyword == "txn.hour":
            return self.now.hour
        if keyword == "txn.geo_is_home" and "geo" in self.event:
            return self.event["geo"] == self.event["customer"]["home_geo"]
        if keyword == "txn.amount_pct_of_monthly_avg":
            return self.event["amount"] * 100 // max(1, self.event["customer"]["avg_monthly_out"])
        return None

    def _counterparty(self, keyword: str):
        payee = self.event["counterparty"]
        first_seen = payee["first_seen"]
        if keyword == "counterparty.is_new":
            return first_seen is None
        if keyword == "counterparty.first_seen_days":
            return (self.now.date() - date.fromisoformat(first_seen)).days if first_seen else None
        if keyword == "counterparty.confirmed_fraud":
            return payee["account_id"] in self.confirmed
        if keyword == "counterparty.mins_since_beneficiary_add":
            for previous in reversed(self.history):
                if (previous["type"] == "BENEFICIARY_ADD"
                        and previous["customer"]["id"] == self.event["customer"]["id"]
                        and previous["beneficiary"]["account_id"] == payee["account_id"]):
                    return self._minutes_since(previous)
        return None

    def _minutes_since(self, previous: dict) -> int:
        return (self.now - datetime.fromisoformat(previous["ts"])) // timedelta(minutes=1)

    def _feature(self, spec: Feature):
        match_key = get_path(self.event, spec.key)
        if match_key is None:
            return None
        earliest = None
        if spec.window is not None:
            # Clamp at datetime.min for valid timestamps near the beginning of the calendar.
            elapsed = self.now - datetime.min.replace(tzinfo=self.now.tzinfo)
            earliest = (self.now - min(elapsed, timedelta(minutes=spec.window))).isoformat()
        matching = []
        if spec.include_current and spec.qualifies(self.event, match_key):
            matching.append(self.event)
        for previous in reversed(self.history):
            if earliest is not None and previous["ts"] < earliest:
                break
            if previous["ts"] <= self.event["ts"] and spec.qualifies(previous, match_key):
                matching.append(previous)
        if spec.operation == "count":
            return len(matching)
        if spec.operation == "latest":
            return get_path(matching[0], spec.value) if matching else None
        if spec.operation == "minutes":
            return self._minutes_since(matching[0]) if matching else None
        values = [value for entry in matching if (value := get_path(entry, spec.value)) is not None]
        if spec.operation == "sum":
            return sum(values)
        if spec.operation == "max":
            return max(values, default=None)
        return len({(type(value), value) for value in values})
