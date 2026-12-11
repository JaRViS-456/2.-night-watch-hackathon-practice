from dataclasses import dataclass
import unicodedata

from .features import BUILTINS, FEATURES, Facts


def normalize_text(value: str) -> str:
    return unicodedata.normalize("NFC", value).lower()


def compare(actual, operator: str, expected) -> bool:
    if operator == "is_missing":
        return actual is None
    if actual is None:
        return False
    if operator in ("eq", "neq"):
        return type(actual) is type(expected) and (actual == expected if operator == "eq" else actual != expected)
    if operator in ("in", "not_in"):
        if not isinstance(expected, list):
            return False
        found = any(type(actual) is type(item) and actual == item for item in expected)
        return found if operator == "in" else not found
    if operator == "contains_any":
        if not isinstance(actual, str) or not isinstance(expected, list):
            return False
        normalized = normalize_text(actual)
        return any(isinstance(item, str) and normalize_text(item) in normalized for item in expected)
    if type(actual) is not int or type(expected) is not int:
        return False
    if operator == "lt":
        return actual < expected
    if operator == "lte":
        return actual <= expected
    if operator == "gt":
        return actual > expected
    return operator == "gte" and actual >= expected


def matches(condition: dict, facts: Facts) -> bool:
    if "fact" in condition:
        return compare(facts.get(condition["fact"]), condition["op"], condition.get("value"))
    if "all" in condition:
        return all(matches(child, facts) for child in condition["all"])
    if "any" in condition:
        return any(matches(child, facts) for child in condition["any"])
    return not matches(condition["not"], facts)


def referenced_facts(condition: dict):
    if "fact" in condition:
        yield condition["fact"]
    elif "not" in condition:
        yield from referenced_facts(condition["not"])
    else:
        for child in condition.get("all", condition.get("any", [])):
            yield from referenced_facts(child)


def fact_dependencies(rules: list[dict]) -> list[str]:
    return list(dict.fromkeys(
        name for rule in rules for name in referenced_facts(rule["when"]) if name in BUILTINS or name in FEATURES
    ))


@dataclass(frozen=True)
class DecisionResult:
    decision: str
    reasons: list[str]
    rules: list[str]
    freeze: bool
    facts: dict


def evaluate(ruleset: dict, facts: Facts) -> DecisionResult:
    reported = {key: facts.get(key) for key in ruleset["facts"]}
    matched = []
    for rule in ruleset["rules"]:
        if matches(rule["when"], facts):
            matched.append(rule)
            if rule["stop"]:
                break
    if not matched:
        default = ruleset["default"]
        return DecisionResult(default["decision"], [default["reason"]], [], False, reported)
    return aggregate_matches(matched, reported)


def aggregate_matches(matched: list[dict], facts: dict) -> DecisionResult:
    # The supplied PDFs define evaluation order but leave multi-match aggregation open.
    severity = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
    outcomes = [rule["then"] for rule in matched]
    verdict = max((outcome["decision"] for outcome in outcomes), key=severity.__getitem__)
    reasons = list(dict.fromkeys(outcome["reason"] for outcome in outcomes if outcome["reason"] != "NONE"))
    freeze = verdict == "DECLINE" and any(
        outcome["decision"] == "DECLINE" and outcome["freeze"] for outcome in outcomes
    )
    return DecisionResult(verdict, reasons or ["NONE"], [rule["id"] for rule in matched], freeze, facts)
