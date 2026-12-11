from fastapi.testclient import TestClient

from night_watch.main import create_app

from test_api import ACK, event
from test_banking import credit, envelope, ruleset, start, transfer, verdict


def card(seq, amount, *, minutes=None):
    return {
        **envelope(seq, "CARD_TXN", minutes=minutes),
        "customer": event(6)["customer"],
        "account_id": "A-113",
        "amount": amount,
        "card_id": "K-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
        "entry_mode": "POS",
    }


def send(client, payload):
    response = client.post("/decide", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_card_history_counts_declines_and_distinguishes_amount_filter(tmp_path):
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        assert send(client, start(decision="DECLINE")) == ACK
        assert send(client, card(2, 1, minutes=1))["decision"] == "DECLINE"
        assert send(client, card(3, 100, minutes=2))["decision"] == "DECLINE"
        assert send(client, card(4, 101, minutes=3))["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        history_rules = ruleset(
            "APPROVE",
            "If both the number of earlier card payments of the same card in the 10 minutes before this event "
            "is no more than 100 and the amount is exactly 99 Taka, "
            "approve it with no fraud reason and keep checking the rest.",
            "If the number of earlier card payments of the same card whose amount is no more than 100 Taka "
            "in the 10 minutes before this event is at least 1, "
            "hold it as card testing and don't check any further rules.",
        )
        assert send(client, {**envelope(5, "RULES_UPDATE", minutes=4), "rules": history_rules}) == ACK
        result = send(client, card(6, 10, minutes=12))
        assert result["decision"] == "HOLD"
        assert result["balance_after"] == 90
        assert result["reason_codes"] == ["CARD_TESTING"]
        assert result["facts"] == {"f.card_count_10m": 2, "f.small_card_10m": 1}
        assert result["matched_rules"] == ["rule-1"]


def test_spoken_age_list_and_numeric_equality_with_units(tmp_path):
    policy = ruleset(
        "APPROVE",
        "If both the customer's age band is one of 26-35 or aged 60 or more, "
        "and the amount is exactly 10 Taka, hold it as card testing and don't check any further rules.",
    )
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        assert send(client, start(rules=policy)) == ACK
        assert send(client, card(2, 11))["decision"] == "APPROVE"
        second = send(client, card(3, 10))
        assert second["decision"] == "HOLD"
        assert second["balance_after"] == 79
        assert second["reason_codes"] == ["CARD_TESTING"]


def test_failed_login_filter_is_separate_from_count_comparison(tmp_path):
    policy = ruleset(
        "APPROVE",
        "If the number of earlier logins of the same device whose success equals false in the 30 minutes "
        "before this event is at least 2, decline it as an account takeover and don't check any further rules.",
        "If the number of earlier logins of the same customer whose success is equal to false in the 45 minutes "
        "before this event equals 2, hold it as an account takeover and don't check any further rules.",
    )
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        assert send(client, start()) == ACK
        for seq, owner, device, success in (
            (2, "C-222", "D-1", False),
            (3, "C-113", "D-1", True),
            (4, "C-113", "D-2", False),
            (5, "C-113", "D-3", False),
        ):
            login = {
                **envelope(seq, "LOGIN"),
                "customer": {**event(2)["customer"], "id": owner},
                "device_id": device,
                "geo": "Dhaka",
                "success": success,
            }
            assert send(client, login) == ACK
        assert send(client, {**envelope(6, "RULES_UPDATE"), "rules": policy}) == ACK
        decision = send(client, transfer(7, 10))
        assert decision["decision"] == "HOLD"
        assert decision["matched_rules"] == ["rule-1"]
        assert decision["facts"] == {"f.dev_fail_30m": 1, "f.failed_logins_45m": 2}


def test_fraud_verdict_on_approved_transfer_confirms_payee_for_that_session(tmp_path):
    policy = ruleset(
        "APPROVE",
        "If the payee has been confirmed by analysts as a fraudster, decline it as an account takeover, "
        "freeze the account, and don't check any further rules.",
    )
    with TestClient(create_app(str(tmp_path / "bank.sqlite3"))) as client:
        assert send(client, start(rules=policy)) == ACK
        assert send(client, start("other", rules=policy)) == ACK
        original = send(client, transfer(2, 10))
        assert original["decision"] == "APPROVE"
        assert original["facts"] == {"counterparty.confirmed_fraud": False}
        assert send(client, verdict(3, 2, "FRAUD")) == ACK
        assert send(client, verdict(4, 2, "FRAUD")) == ACK
        assert send(client, transfer(2, 10)) == original

        isolated = send(client, transfer(2, 10, session="other"))
        assert isolated["decision"] == "APPROVE"
        assert isolated["facts"] == {"counterparty.confirmed_fraud": False}
        blocked = send(client, transfer(5, 10))
        assert blocked["decision"] == "DECLINE"
        assert blocked["balance_after"] == 90
        assert blocked["actions"] == [{"type": "FREEZE", "account_id": "A-113"}]
        assert blocked["facts"] == {"counterparty.confirmed_fraud": True}
        incoming = {**credit(6, amount=5), "type": "REMITTANCE_IN", "source_country": "GB"}
        assert send(client, incoming)["balance_after"] == 95
        assert send(client, transfer(7, 100))["reason_codes"] == ["ACCOUNT_FROZEN"]
