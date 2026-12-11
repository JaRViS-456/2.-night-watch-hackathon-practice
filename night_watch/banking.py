import json

from .compiler import CompileError, compile_ruleset, default_ruleset
from .contracts import ApiError, Reply, ack
from .evaluator import evaluate
from .features import Facts, INCOMING, MONEY_EVENTS


def start_session(event: dict) -> tuple[dict, Reply]:
    config = event["config"]
    accounts = {
        account["account_id"]: {
            "owner": account["customer_id"], "balance": account["balance"],
            "reserved": 0, "frozen": False,
        }
        for account in config["accounts"]
    }
    state = {
        "accounts": accounts, "hold_capacity": config["hold_capacity_per_hour"],
        "gap_timeout_ms": config["gap_timeout_ms"], "holds": {}, "capacity": {}, "confirmed": {},
        "ruleset": default_ruleset(config["rules"]), "last_ts": event["ts"],
    }
    return state, update_rules(state, config["rules"])


def update_rules(state: dict, rules: dict) -> Reply:
    try:
        state["ruleset"] = compile_ruleset(rules)
    except CompileError:
        return Reply(422, {"error": "COMPILATION_FAILED"})
    return ack()


def validate_accounts(event: dict, state: dict) -> None:
    if event["type"] not in MONEY_EVENTS:
        return
    account = state["accounts"].get(event["account_id"])
    destination = internal_destination(event)
    if account is None or (destination is not None and destination not in state["accounts"]):
        raise ApiError("UNKNOWN_ACCOUNT")
    if account["owner"] != event["customer"]["id"] or destination == event["account_id"]:
        raise ApiError("INVALID_FIELD")


def internal_destination(event: dict) -> str | None:
    if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
        return event["counterparty"]["account_id"]
    return None


def available(account: dict) -> int:
    return account["balance"] - account["reserved"]


def apply_event(state: dict, event: dict, history, previous) -> Reply:
    kind = event["type"]
    if kind == "RULES_UPDATE":
        return update_rules(state, event["rules"])
    if kind == "ANALYST_VERDICT":
        apply_verdict(state, event, previous)
        return ack()
    if kind not in MONEY_EVENTS:
        return ack()

    accounts = state["accounts"]
    account_id, amount = event["account_id"], event["amount"]
    account = accounts[account_id]
    if kind in INCOMING:
        account["balance"] += amount
        return money_reply(account, "APPROVE", ["NONE"], explanation=f"Credited {amount} Taka to {account_id}.")
    if account["frozen"]:
        return money_reply(account, "DECLINE", ["ACCOUNT_FROZEN"], explanation=f"Account {account_id} is frozen.")
    if available(account) < amount:
        return money_reply(account, "DECLINE", ["INSUFFICIENT_FUNDS"],
                           explanation=f"Available balance is below the requested {amount} Taka.")

    result = evaluate(state["ruleset"], Facts(event, history, available(account), state["confirmed"]))
    decision, reasons = result.decision, result.reasons
    hour = event["ts"][:13]
    used = state["capacity"].get(hour, 0)
    if decision == "HOLD" and used >= state["hold_capacity"]:
        decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]

    actions = []
    if decision == "DECLINE" and result.freeze:
        account["frozen"] = True
        actions.append({"type": "FREEZE", "account_id": account_id})

    destination = internal_destination(event)
    if decision == "APPROVE":
        account["balance"] -= amount
        if destination is not None:
            accounts[destination]["balance"] += amount
    elif decision == "HOLD":
        state["capacity"][hour] = used + 1
        account["reserved"] += amount
        state["holds"][str(event["seq"])] = {
            "account_id": account_id, "amount": amount, "destination": destination, "status": "OPEN",
        }

    source = ", ".join(result.rules) if result.rules else "ruleset default"
    explanation = f"{decision} by {source} ({', '.join(reasons)})"
    if reasons == ["HOLD_CAPACITY_EXCEEDED"]:
        explanation = f"{source} returned HOLD, then analyst capacity converted it to APPROVE"
    if actions:
        explanation += f", freezing {account_id}"
    if result.facts:
        facts_text = ", ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in result.facts.items())
        explanation += f"; facts: {facts_text}"
    return money_reply(account, decision, reasons, result.rules, actions, result.facts, explanation + ".")


def apply_verdict(state: dict, event: dict, previous) -> None:
    if event["ref_seq"] >= event["seq"]:
        return
    subject = previous(event["ref_seq"])
    if subject is None:
        return
    fraud = event["verdict"] == "FRAUD"
    if fraud and subject["type"] == "TRANSFER":
        state["confirmed"][subject["counterparty"]["account_id"]] = True
    hold = state["holds"].get(str(event["ref_seq"]))
    if hold is None or hold["status"] != "OPEN":
        return
    account = state["accounts"][hold["account_id"]]
    account["reserved"] -= hold["amount"]
    if fraud:
        hold["status"] = "RELEASED"
        return
    hold["status"] = "CAPTURED"
    account["balance"] -= hold["amount"]
    if hold["destination"] is not None:
        state["accounts"][hold["destination"]]["balance"] += hold["amount"]


def money_reply(account: dict, decision: str, reasons: list[str], matched=None,
                actions=None, facts=None, explanation: str = "") -> Reply:
    body = {
        "decision": decision, "reason_codes": reasons, "matched_rules": matched or [],
        "actions": actions or [], "balance_after": available(account),
    }
    if facts is not None:
        body["facts"] = facts
    body["explanation"] = explanation
    return Reply(200, body)
