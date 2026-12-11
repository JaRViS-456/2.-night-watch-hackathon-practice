import json
import re
from dataclasses import dataclass, field

from .evaluator import fact_dependencies
from .features import FEATURES


class CompileError(ValueError):
    pass


REASONS = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
    "no fraud reason": "NONE",
}
REASON_PATTERN = "|".join(REASONS)
OUTCOME = re.compile(
    r"\b(approve|hold|decline)\b(?:\s+(?:it|(?:this|the) (?:event|transaction|payment|transfer)))?"
    r"(?=\s*,?\s*(?:for the analysts\s*,?\s*)?(?:as\b|with no fraud reason\b))"
)
STOP = re.compile(r"\b(?:and\s+)?(don't check any further rules|keep checking the rest)\b")
LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"|“[^”]*”')
NUMBER = r"(?<![\w-])-?[0-9]+(?![\w-])"
COMPARATORS = {
    "at least": "gte", "no more than": "lte", "more than": "gt", "less than": "lt",
    "or more": "gte", "or less": "lte", "exactly": "eq",
}
EVENTS = {
    r"(?:attempted )?logins?|log[ -]in attempts?": "LOGIN",
    r"device changes?": "DEVICE_CHANGE", r"sim swaps?": "SIM_SWAP",
    r"password resets?": "PASSWORD_RESET", r"beneficiary adds?|beneficiary additions?": "BENEFICIARY_ADD",
    r"transfers?": "TRANSFER", r"(?:mfs |mobile money )?cash[ -]?outs?": "MFS_CASHOUT",
    r"card (?:payments?|transactions?|purchases?)": "CARD_TXN", r"bill (?:payments?|pays?)": "BILL_PAY",
    r"salary credits?": "SALARY_CREDIT", r"(?:incoming )?remittances?": "REMITTANCE_IN",
    r"(?:analyst )?verdicts?": "ANALYST_VERDICT",
}
ENUMS = {
    "npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL",
    "online": "ONLINE", "pos": "POS", "point of sale": "POS", "fraud": "FRAUD",
    "fraudulent": "FRAUD", "legit": "LEGIT", "legitimate": "LEGIT",
    "student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS", "elderly": "ELDERLY",
    "expat family": "EXPAT_FAMILY", "expat_family": "EXPAT_FAMILY", "general": "GENERAL",
    "18-25": "18-25", "26-35": "26-35", "36-45": "36-45", "46-59": "46-59", "60+": "60+",
    "aged 60 or more": "60+", "age 60 or more": "60+", "60 or more": "60+", "60 or older": "60+",
}
LITERAL_TOKEN = r"__literal_([0-9]+)__"
NUMBER_WITH_UNIT = rf"({NUMBER})(?:\s+(?:taka|minutes?|days?|percent))?"
LIST_SEPARATOR = re.compile(
    r"\s*(?:[,;]\s*(?:and |or )?|\band\b|\bor\b(?!\s+(?:more|less|older)\b)|__join__)\s*"
)
FAILED_LOGIN_FILTER = re.compile(
    r"\b(?:(?:whose|where) (?:login )?)?success (?:equals|is equal to|is) false\b"
)
FEATURE_FILTERS = {
    "f.dev_big_60m": (
        r"\b(?:(?:amounts? (?:of |is |was )?|of )(?:at least 10000|10000(?: taka)? or more)"
        r"|at least 10000 taka|10000 taka or more)\b"
    ),
    "f.small_card_10m": (
        r"\b(?:(?:amounts? (?:of |is |was )?|of )(?:at most 100|no more than 100|100(?: taka)? or less)"
        r"|(?:at most|no more than) 100 taka|100 taka or less)\b"
    ),
}


@dataclass
class Phrases:
    strings: list[str] = field(default_factory=list)

    def protect_string(self, match: re.Match) -> str:
        original = match[0]
        try:
            text = json.loads(original) if original.startswith('"') else original[1:-1]
        except ValueError:
            text = original[1:-1]
        self.strings.append(text)
        return f"__literal_{len(self.strings) - 1}__"

    def literal(self, word: str):
        word = word.strip()
        if token := re.fullmatch(LITERAL_TOKEN, word):
            index = int(token[1])
            if index < len(self.strings):
                return self.strings[index]
            raise CompileError("Invalid quoted value")
        if number := re.fullmatch(NUMBER_WITH_UNIT, word):
            return int(number[1])
        if word in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[word]
        if word in ENUMS:
            return ENUMS[word]
        kind = event_kind(word)
        if kind:
            return kind
        raise CompileError(f"Unrecognized rule value: {word}")


def default_ruleset(source: dict) -> dict:
    return {"version": source["version"], "default": source["default"], "rules": [], "facts": []}


def compile_ruleset(source: dict) -> dict:
    result = default_ruleset(source)
    ordered = sorted((rule for rule in source["rules"] if rule["enabled"]), key=lambda rule: (rule["priority"], rule["id"]))
    for rule in ordered:
        try:
            result["rules"].append({"id": rule["id"], **compile_rule(rule["text"])})
        except CompileError as exc:
            raise CompileError(f"Rule {rule['id']}: {exc}") from exc
    result["facts"] = fact_dependencies(result["rules"])
    return result


def compile_rule(text: str) -> dict:
    phrases = Phrases()
    text = LITERAL.sub(phrases.protect_string, text)
    text = re.sub(r"\s+", " ", text.lower().translate(str.maketrans({"’": "'", "–": "-", "‑": "-"}))).strip()
    stops = list(STOP.finditer(text))
    if len(stops) != 1:
        raise CompileError("Expected one stop or continue instruction")
    stop = stops[0][1].startswith("don't")
    text = (text[:stops[0].start()] + " " + text[stops[0].end():]).strip()
    text = re.sub(r"(?:[.;,]\s*)?(?:once|when|if) (?:that |it |this (?:rule )?)matches[.,; ]*$", "", text).strip()
    outcomes = list(OUTCOME.finditer(text))
    if len(outcomes) != 1:
        raise CompileError("Expected one outcome")
    outcome = outcomes[0]
    after = text[outcome.end():]
    after_condition = re.search(r"\b(?:if|when)\b", after)
    if after_condition:
        action = after[:after_condition.start()]
        condition = after[after_condition.end():]
    else:
        action = after
        condition = text[:outcome.start()]
    reason = re.search(rf"\b({REASON_PATTERN})\b", action)
    if reason is None:
        raise CompileError("Expected an outcome reason")
    freeze = bool(re.search(r"\bfreeze the account\b", action))
    decision = outcome[1].upper()
    if freeze and decision != "DECLINE":
        raise CompileError("Freeze may only accompany decline")
    condition = re.sub(r"\s*,?\s*then\s*$", "", condition.strip())
    condition = re.sub(r"^(?:if|when)\s+", "", condition.strip())
    condition = prepare_condition(condition)
    return {"when": parse_condition(condition, phrases),
            "then": {"decision": decision, "reason": REASONS[reason[1]], "freeze": freeze}, "stop": stop}


KIND_WORDS = (
    r"(?:transfers?|mfs cash[ -]?outs?|card payments?|bill payments?|logins?|log[ -]in attempts?)"
)
KIND_LIST = re.compile(rf"{KIND_WORDS}(?:(?:\s*,\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+){KIND_WORDS})+")
LIST_OPERATOR = re.compile(
    r"\b(contains any of these(?:,? ignoring case)?|(?:is )?one of(?: these)?|(?:is )?none of(?: these)?)\s*:?\s*"
)


def prepare_condition(condition: str) -> str:
    condition = re.sub(r"\bon top of both of those\s+", "", condition)
    condition = re.sub(r"\b([a-z0-9]+) things(?: come together| are true| are met| hold)?\s*:", "all of these:", condition)
    condition = re.sub(r",\s*((?:also )?including (?:this|the current)\b)", r" \1", condition)
    condition = re.sub(
        r"(?:an? )?empty list of values(?:,? which is (?:never|always) true)?",
        "__empty_list__",
        condition,
    )
    condition = KIND_LIST.sub(lambda match: re.sub(r"\s*[,;]\s*|\s+(?:and|or)\s+", " __join__ ", match[0]), condition)
    return condition.strip(" .,:;")


def event_kind(text: str) -> str | None:
    for pattern, kind in EVENTS.items():
        if re.fullmatch(pattern, text):
            return kind
    return None


def boolean_separators(text: str):
    depth = 0
    tokens = re.finditer(r"[(),;]|\b(?:and|or)\b", text)
    for token in tokens:
        spelling = token[0]
        if spelling == "(":
            depth += 1
        elif spelling == ")":
            depth -= 1
        elif depth == 0:
            if spelling == "or" and re.match(r"\s+(?:more|less|older|null)\b", text[token.end():]):
                continue
            if spelling == "," and re.match(r"\s*(?:ignoring case|whichever|which is |in the (?:last|past)|rounded down)", text[token.end():]):
                continue
            yield token


def group_operator(separator: str, explicit: str | None) -> str:
    return "any" if separator == "or" or (explicit == "any" and separator in ",;") else "all"


def split_group_members(
    text: str, phrases: Phrases, explicit: str | None, named: bool, separators: list[re.Match], depth: int,
) -> dict | None:
    nested = re.search(r"[()]|\b(?:both|either|all of these|any (?:one )?of these|it is not the case that)\b", text)
    if nested:
        if not named:
            return None
        separators = [separator for separator in separators if separator[0] in ",;"]
    start = 0
    operator = explicit
    clauses = []
    for separator in separators:
        clause = text[start:separator.start()].strip(" .,;:")
        if not clause and separator[0] in ("and", "or"):
            start = separator.end()
            continue
        if LIST_OPERATOR.search(clause) and starts_with_list_item(text[separator.end():], phrases):
            continue
        current = explicit if named else group_operator(separator[0], explicit)
        if operator is not None and current != operator:
            return None
        clauses.append(clause)
        start = separator.end()
        operator = current
    if not clauses:
        return None
    clauses.append(text[start:].strip(" .,;:"))
    clauses = [re.sub(r"^(?:and|or)\s+", "", clause) for clause in clauses]
    try:
        children = [parse_condition(clause, phrases, depth + 1) for clause in clauses]
    except CompileError:
        return None
    return {operator: children}


def parse_condition(text: str, phrases: Phrases, depth: int = 0) -> dict:
    text = text.strip(" .,;:")
    if not text or depth > 12:
        raise CompileError("Incomplete or overly nested condition")
    if re.fullmatch(r"all of an? empty list of conditions.*", text):
        return {"all": []}
    if re.fullmatch(r"(?:any|any one) of an? empty list of conditions.*", text):
        return {"any": []}
    if text.startswith("(") and text.endswith(")") and not list(boolean_separators(text)):
        text = text[1:-1].strip()
    if negation := re.match(r"it is not the case that\s*:?\s*", text):
        return {"not": parse_condition(text[negation.end():], phrases, depth + 1)}

    group = re.match(r"(?:(all of these|any one of these|any of these)\s*:\s*|(both|either)\s+)", text)
    explicit = None
    if group:
        explicit = "all" if (group[1] or group[2]).startswith(("all", "both")) else "any"
        text = text[group.end():]

    separators = list(boolean_separators(text))
    if separators:
        members = split_group_members(text, phrases, explicit, bool(group and group[1]), separators, depth)
        if members is not None:
            return members
    for separator in separators:
        if LIST_OPERATOR.search(text[:separator.start()]) and starts_with_list_item(text[separator.end():], phrases):
            continue
        op = group_operator(separator[0], explicit)
        if explicit is not None and op != explicit:
            continue
        left, right = text[:separator.start()], text[separator.end():]
        right = re.sub(r"^\s*(?:and|or)\s+", "", right)
        try:
            first = parse_condition(left, phrases, depth + 1)
            second = parse_condition(right, phrases, depth + 1)
        except CompileError:
            continue
        return {op: first.get(op, [first]) + second.get(op, [second])}
    if explicit is not None:
        raise CompileError("Incomplete explicit group")
    return parse_leaf(text, phrases)


def window_minutes(text: str) -> int | None:
    patterns = (
        r"\b([0-9]+)[ -]minutes? (?:before|preceding|prior to|leading up to)\b",
        r"\b(?:past|last|previous|preceding) ([0-9]+)[ -]minutes?\b",
        r"\b([0-9]+)[ -]minutes? (?:window|lookback)\b",
    )
    for pattern in patterns:
        if found := re.search(pattern, text):
            return int(found[1])
    return None


def feature_keyword(text: str) -> str | None:
    window = window_minutes(text)
    failed = bool(re.search(r"fail(?:ed|ure|s)?\b|unsuccessful", text))
    login = bool(re.search(r"\blog(?:ins?|ged in|[ -]in)\b", text))
    device = "device" in text
    cash = bool(re.search(r"cash[ -]?out", text))
    transfer = "transfer" in text
    outgoing = "outgoing" in text or (transfer and cash and "card" in text and "bill" in text)
    sim = "sim" in text and "swap" in text
    reset = "password" in text and "reset" in text
    current = bool(re.search(r"includ(?:e|es|ing) (?:the current|this)\b|count(?:s|ing)? (?:this|the current)\b|\bup to and including\b", text))
    last = bool(re.search(r"\b(?:latest|last|most recent|minutes? (?:(?:or (?:more|less) )?ago|since)|time since)\b", text))
    shared_device = bool(re.search(r"(?:same|this|the current|that) device\b|\bdevice(?:'s| has| used by)\b|(?:on|from) (?:the|a) device\b", text))
    different = bool(re.search(r"\b(?:different|distinct|unique)\b", text))
    sum_amounts = bool(re.search(r"\b(?:sum|combined|total(?: amount| value| of)|sum of amounts)\b", text))
    peak = bool(re.search(r"\b(?:largest|biggest|highest|max(?:imum)?)\b", text))
    if window is None:
        if "memo" in text and last:
            return "f.last_out_memo" if cash or outgoing else "f.last_memo"
        if reset and last and "method" in text:
            return "f.last_reset_method"
        if device and "change" in text and last and re.search(r"new device|moved to|switched to", text):
            return "f.new_device"
        if sim and (last or "swapped" in text or "elapsed" in text):
            return "f.mins_since_sim_swap"
        if last and reset:
            return "f.mins_since_reset"
        if last and device and "change" in text:
            return "f.mins_since_device_change"
        if last and login:
            return "f.mins_since_fail" if failed else "f.mins_since_login"
        if last and outgoing:
            return "f.mins_since_out"
        return None

    if failed and login:
        if current:
            return "unknown"
        if shared_device:
            return "f.dev_fail_30m" if window == 30 else "unknown"
        return "f.failed_25m" if window == 25 else feature_window(f"f.failed_logins_{window}m")
    if different and device and login:
        if re.search(r"\b(?:different|distinct|unique) (?:customers|customer (?:ids?|identifiers?)|people)\b", text):
            return "f.dev_people_60m" if window == 60 and shared_device and transfer and not current else "unknown"
        return "f.devices_60m" if window == 60 and not transfer and not current else "unknown"
    if transfer and cash and shared_device:
        if window == 60 and not current and re.search(FEATURE_FILTERS["f.dev_big_60m"], text):
            return "f.dev_big_60m"
        return "unknown"
    if "agent" in text and cash and different:
        return "f.agents_90m" if window == 90 and current else "unknown"
    if "payee" in text and ("sender" in text or "sending" in text or different) and transfer:
        return {
            (15, True): "f.senders_15m", (30, True): "f.cp_senders_30m",
            (60, True): "f.senders_to_cp_60m", (60, False): "f.payers_60m",
        }.get((window, current), "unknown")
    if outgoing:
        if sum_amounts:
            return "f.out_sum_30m_inc" if window == 30 and current else feature_window(f"f.out_sum_{window}m", current)
        if window == 60 and not current:
            return "f.out_cnt_60m"
        return feature_window(f"f.out_count_{window}m", current)
    if "card" in text and re.search(r"payment|transaction|purchase|charge", text):
        if peak:
            return {(120, True): "f.card_max_120m", (30, False): "f.card_max_30m"}.get((window, current), "unknown")
        if window == 10 and not current and re.search(FEATURE_FILTERS["f.small_card_10m"], text):
            return "f.small_card_10m"
        return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}.get(window, "unknown") if not current else "unknown"
    if cash:
        return {(45, True): "f.cash_max_45m", (60, False): "f.cash_count_60m",
                (10, False): "f.cashouts_10m"}.get((window, peak), "unknown") if not current else "unknown"
    if "bill" in text and "payment" in text:
        return "f.bills_20m" if window == 20 and not current else "unknown"
    if transfer and sum_amounts and login:
        return "f.cust_amt_60m" if window == 60 and not current else "unknown"
    if transfer and sum_amounts and re.search(
        r"\bnew payee|\bnever paid|\bfirst (?:seen|payment date) (?:is|was) (?:missing|null)\b", text
    ):
        return "f.out_new_sum_90m" if window == 90 and not current else "unknown"
    if transfer and peak:
        return "f.tr_max_60m" if window == 60 and not current else "unknown"
    return "unknown"


def feature_window(name: str, current: bool = False) -> str:
    return name if name in FEATURES and not current else "unknown"


FIELD_PHRASES = (
    (r"\b(?:available|spendable) balance\b|\baccount balance\b|\bcould still spend\b", "account.balance"),
    (r"\b(?:dhaka |clock |local )?hour\b|\bhour of (?:the day|day)\b", "txn.hour"),
    (r"\b(?:outside|away from|in|matches?) (?:the customer's |their )?(?:home (?:city|district|geo)|usual (?:city|district))", "txn.geo_is_home"),
    (r"\bpercent(?:age)?\b.*\bmonthly\b|\bmonthly\b.*\bpercent(?:age)?\b", "txn.amount_pct_of_monthly_avg"),
    (r"\b(?:days? (?:since|ago)|calendar days?)\b.*\b(?:first paid|first seen|payee)\b|\b(?:payee|first paid|first seen)\b.*\bdays?\b", "counterparty.first_seen_days"),
    (r"\b(?:payee|beneficiary)\b.*\b(?:analysts?|confirmed|fraudster)\b|\bconfirmed fraud", "counterparty.confirmed_fraud"),
    (r"\bbeneficiary\b.*\b(?:minutes?|since)\b|\b(?:minutes?|since)\b.*\b(?:added|saved).*\b(?:payee|beneficiary)\b", "counterparty.mins_since_beneficiary_add"),
    (r"\b(?:new payee|payee is new|never (?:been )?paid|never paid before|first time (?:paying|sending))\b", "counterparty.is_new"),
    (r"\b(?:event|transaction|payment) (?:kind|type)\b|\btype of (?:event|payment)\b", "event.type"),
    (r"\b(?:counterparty|payee)(?:'s)? (?:account|identifier|id)\b", "event.counterparty.account_id"),
    (r"\b(?:counterparty|payee)(?:'s)? bank\b", "event.counterparty.bank"),
    (r"\b(?:counterparty|payee)(?:'s)? name\b", "event.counterparty.name"),
    (r"\bfirst (?:seen|payment date|paid on)\b", "event.counterparty.first_seen"),
    (r"\bbeneficiary(?:'s)? (?:account|identifier|id)\b", "event.beneficiary.account_id"),
    (r"\bbeneficiary(?:'s)? bank\b", "event.beneficiary.bank"),
    (r"\bbeneficiary(?:'s)? name\b", "event.beneficiary.name"),
    (r"\bmerchant(?:'s)? (?:country|location country)\b", "event.merchant.country"),
    (r"\bmerchant(?:'s)? (?:category|type)\b|\bwhat the merchant sells\b", "event.merchant.category"),
    (r"\bmerchant(?:'s)? (?:id|identifier)\b", "event.merchant.id"),
    (r"\b(?:biller|bill)(?:'s)? (?:category|type)\b|\bkind of bill\b", "event.biller_category"),
    (r"\b(?:remittance|source)(?:'s)? (?:country|origin)\b|\bcountry.*remittance\b", "event.source_country"),
    (r"\bsalary(?:'s)? (?:source|payer)\b|\bwho paid the salary\b", "event.source"),
    (r"\b(?:reset method|how .*password was reset|method .*reset)\b", "event.method"),
    (r"\bold device\b|\bdevice before the change\b", "event.old_device_id"),
    (r"\bnew device\b|\bdevice after the change\b", "event.new_device_id"),
    (r"\baverage monthly (?:outgoing|spending|outflow)\b|\bmonthly outgoing average\b", "event.customer.avg_monthly_out"),
    (r"\baccount age\b|\bdays since (?:the )?account was opened\b|\baccount (?:is|was) .*days old\b", "event.customer.account_age_days"),
    (r"\b(?:last active|last activity|inactive|dormant)\b", "event.customer.last_active_days"),
    (r"\b(?:home|usual) (?:city|district|geo|location)\b", "event.customer.home_geo"),
    (r"\b(?:customer )?(?:segment|age band|age group)\b|\belderly customers?\b|\bcustomer is (?:a |an )?(?:student|salaried|business|elderly|expat family|general)\b", "event.customer.segment"),
    (r"\b(?:aged|age|age band|age group)\b", "event.customer.age_band"),
    (r"\bcustomer(?:'s)? (?:id|identifier)\b", "event.customer.id"),
    (r"\b(?:source |sender's |customer's )?account (?:id|identifier)\b", "event.account_id"),
    (r"\b(?:mfs )?agent(?:'s)?(?: id| identifier)?\b", "event.agent_id"),
    (r"\bcard (?:id|identifier|number)\b|\bcard used\b", "event.card_id"),
    (r"\bdevice (?:id|identifier|used)\b", "event.device_id"),
    (r"\b(?:memo|customer note|payment note)\b", "event.memo"),
    (r"\b(?:rail|sent by|sent over|sent via|via npsb|via beftn|via rtgs|internal transfer)\b", "event.rail"),
    (r"\b(?:entry mode|online|point of sale|pos)\b", "event.entry_mode"),
    (r"\b(?:referenced sequence|reference sequence|earlier event sequence)\b", "event.ref_seq"),
    (r"\bverdict\b", "event.verdict"),
    (r"\blogin\b.*\b(?:success|succeed|failed|successful|worked|true|false)\w*\b", "event.success"),
    (r"\b(?:geo|city|district|event location)\b", "event.geo"),
    (r"\b(?:amount|transaction value|payment value)\b", "event.amount"),
)


def choose_fact(text: str) -> str:
    special = feature_keyword(text)
    if special is not None:
        return special
    if re.search(r"\b(?:age band|age group|aged)\b", text):
        return "event.customer.age_band"
    for pattern, fact in FIELD_PHRASES:
        if re.search(pattern, text):
            return fact
    if implicit_event_type(text) is not None:
        return "event.type"
    return "unknown"


def implicit_event_type(text: str) -> str | None:
    simple = re.search(r"(?:^|\b)(?:it's|it is|this is|is) (?:an? )?(.+)$", text)
    if simple:
        return event_kind(simple[1])
    return event_kind(text)


def leaf(fact: str, op: str, value=None) -> dict:
    return {"fact": fact, "op": op, "value": value}


def starts_with_list_item(text: str, phrases: Phrases) -> bool:
    text = re.sub(r"^\s*(?:and |or )?(?:the (?:number|string|boolean) )?", "", text)
    if re.match(r"__literal_[0-9]+__\b", text):
        return True
    word = LIST_SEPARATOR.split(text, maxsplit=1)[0].strip(" .:;")
    try:
        phrases.literal(word)
    except CompileError:
        return False
    return True


def read_list(text: str, phrases: Phrases) -> list:
    if text.strip(" .:") == "__empty_list__":
        return []
    items = LIST_SEPARATOR.split(text.strip(" .:"))
    return [phrases.literal(re.sub(r"^the (?:number|string|boolean)\s+", "", item)) for item in items if item]


def parse_leaf(text: str, phrases: Phrases) -> dict:
    if re.fullmatch(r"__literal_[0-9]+__", text):
        raise CompileError("List value does not name a fact")
    if FAILED_LOGIN_FILTER.search(text) and window_minutes(text) is not None:
        text = FAILED_LOGIN_FILTER.sub("that failed", text)
    if found := LIST_OPERATOR.search(text):
        phrase = found[1]
        op = "contains_any" if phrase.startswith("contains") else "not_in" if "none" in phrase else "in"
        values = read_list(text[found.end():], phrases)
        if op == "contains_any" and any(not isinstance(value, str) for value in values):
            raise CompileError("Substring lists must contain strings")
        return leaf(choose_fact(text[:found.start()]), op, values)
    if missing := re.search(r"\bis (?:missing or null|missing|null)\s*$", text):
        return leaf(choose_fact(text[:missing.start()]), "is_missing")

    comparison = re.search(
        r"\b(?P<operator>is not equal to|is something other than|is equal to|equals|is exactly)\s+"
        r"(?:the (?:number|string|boolean)\s+)?(?P<value>.+)$", text,
    )
    if comparison:
        op = "neq" if comparison["operator"] in ("is not equal to", "is something other than") else "eq"
        fact = choose_fact(text[:comparison.start()])
        return leaf(fact, op, phrases.literal(comparison["value"]))

    fact = choose_fact(text)
    if fact == "event.customer.age_band" and (age := re.search(r"\b(18-25|26-35|36-45|46-59|60\+|60 or more)(?![0-9])", text)):
        return leaf(fact, "eq", "60+" if age[1] == "60 or more" else age[1])
    if numeric := number_comparison(text, fact):
        return leaf(fact, *numeric)
    if fact == "counterparty.is_new" or fact == "counterparty.confirmed_fraud":
        return leaf(fact, "eq", not bool(re.search(r"\bfalse\b|\bis not\b", text)))
    if fact == "txn.geo_is_home":
        return leaf(fact, "eq", not bool(re.search(r"\bfalse\b|\boutside\b|\baway from\b|\bis not\b", text)))
    if fact == "event.success":
        return leaf(fact, "eq", not bool(re.search(r"\bfalse\b|\bfail\w*\b|\bunsuccessful\b", text)))
    if fact == "event.type" and (kind := implicit_event_type(text)):
        return leaf(fact, "eq", kind)
    if quoted := re.search(r"\b(__literal_[0-9]+__)\s*$", text):
        return leaf(fact, "eq", phrases.literal(quoted[1]))
    if boolean := re.search(r"\b(true|false|null)\s*$", text):
        return leaf(fact, "eq", phrases.literal(boolean[1]))
    if fact == "event.rail" and (rail := re.search(r"\b(npsb|beftn|rtgs|internal)\b", text)):
        return leaf(fact, "eq", ENUMS[rail[1]])
    if fact == "event.customer.segment" and (segment := re.search(r"\b(student|salaried|business|elderly|expat family|general)\b", text)):
        return leaf(fact, "eq", ENUMS[segment[1]])
    if fact == "event.entry_mode" and (mode := re.search(r"\b(online|point of sale|pos)\b", text)):
        return leaf(fact, "eq", ENUMS[mode[1]])
    if fact == "event.verdict" and (verdict := re.search(r"\b(fraudulent|fraud|legitimate|legit)\b", text)):
        return leaf(fact, "eq", ENUMS[verdict[1]])
    if equality := re.search(rf"\b(?:is|was|of)\s+({NUMBER})(?:\s+taka)?\s*$", text):
        return leaf(fact, "eq", int(equality[1]))
    raise CompileError(f"Unrecognized condition: {text}")


def numeric_comparisons(text: str):
    prefix = rf"\b(no more than|at least|more than|less than|exactly)\s+({NUMBER})"
    suffix = rf"{NUMBER_WITH_UNIT}(?:\s+ago)?\s+(or more|or less)\b"
    for match in re.finditer(prefix, text):
        yield match.start(), match[1], int(match[2])
    for match in re.finditer(suffix, text):
        yield match.start(), match[2], int(match[1])


def number_comparison(text: str, fact: str) -> tuple[str, int] | None:
    if fact in FEATURE_FILTERS:
        text = re.sub(FEATURE_FILTERS[fact], "", text, count=1)
    comparison = min(numeric_comparisons(text), default=None)
    if comparison is not None:
        _, op, amount = comparison
        return COMPARATORS[op], amount
    return None
