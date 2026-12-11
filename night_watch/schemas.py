import re
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .contracts import ApiError


Decision = Literal["APPROVE", "HOLD", "DECLINE"]
Reason = Literal[
    "NONE", "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION",
]
Segment = Literal["STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"]
AgeBand = Literal["18-25", "26-35", "36-45", "46-59", "60+"]
PositiveInt = Annotated[int, Field(gt=0)]
NonnegativeInt = Annotated[int, Field(ge=0)]
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00")
CALENDAR_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def timestamp(value: str) -> str:
    if not TIMESTAMP.fullmatch(value):
        raise ValueError("expected a whole-second timestamp in Bangladesh time")
    datetime.fromisoformat(value)
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class Outcome(StrictModel):
    decision: Decision
    reason: Reason


class Rule(StrictModel):
    id: str
    priority: int
    enabled: bool
    text: str


class Ruleset(StrictModel):
    version: str
    default: Outcome
    rules: list[Rule]


class Account(StrictModel):
    account_id: str
    customer_id: str
    balance: int


class Config(StrictModel):
    night_start: str
    night_end: str
    hold_capacity_per_hour: NonnegativeInt
    gap_timeout_ms: NonnegativeInt
    accounts: list[Account]
    rules: Ruleset

    @field_validator("night_start", "night_end")
    @classmethod
    def check_timestamp(cls, value: str) -> str:
        return timestamp(value)


class Customer(StrictModel):
    id: str
    segment: Segment
    age_band: AgeBand
    account_age_days: NonnegativeInt
    last_active_days: NonnegativeInt
    avg_monthly_out: NonnegativeInt
    home_geo: str


class Beneficiary(StrictModel):
    account_id: str
    bank: str
    name: str


class Counterparty(Beneficiary):
    first_seen: str | None

    @field_validator("first_seen")
    @classmethod
    def check_date(cls, value: str | None) -> str | None:
        if value is not None:
            if not CALENDAR_DATE.fullmatch(value):
                raise ValueError("expected an ISO calendar date")
            date.fromisoformat(value)
        return value


class Merchant(StrictModel):
    id: str
    category: str
    country: str


class Envelope(StrictModel):
    session_id: str
    seq: PositiveInt
    type: str
    ts: str
    received_at: str

    @field_validator("ts", "received_at")
    @classmethod
    def check_timestamp(cls, value: str) -> str:
        return timestamp(value)

    @model_validator(mode="after")
    def check_received_at(self):
        if self.received_at < self.ts:
            raise ValueError("received_at precedes ts")
        return self


class SessionStart(Envelope):
    config: Config


class RulesUpdate(Envelope):
    rules: Ruleset


class CustomerEvent(Envelope):
    customer: Customer


class Login(CustomerEvent):
    device_id: str
    geo: str
    success: bool


class DeviceChange(CustomerEvent):
    old_device_id: str
    new_device_id: str


class PasswordReset(CustomerEvent):
    device_id: str
    method: str


class BeneficiaryAdd(CustomerEvent):
    beneficiary: Beneficiary


class AnalystVerdict(Envelope):
    ref_seq: PositiveInt
    verdict: Literal["FRAUD", "LEGIT"]


class MoneyEvent(CustomerEvent):
    account_id: str
    amount: PositiveInt


class Transfer(MoneyEvent):
    rail: Literal["NPSB", "BEFTN", "RTGS", "INTERNAL"]
    device_id: str
    geo: str
    counterparty: Counterparty
    memo: str | None = None


class CashOut(MoneyEvent):
    agent_id: str
    geo: str
    memo: str | None = None


class CardTransaction(MoneyEvent):
    card_id: str
    merchant: Merchant
    entry_mode: Literal["ONLINE", "POS"]


class BillPay(MoneyEvent):
    biller_category: str


class SalaryCredit(MoneyEvent):
    source: str


class RemittanceIn(MoneyEvent):
    source_country: str


EVENT_MODELS = {
    "SESSION_START": SessionStart, "SESSION_END": Envelope, "RULES_UPDATE": RulesUpdate,
    "LOGIN": Login, "SIM_SWAP": CustomerEvent, "DEVICE_CHANGE": DeviceChange,
    "PASSWORD_RESET": PasswordReset, "BENEFICIARY_ADD": BeneficiaryAdd,
    "ANALYST_VERDICT": AnalystVerdict, "TRANSFER": Transfer, "MFS_CASHOUT": CashOut,
    "CARD_TXN": CardTransaction, "BILL_PAY": BillPay, "SALARY_CREDIT": SalaryCredit,
    "REMITTANCE_IN": RemittanceIn,
}


def parse_event(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ApiError("MALFORMED_JSON")
    event_type = payload.get("type")
    if event_type is None:
        raise ApiError("MISSING_FIELD")
    if not isinstance(event_type, str):
        raise ApiError("INVALID_FIELD")
    model = EVENT_MODELS.get(event_type)
    if model is None:
        raise ApiError("UNKNOWN_TYPE")
    try:
        return model.model_validate(payload).model_dump(exclude_unset=True)
    except ValidationError as exc:
        first = exc.errors()[0]
        code = "MISSING_FIELD" if first["type"] == "missing" or first["input"] is None else "INVALID_FIELD"
        raise ApiError(code) from exc
