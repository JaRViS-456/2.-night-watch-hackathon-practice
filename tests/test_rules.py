from night_watch.compiler import compile_rule, compile_ruleset
from night_watch.evaluator import compare, evaluate
from night_watch.features import Facts

from test_api import event
from test_banking import envelope, ruleset, transfer


def test_typed_operators_and_unicode():
    assert compare(4_000_000_000, "gte", 3_000_000_000)
    assert not compare(True, "eq", 1)
    assert not compare(True, "gt", 0)
    assert not compare(None, "neq", 0)
    assert not compare(None, "not_in", [])
    assert compare(1, "not_in", [True, "1"])
    assert not compare(1, "in", [])
    assert compare("SOME CAFE\u0301", "contains_any", ["café"])
    assert compare("ক্যাশ", "contains_any", [""])
    assert not compare("CASH", "eq", "cash")
    assert not compare(" cash ", "eq", "cash")


def test_compile_grouped_lists_and_unknown_keywords():
    compiled = compile_rule(
        'If all of these: the rail is one of NPSB, RTGS, and it is not the case that '
        '(either the risk score is missing or null or the memo contains any of these, ignoring case: '
        '"cash", "ক্যাশ"), then hold it as mule activity and keep checking the rest.'
    )
    assert compiled["when"] == {"all": [
        {"fact": "event.rail", "op": "in", "value": ["NPSB", "RTGS"]},
        {"not": {"any": [
            {"fact": "unknown", "op": "is_missing", "value": None},
            {"fact": "event.memo", "op": "contains_any", "value": ["cash", "ক্যাশ"]},
        ]}},
    ]}


def test_priority_stopping_and_fact_dependencies():
    rules = compile_ruleset(ruleset("APPROVE",
        "If the amount is at least 10 Taka, then decline it as mule activity and don't check any further rules.",
        "If the customer's SIM was swapped 1 minute ago or less, then hold it as an account takeover and keep checking the rest.",
    ))
    current = transfer(4, 50)
    result = evaluate(rules, Facts(current, [], 100, {}))
    assert (result.decision, result.rules, result.facts) == ("DECLINE", ["rule-0"], {"f.mins_since_sim_swap": None})


def test_feature_scope_inclusive_boundary_current_and_missing():
    previous = [transfer(2, 45, minutes=9), transfer(3, 5, minutes=10), transfer(4, 8, minutes=19)]
    current = transfer(5, 50, minutes=20)
    facts = Facts(current, previous, 101, {})
    assert facts.get("f.out_count_10m") == 2
    assert facts.get("f.out_sum_30m_inc") == 108
    assert facts.get("f.tr_max_60m") == 45
    assert facts.get("f.card_count_10m") is None
    assert facts.get("f.mins_since_out") == 1
    assert facts.get("counterparty.is_new") is True
    assert facts.get("account.balance") == 101
    assert facts.get("txn.amount_pct_of_monthly_avg") == 0
    assert facts.get("f.out_count_11m") is None

    login = {**envelope(1, "LOGIN"), "customer": event(2)["customer"], "device_id": "D-1", "success": False}
    assert Facts(current, [login], 101, {}).get("f.dev_fail_30m") == 1
