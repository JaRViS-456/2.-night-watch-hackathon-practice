import asyncio
from datetime import datetime, timedelta

import httpx
from fastapi.testclient import TestClient

from night_watch.main import create_app

from test_api import ACK, event


def start(session="ledger", *, decision="APPROVE", capacity=1, rules=None):
    payload = event(1)
    payload["session_id"] = session
    payload["config"]["hold_capacity_per_hour"] = capacity
    payload["config"]["accounts"] = [
        {"account_id": "A-113", "customer_id": "C-113", "balance": 100},
        {"account_id": "A-222", "customer_id": "C-222", "balance": 10},
    ]
    payload["config"]["rules"] = rules or ruleset(decision)
    return payload


def ruleset(decision="APPROVE", *texts):
    return {
        "version": "test", "default": {"decision": decision, "reason": "NONE"},
        "rules": [{"id": f"rule-{index}", "priority": index, "enabled": True, "text": text}
                  for index, text in enumerate(texts)],
    }


def envelope(seq, kind, session="ledger", *, minutes=None):
    beginning = datetime.fromisoformat(event(1)["ts"])
    now = (beginning + timedelta(minutes=seq if minutes is None else minutes)).isoformat()
    return {"session_id": session, "seq": seq, "type": kind, "ts": now, "received_at": now}


def transfer(seq, amount, *, internal=False, session="ledger", account="A-113", minutes=None):
    template = event(6)
    customer = template["customer"]
    customer["id"] = account.replace("A-", "C-")
    counterparty = template["counterparty"]
    if internal:
        counterparty["account_id"] = "A-222"
    return {
        **envelope(seq, "TRANSFER", session, minutes=minutes),
        "customer": customer, "account_id": account, "amount": amount,
        "rail": "INTERNAL" if internal else "NPSB", "device_id": "D-1", "geo": "Dhaka",
        "counterparty": counterparty,
    }


def verdict(seq, ref, result):
    return {**envelope(seq, "ANALYST_VERDICT"), "ref_seq": ref, "verdict": result}


def credit(seq, amount=1, account="A-113"):
    profile = event(6)["customer"]
    profile["id"] = account.replace("A-", "C-")
    return {**envelope(seq, "SALARY_CREDIT"), "customer": profile,
            "account_id": account, "amount": amount, "source": "Test Bank"}


def test_hold_capture_internal_transfer_and_capacity(tmp_path):
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        def send(payload):
            response = client.post("/decide", json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        assert send(start(decision="HOLD")) == ACK
        original = transfer(2, 50, internal=True)
        first = send(original)
        assert (first["decision"], first["balance_after"]) == ("HOLD", 50)
        assert send(credit(3, account="A-222"))["balance_after"] == 11
        assert send(verdict(4, 2, "LEGIT")) == ACK
        assert send(verdict(5, 2, "LEGIT")) == ACK
        assert send(credit(6, account="A-222"))["balance_after"] == 62
        overflow = send(transfer(7, 9, internal=True))
        assert (overflow["decision"], overflow["reason_codes"], overflow["balance_after"]) == (
            "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], 41,
        )
        assert send(credit(8, account="A-222"))["balance_after"] == 72
        assert send(original) == first
        next_hour = send(transfer(9, 40, minutes=40))
        assert (next_hour["decision"], next_hour["balance_after"]) == ("HOLD", 1)


def test_fraud_release_freeze_and_isolation(tmp_path):
    rule = ("If the payee is confirmed fraud, then decline it as mule activity, "
            "freeze the account, and don't check any further rules.")
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        def send(payload):
            response = client.post("/decide", json=payload)
            assert response.status_code == 200, response.text
            return response.json()

        assert send(start(rules=ruleset("HOLD", rule))) == ACK
        assert send(start("other")) == ACK
        assert send(transfer(2, 60))["balance_after"] == 40
        assert send(verdict(3, 2, "FRAUD")) == ACK
        assert send(verdict(4, 2, "FRAUD")) == ACK
        frozen = send(transfer(5, 60))
        assert frozen["actions"] == [{"type": "FREEZE", "account_id": "A-113"}]
        assert frozen["balance_after"] == 100
        assert send(transfer(6, 101))["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert send(credit(7, 2))["balance_after"] == 102
        other = send(transfer(2, 60, session="other"))
        assert (other["decision"], other["balance_after"]) == ("APPROVE", 40)


def test_failed_compilation_consumes_sequence_and_preserves_active_rules(tmp_path):
    failure = {"error": "COMPILATION_FAILED"}
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        initial = start(rules=ruleset("HOLD", "Invalid rule text"))
        response = client.post("/decide", json=initial)
        assert (response.status_code, response.json()) == (422, failure)
        assert client.post("/decide", json=initial).status_code == 422
        one = client.post("/decide", json=transfer(2, 1)).json()
        assert one["decision"] == "HOLD"
        update = {**envelope(3, "RULES_UPDATE"), "rules": ruleset("DECLINE")}
        assert client.post("/decide", json=update).json() == ACK
        failed = {**envelope(4, "RULES_UPDATE"), "rules": ruleset("APPROVE", "Invalid rule text")}
        assert client.post("/decide", json=failed).status_code == 422
        assert client.post("/decide", json=transfer(5, 1)).json()["decision"] == "DECLINE"
        assert client.post("/decide", json=failed).json() == failure
        assert client.post("/decide", json=transfer(2, 1)).json() == one


def test_concurrent_overdrafts_and_pending_duplicates(tmp_path):
    async def run():
        app = create_app(str(tmp_path / "bank.sqlite3"))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
                assert (await client.post("/decide", json=start())).json() == ACK
                wave = [transfer(seq, 60) for seq in range(30, 1, -1)] + [transfer(2, 60)]
                replies = await asyncio.gather(*(client.post("/decide", json=payload) for payload in wave))
                assert all(reply.status_code == 200 for reply in replies)
                assert replies[-1].content == replies[-2].content
                assert replies[-1].json()["balance_after"] == 40
                assert all(reply.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"] for reply in replies[:-2])
                assert all(reply.json()["balance_after"] == 40 for reply in replies)

    asyncio.run(run())
