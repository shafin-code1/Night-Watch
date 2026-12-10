"""Deterministic natural-English rule compiler for Night Watch (Rule Language §1–§2)."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any


class RuleCompilationError(ValueError):
    """Raised when a ruleset or rule text cannot be deterministically compiled."""


VALID_DECISIONS = frozenset({"APPROVE", "HOLD", "DECLINE"})
VALID_REASONS = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)
VALID_OPERATORS = frozenset(
    {
        "eq",
        "neq",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "not_in",
        "contains_any",
        "is_missing",
    }
)

EVENT_FIELDS = frozenset(
    {
        "event.type",
        "event.amount",
        "event.account_id",
        "event.customer.id",
        "event.customer.segment",
        "event.customer.age_band",
        "event.customer.account_age_days",
        "event.customer.last_active_days",
        "event.customer.avg_monthly_out",
        "event.customer.home_geo",
        "event.geo",
        "event.device_id",
        "event.rail",
        "event.memo",
        "event.counterparty.account_id",
        "event.counterparty.bank",
        "event.counterparty.name",
        "event.counterparty.first_seen",
        "event.agent_id",
        "event.card_id",
        "event.merchant.id",
        "event.merchant.category",
        "event.merchant.country",
        "event.entry_mode",
        "event.biller_category",
        "event.source",
        "event.source_country",
        "event.success",
        "event.old_device_id",
        "event.new_device_id",
        "event.method",
        "event.beneficiary.account_id",
        "event.beneficiary.bank",
        "event.beneficiary.name",
        "event.ref_seq",
        "event.verdict",
    }
)

BUILTIN_FACTS = frozenset(
    {
        "account.balance",
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg",
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)

FIXED_FEATURES = frozenset(
    {
        "f.agents_90m",
        "f.bills_20m",
        "f.card_30m",
        "f.card_cnt_5m",
        "f.card_count_10m",
        "f.card_max_120m",
        "f.card_max_30m",
        "f.card_txn_15m",
        "f.cash_count_60m",
        "f.cash_max_45m",
        "f.cashouts_10m",
        "f.cp_senders_30m",
        "f.cust_amt_60m",
        "f.dev_big_60m",
        "f.dev_fail_30m",
        "f.dev_people_60m",
        "f.devices_60m",
        "f.failed_25m",
        "f.last_memo",
        "f.last_out_memo",
        "f.last_reset_method",
        "f.mins_since_device_change",
        "f.mins_since_fail",
        "f.mins_since_login",
        "f.mins_since_out",
        "f.mins_since_reset",
        "f.mins_since_sim_swap",
        "f.new_device",
        "f.out_cnt_60m",
        "f.out_new_sum_90m",
        "f.out_sum_30m_inc",
        "f.payers_60m",
        "f.senders_15m",
        "f.senders_to_cp_60m",
        "f.small_card_10m",
        "f.tr_max_60m",
    }
)

FAILED_LOGIN_WINDOWS = frozenset({20, 30, 45, 60})
OUT_COUNT_WINDOWS = frozenset({10, 15, 20, 25, 30})
OUT_SUM_WINDOWS = frozenset({15, 30, 60, 90})

ALL_FEATURES = (
    FIXED_FEATURES
    | {f"f.failed_logins_{n}m" for n in FAILED_LOGIN_WINDOWS}
    | {f"f.out_count_{n}m" for n in OUT_COUNT_WINDOWS}
    | {f"f.out_sum_{n}m" for n in OUT_SUM_WINDOWS}
)
ALL_KEYWORDS = EVENT_FIELDS | BUILTIN_FACTS | ALL_FEATURES

REASON_PHRASES: list[tuple[str, str]] = [
    ("as an account takeover", "ACCOUNT_TAKEOVER"),
    ("as mule activity", "MULE_ACTIVITY"),
    ("as a social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("as card testing", "CARD_TESTING"),
    ("as a dormant reactivation", "DORMANT_REACTIVATION"),
    ("with no fraud reason", "NONE"),
]

FORBIDDEN_OUTCOME_WORDS = re.compile(
    r"\b(?:stop|block|reject|flag|allow)\b", re.IGNORECASE
)
VAGUE_BOUNDARY_WORDS = re.compile(
    r"\b(?:over|under|above|below|within|between|around|about)\b|\bup to\b",
    re.IGNORECASE,
)

# Exact keyword phrase mappings (case-insensitive normalized English).
EXACT_FACT_PHRASES: dict[str, str] = {
    # Event fields
    "event type": "event.type",
    "the event type": "event.type",
    "amount": "event.amount",
    "the amount": "event.amount",
    "transaction amount": "event.amount",
    "the transaction amount": "event.amount",
    "account id": "event.account_id",
    "the account id": "event.account_id",
    "customer id": "event.customer.id",
    "the customer id": "event.customer.id",
    "customer segment": "event.customer.segment",
    "the customer's segment": "event.customer.segment",
    "the customer segment": "event.customer.segment",
    "customer age band": "event.customer.age_band",
    "the customer's age band": "event.customer.age_band",
    "the customer age band": "event.customer.age_band",
    "account age in days": "event.customer.account_age_days",
    "the customer's account age in days": "event.customer.account_age_days",
    "days since the account was opened": "event.customer.account_age_days",
    "days since the customer was last active before tonight": "event.customer.last_active_days",
    "the customer's last active days": "event.customer.last_active_days",
    "average monthly outgoing amount": "event.customer.avg_monthly_out",
    "the customer's average monthly outgoing amount": "event.customer.avg_monthly_out",
    "the customer's home geo": "event.customer.home_geo",
    "home geo": "event.customer.home_geo",
    "geo": "event.geo",
    "the geo": "event.geo",
    "device id": "event.device_id",
    "the device id": "event.device_id",
    "the device used": "event.device_id",
    "rail": "event.rail",
    "the rail": "event.rail",
    "the transfer rail": "event.rail",
    "memo": "event.memo",
    "the memo": "event.memo",
    "payee account": "event.counterparty.account_id",
    "the payee's account": "event.counterparty.account_id",
    "the payee account": "event.counterparty.account_id",
    "counterparty account id": "event.counterparty.account_id",
    "payee bank": "event.counterparty.bank",
    "the payee's bank": "event.counterparty.bank",
    "payee name": "event.counterparty.name",
    "the payee's name": "event.counterparty.name",
    "payee first seen": "event.counterparty.first_seen",
    "first seen": "event.counterparty.first_seen",
    "agent id": "event.agent_id",
    "the agent id": "event.agent_id",
    "card id": "event.card_id",
    "the card id": "event.card_id",
    "the card used": "event.card_id",
    "merchant id": "event.merchant.id",
    "the merchant id": "event.merchant.id",
    "merchant category": "event.merchant.category",
    "the merchant's category": "event.merchant.category",
    "the merchant category": "event.merchant.category",
    "merchant country": "event.merchant.country",
    "the merchant's country": "event.merchant.country",
    "the merchant country": "event.merchant.country",
    "entry mode": "event.entry_mode",
    "the entry mode": "event.entry_mode",
    "biller category": "event.biller_category",
    "the biller category": "event.biller_category",
    "source": "event.source",
    "the source": "event.source",
    "source country": "event.source_country",
    "the source country": "event.source_country",
    "login success": "event.success",
    "whether the login worked": "event.success",
    "old device id": "event.old_device_id",
    "the old device id": "event.old_device_id",
    "new device id": "event.new_device_id",
    "the new device id": "event.new_device_id",
    "reset method": "event.method",
    "the reset method": "event.method",
    "beneficiary account id": "event.beneficiary.account_id",
    "beneficiary bank": "event.beneficiary.bank",
    "beneficiary name": "event.beneficiary.name",
    "ref seq": "event.ref_seq",
    "verdict": "event.verdict",
    # Built-in facts
    "account balance": "account.balance",
    "the account balance": "account.balance",
    "available balance before this event": "account.balance",
    "hour of day in dhaka": "txn.hour",
    "the hour in dhaka": "txn.hour",
    "txn hour": "txn.hour",
    "whether geo is home geo": "txn.geo_is_home",
    "whether the geo is the customer's home geo": "txn.geo_is_home",
    "amount as percentage of monthly average": "txn.amount_pct_of_monthly_avg",
    "whether the payee is new": "counterparty.is_new",
    "payee is new": "counterparty.is_new",
    "days since payee was first seen": "counterparty.first_seen_days",
    "whether the payee is confirmed fraud": "counterparty.confirmed_fraud",
    "whether the payee is a confirmed fraudster": "counterparty.confirmed_fraud",
    "minutes since beneficiary was added": "counterparty.mins_since_beneficiary_add",
    # Fixed features
    "number of different agents in the 90 minutes before this event": "f.agents_90m",
    "number of bill payments in the 20 minutes before this event": "f.bills_20m",
    "number of card payments in the 30 minutes before this event": "f.card_30m",
    "number of card payments in the 5 minutes before this event": "f.card_cnt_5m",
    "number of card payments in the 10 minutes before this event": "f.card_count_10m",
    "largest card payment amount in the 120 minutes before this event": "f.card_max_120m",
    "largest card payment amount in the 30 minutes before this event": "f.card_max_30m",
    "number of card payments in the 15 minutes before this event": "f.card_txn_15m",
    "number of mfs cash-outs by this customer in the 60 minutes before this event": "f.cash_count_60m",
    "largest mfs cash-out amount in the 45 minutes before this event": "f.cash_max_45m",
    "number of mfs cash-outs from this account in the 10 minutes before this event": "f.cashouts_10m",
    "number of different sender accounts to this payee in the 30 minutes before this event": "f.cp_senders_30m",
    "sum of transfer or login amounts for this customer in the 60 minutes before this event": "f.cust_amt_60m",
    "number of large transfers or mfs cash-outs on this device in the 60 minutes before this event": "f.dev_big_60m",
    "number of failed logins on this device in the 30 minutes before this event": "f.dev_fail_30m",
    "number of different customers on this device in the 60 minutes before this event": "f.dev_people_60m",
    "number of different devices used for logins by this customer in the 60 minutes before this event": "f.devices_60m",
    "number of failed logins for this customer in the 25 minutes before this event": "f.failed_25m",
    "memo of the latest earlier transfer on this account": "f.last_memo",
    "memo of the latest earlier transfer or mfs cash-out on this account": "f.last_out_memo",
    "method of the latest earlier password reset for this customer": "f.last_reset_method",
    "minutes since the latest device change for this customer": "f.mins_since_device_change",
    "minutes since the latest failed login for this customer": "f.mins_since_fail",
    "minutes since the latest successful login for this customer": "f.mins_since_login",
    "minutes since the latest outgoing payment on this account": "f.mins_since_out",
    "minutes since the latest password reset for this customer": "f.mins_since_reset",
    "minutes since the customer's latest sim swap": "f.mins_since_sim_swap",
    "minutes since the latest sim swap": "f.mins_since_sim_swap",
    "new device id from the latest device change for this customer": "f.new_device",
    "number of outgoing payments in the 60 minutes before this event": "f.out_cnt_60m",
    "sum of transfers to new payees in the 90 minutes before this event": "f.out_new_sum_90m",
    "sum of outgoing payments including this event in the 30 minutes before this event": "f.out_sum_30m_inc",
    "number of different sender accounts to this payee in the 60 minutes before this event": "f.payers_60m",
    "number of different sender accounts to this payee including this event in the 15 minutes before this event": "f.senders_15m",
    "number of different sender accounts to this payee including this event in the 60 minutes before this event": "f.senders_to_cp_60m",
    "number of small card payments in the 10 minutes before this event": "f.small_card_10m",
    "largest transfer amount on this account in the 60 minutes before this event": "f.tr_max_60m",
}

SEGMENT_MAP: dict[str, str] = {
    "student": "STUDENT",
    "salaried": "SALARIED",
    "business": "BUSINESS",
    "elderly": "ELDERLY",
    "elderly customers": "ELDERLY",
    "expat_family": "EXPAT_FAMILY",
    "expat family": "EXPAT_FAMILY",
    "general": "GENERAL",
}

AGE_BAND_MAP: dict[str, str] = {
    "18-25": "18-25",
    "26-35": "26-35",
    "36-45": "36-45",
    "46-59": "46-59",
    "60+": "60+",
    "aged 60 or more": "60+",
    "60 or more": "60+",
}

RAIL_MAP: dict[str, str] = {
    "npsb": "NPSB",
    "beftn": "BEFTN",
    "rtgs": "RTGS",
    "internal": "INTERNAL",
}

ENTRY_MODE_MAP: dict[str, str] = {
    "online": "ONLINE",
    "pos": "POS",
}

VERDICT_MAP: dict[str, str] = {
    "fraud": "FRAUD",
    "legit": "LEGIT",
}


@dataclass(frozen=True)
class CompiledRule:
    """Compiled representation of a single enabled rule."""

    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    then: dict[str, Any]
    stop: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "priority": self.priority,
            "enabled": self.enabled,
            "when": self.when,
            "then": dict(self.then),
            "stop": self.stop,
        }


@dataclass(frozen=True)
class CompiledRuleset:
    """Compiled representation of an entire ruleset."""

    version: str
    default: dict[str, str]
    rules: list[CompiledRule] = field(default_factory=list)
    referenced_facts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "default": dict(self.default),
            "rules": [r.to_dict() for r in self.rules],
            "referenced_facts": list(self.referenced_facts),
        }


def collect_facts(condition: dict[str, Any], out: set[str]) -> None:
    """Collect all keyword facts referenced in a condition tree."""
    if "fact" in condition:
        fact_name = condition["fact"]
        if fact_name in ALL_KEYWORDS:
            out.add(fact_name)
        return
    if "all" in condition:
        for child in condition["all"]:
            collect_facts(child, out)
        return
    if "any" in condition:
        for child in condition["any"]:
            collect_facts(child, out)
        return
    if "not" in condition:
        collect_facts(condition["not"], out)


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def _parse_typed_literal(raw: str) -> Any:
    """Parse a literal value from rule text strictly according to Rule Language §1.7."""
    token = raw.strip()
    if not token:
        raise RuleCompilationError("Empty literal value")

    # Explicit typed phrasing: "the number 1", "the string \"7000\""
    m_num = re.fullmatch(r"the number (-?\d+)", token, flags=re.IGNORECASE)
    if m_num:
        return int(m_num.group(1))

    m_str = re.fullmatch(r'the string "([^"]*)"', token, flags=re.IGNORECASE)
    if m_str:
        return m_str.group(1)

    if re.fullmatch(r"true", token, flags=re.IGNORECASE):
        return True
    if re.fullmatch(r"false", token, flags=re.IGNORECASE):
        return False
    if re.fullmatch(r"null", token, flags=re.IGNORECASE):
        return None

    # Quoted string literal (preserves exact characters, case, spacing, and Bangla)
    if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
        return token[1:-1]

    # Integer with optional "Taka" or "minutes" suffix
    m_int = re.fullmatch(r"(-?\d+)(?:\s+(?:taka|minutes))?", token, flags=re.IGNORECASE)
    if m_int:
        return int(m_int.group(1))

    # Enum mappings
    low = token.lower()
    if low in SEGMENT_MAP:
        return SEGMENT_MAP[low]
    if low in AGE_BAND_MAP:
        return AGE_BAND_MAP[low]
    if low in RAIL_MAP:
        return RAIL_MAP[low]
    if low in ENTRY_MODE_MAP:
        return ENTRY_MODE_MAP[low]
    if low in VERDICT_MAP:
        return VERDICT_MAP[low]

    raise RuleCompilationError(f"Unsupported or ambiguous literal: {token!r}")


def _split_top_level_list(items_str: str) -> list[str]:
    """Split a comma-separated list while respecting double quotes."""
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in items_str:
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == "," and not in_quotes:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if in_quotes:
        raise RuleCompilationError("Unterminated quote in list")
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _resolve_fact_phrase(phrase: str) -> str:
    """Resolve a spoken fact/feature phrase to an exact keyword from §2."""
    cleaned = _normalize_ws(phrase)
    # Strip trailing qualifiers like "in the 10 minutes before this one" if attached
    cleaned_no_parens = _normalize_ws(
        re.sub(r"\([^)]*\)", "", cleaned)
    )
    candidates = [cleaned.lower(), cleaned_no_parens.lower()]
    for cand in candidates:
        if cand in EXACT_FACT_PHRASES:
            return EXACT_FACT_PHRASES[cand]

    # Parameterized failed logins: "failed to log in <N> or more times in the <W> minutes before this event"
    m_failed = re.fullmatch(
        r"(?:the customer has )?failed to log in .+? in the (\d+) minutes before this event",
        cleaned_no_parens,
        flags=re.IGNORECASE,
    )
    if m_failed:
        w = int(m_failed.group(1))
        if w not in FAILED_LOGIN_WINDOWS:
            raise RuleCompilationError(f"Unsupported failed_logins window: {w}")
        return f"f.failed_logins_{w}m"

    # Parameterized outgoing payment count: "... outgoing payments ... in the <W> minutes before this one/event"
    m_out_cnt = re.fullmatch(
        r"(?:the account has already sent|this account already made|the number of) .+?outgoing payments.+?in the (\d+) minutes before (?:this one|this event)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if m_out_cnt:
        w = int(m_out_cnt.group(1))
        if w not in OUT_COUNT_WINDOWS:
            raise RuleCompilationError(f"Unsupported out_count window: {w}")
        return f"f.out_count_{w}m"

    # Parameterized outgoing payment sum: "sum of outgoing payments ... in the <W> minutes before this event"
    m_out_sum = re.fullmatch(
        r"(?:the )?sum of outgoing payments.+?in the (\d+) minutes before (?:this one|this event)",
        cleaned_no_parens,
        flags=re.IGNORECASE,
    )
    if m_out_sum:
        w = int(m_out_sum.group(1))
        if w not in OUT_SUM_WINDOWS:
            raise RuleCompilationError(f"Unsupported out_sum window: {w}")
        return f"f.out_sum_{w}m"

    # SIM swap minutes since: "the customer's [latest] SIM was swapped <N> minutes ago or less"
    m_sim = re.fullmatch(
        r"(?:the customer's (?:latest )?sim was swapped|their sim was swapped).+",
        cleaned,
        flags=re.IGNORECASE,
    )
    if m_sim:
        return "f.mins_since_sim_swap"

    # New payee transfer: "it's a transfer to a payee [they have / this customer has] never paid before"
    m_new_payee = re.fullmatch(
        r"(?:it is|it's) a transfer to a payee (?:they have|this customer has) never paid before",
        cleaned,
        flags=re.IGNORECASE,
    )
    if m_new_payee:
        return "counterparty.is_new"

    raise RuleCompilationError(f"Unmapped or ambiguous fact phrase: {phrase!r}")


def _compile_leaf(clause: str) -> dict[str, Any]:
    """Compile a single atomic condition clause into a leaf dict."""
    text = _normalize_ws(clause).rstrip(".,;")
    if not text:
        raise RuleCompilationError("Empty condition clause")

    if VAGUE_BOUNDARY_WORDS.search(text):
        raise RuleCompilationError(f"Vague or forbidden boundary wording in: {text!r}")

    # Negation wrapper: "it is not the case that <expr>"
    m_not = re.fullmatch(r"it is not the case that (.+)", text, flags=re.IGNORECASE)
    if m_not:
        return {"not": _compile_condition(m_not.group(1))}

    # Special compound forms from Night 0 / §1.7:
    # 1) "<SIM swap phrase> <N> minutes ago or less" -> f.mins_since_sim_swap lte N
    m_sim_lte = re.fullmatch(
        r"((?:the customer's (?:latest )?sim was swapped|their sim was swapped))\s+(-?\d+)\s+minutes ago or less",
        text,
        flags=re.IGNORECASE,
    )
    if m_sim_lte:
        return {
            "fact": "f.mins_since_sim_swap",
            "op": "lte",
            "value": int(m_sim_lte.group(2)),
        }

    # 2) "it's a transfer to a payee they/this customer has never paid before" -> counterparty.is_new eq true
    if re.fullmatch(
        r"(?:it is|it's) a transfer to a payee (?:they have|this customer has) never paid before",
        text,
        flags=re.IGNORECASE,
    ):
        return {
            "fact": "counterparty.is_new",
            "op": "eq",
            "value": True,
        }

    # 3) Failed logins count: "... failed to log in <N> or more times in the <W> minutes before this event"
    m_fail_gte = re.fullmatch(
        r"(?:the customer has )?failed to log in (-?\d+) or more times in the (\d+) minutes before this event",
        text,
        flags=re.IGNORECASE,
    )
    if m_fail_gte:
        count_val = int(m_fail_gte.group(1))
        win = int(m_fail_gte.group(2))
        if win not in FAILED_LOGIN_WINDOWS:
            raise RuleCompilationError(f"Unsupported failed_logins window: {win}")
        return {
            "fact": f"f.failed_logins_{win}m",
            "op": "gte",
            "value": count_val,
        }

    # 4) Outgoing payment count: "... sent/made <N> or more / at least <N> outgoing payments (...) in the <W> minutes before ..."
    m_out_gte = re.fullmatch(
        r"(?:the account has already sent|this account already made)\s+(?:(-?\d+) or more|at least (-?\d+))\s+outgoing payments\s*(?:\([^)]*\))?\s+in the (\d+) minutes before (?:this one|this event)",
        text,
        flags=re.IGNORECASE,
    )
    if m_out_gte:
        raw_n = m_out_gte.group(1) if m_out_gte.group(1) is not None else m_out_gte.group(2)
        win = int(m_out_gte.group(3))
        if win not in OUT_COUNT_WINDOWS:
            raise RuleCompilationError(f"Unsupported out_count window: {win}")
        return {
            "fact": f"f.out_count_{win}m",
            "op": "gte",
            "value": int(raw_n),
        }

    # General "<lhs> is missing or null" -> is_missing
    m_missing = re.fullmatch(r"(.+?)\s+is missing or null", text, flags=re.IGNORECASE)
    if m_missing:
        fact_kw = _resolve_fact_phrase(m_missing.group(1))
        return {"fact": fact_kw, "op": "is_missing", "value": None}

    # General "<lhs> <comparator> <rhs>"
    comparator_patterns: list[tuple[str, re.Pattern[str]]] = [
        ("gte", re.compile(r"^(.+?)\s+(?:is\s+)?(?:(-?\d+)\s+or more|at least\s+(-?\d+))$", re.IGNORECASE)),
        ("lte", re.compile(r"^(.+?)\s+(?:is\s+)?(?:(-?\d+)\s+or less|no more than\s+(-?\d+))$", re.IGNORECASE)),
        ("gt", re.compile(r"^(.+?)\s+(?:is\s+)?more than\s+(.+)$", re.IGNORECASE)),
        ("lt", re.compile(r"^(.+?)\s+(?:is\s+)?less than\s+(.+)$", re.IGNORECASE)),
        ("neq", re.compile(r"^(.+?)\s+(?:is not equal to|is something other than)\s+(.+)$", re.IGNORECASE)),
        ("eq", re.compile(r"^(.+?)\s+(?:is equal to|equals|is)\s+(.+)$", re.IGNORECASE)),
    ]

    for op_name, pat in comparator_patterns:
        m = pat.match(text)
        if m:
            lhs = m.group(1)
            fact_kw = _resolve_fact_phrase(lhs)
            if op_name in {"gte", "lte"}:
                num_str = m.group(2) if m.group(2) is not None else m.group(3)
                return {"fact": fact_kw, "op": op_name, "value": int(num_str)}
            rhs = m.group(2)
            val = _parse_typed_literal(rhs)
            return {"fact": fact_kw, "op": op_name, "value": val}

    # List operators: "<lhs> is one of [these:] ..." / "<lhs> is none of [these:] ..." / "<lhs> contains any of these, ignoring case: ..."
    m_in = re.fullmatch(
        r"^(.+?)\s+is one of(?:\s+these)?:\s*(.+)$", text, flags=re.IGNORECASE
    )
    if m_in:
        fact_kw = _resolve_fact_phrase(m_in.group(1))
        items = [_parse_typed_literal(x) for x in _split_top_level_list(m_in.group(2))]
        return {"fact": fact_kw, "op": "in", "value": items}

    m_not_in = re.fullmatch(
        r"^(.+?)\s+is none of(?:\s+these)?:\s*(.+)$", text, flags=re.IGNORECASE
    )
    if m_not_in:
        fact_kw = _resolve_fact_phrase(m_not_in.group(1))
        items = [_parse_typed_literal(x) for x in _split_top_level_list(m_not_in.group(2))]
        return {"fact": fact_kw, "op": "not_in", "value": items}

    m_contains = re.fullmatch(
        r"^(.+?)\s+contains any of these, ignoring case:\s*(.+)$",
        text,
        flags=re.IGNORECASE,
    )
    if m_contains:
        fact_kw = _resolve_fact_phrase(m_contains.group(1))
        items = [_parse_typed_literal(x) for x in _split_top_level_list(m_contains.group(2))]
        return {"fact": fact_kw, "op": "contains_any", "value": items}

    raise RuleCompilationError(f"Unsupported or ambiguous condition clause: {text!r}")


def _split_top_level_conjunction(expr: str) -> list[str]:
    """Split on ', and ' or ' and ' outside quotes and parentheses."""
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    depth = 0
    i = 0
    low = expr.lower()
    n = len(expr)

    while i < n:
        ch = expr[i]
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            i += 1
            continue
        if not in_quotes:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0:
                if low.startswith(", and ", i):
                    parts.append("".join(buf).strip())
                    buf = []
                    i += 6
                    continue
                if low.startswith(" and ", i):
                    parts.append("".join(buf).strip())
                    buf = []
                    i += 5
                    continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_top_level_disjunction(expr: str) -> list[str]:
    """Split on ' or ' outside quotes and parentheses."""
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    depth = 0
    i = 0
    low = expr.lower()
    n = len(expr)

    while i < n:
        ch = expr[i]
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            i += 1
            continue
        if not in_quotes:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0 and low.startswith(" or ", i):
                parts.append("".join(buf).strip())
                buf = []
                i += 4
                continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _compile_condition(expr: str) -> dict[str, Any]:
    """Compile a boolean condition expression into all/any/not/leaf structure."""
    text = _normalize_ws(expr).rstrip(".,;")
    if not text:
        raise RuleCompilationError("Empty condition expression")

    # Strip outer matching parens if present
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        in_quotes = False
        wraps_all = True
        for idx, ch in enumerate(text):
            if ch == '"':
                in_quotes = not in_quotes
            elif not in_quotes:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and idx < len(text) - 1:
                        wraps_all = False
                        break
        if wraps_all and depth == 0:
            return _compile_condition(text[1:-1])

    # Negation: "it is not the case that ..."
    m_not = re.fullmatch(r"it is not the case that (.+)", text, flags=re.IGNORECASE)
    if m_not:
        return {"not": _compile_condition(m_not.group(1))}

    # Explicit "either <A> or <B>"
    m_either = re.fullmatch(r"either (.+)", text, flags=re.IGNORECASE)
    if m_either:
        branches = _split_top_level_disjunction(m_either.group(1))
        if len(branches) >= 2:
            return {"any": [_compile_condition(b) for b in branches]}

    # Explicit "both <A> and <B>"
    m_both = re.fullmatch(r"both (.+)", text, flags=re.IGNORECASE)
    if m_both:
        branches = _split_top_level_conjunction(m_both.group(1))
        if len(branches) >= 2:
            return {"all": [_compile_condition(b) for b in branches]}

    # Conjunction: "A, and B" / "A and B"
    conj_parts = _split_top_level_conjunction(text)
    if len(conj_parts) > 1:
        # Reject ungrouped bare mixed "A and B or C"
        for part in conj_parts:
            if len(_split_top_level_disjunction(part)) > 1:
                raise RuleCompilationError(f"Ambiguous mixed conjunction/disjunction: {text!r}")
        return {"all": [_compile_condition(p) for p in conj_parts]}

    # Disjunction: "A or B"
    disj_parts = _split_top_level_disjunction(text)
    if len(disj_parts) > 1:
        return {"any": [_compile_condition(p) for p in disj_parts]}

    return _compile_leaf(text)


def _extract_stop_flag(text: str) -> tuple[str, bool]:
    """Extract and validate required stop clause from rule text."""
    stop_pat = re.compile(
        r",?\s*(?:and\s+)?don't check any further rules\.?\s*$",
        flags=re.IGNORECASE,
    )
    cont_pat = re.compile(
        r",?\s*(?:and\s+)?keep checking the rest\.?\s*$",
        flags=re.IGNORECASE,
    )

    m_stop = stop_pat.search(text)
    m_cont = cont_pat.search(text)

    if m_stop and m_cont:
        raise RuleCompilationError("Conflicting stop/continue clauses in rule text")
    if m_stop:
        return text[: m_stop.start()].strip(), True
    if m_cont:
        return text[: m_cont.start()].strip(), False

    raise RuleCompilationError("Missing required stop or continue clause in rule text")


def _extract_outcome(rem: str) -> tuple[str, dict[str, Any]]:
    """Extract decision, reason, and freeze from an outcome fragment."""
    working = _normalize_ws(rem).rstrip(".,;")

    if FORBIDDEN_OUTCOME_WORDS.search(working):
        raise RuleCompilationError(f"Forbidden outcome word in: {working!r}")

    freeze = False
    m_freeze = re.search(
        r",?\s*(?:and\s+)?freeze the account\s*$", working, flags=re.IGNORECASE
    )
    if m_freeze:
        freeze = True
        working = working[: m_freeze.start()].strip().rstrip(",")

    decision: str | None = None
    for word, code in (("decline it", "DECLINE"), ("hold it", "HOLD"), ("approve it", "APPROVE")):
        if re.search(rf"\b{re.escape(word)}\b", working, flags=re.IGNORECASE):
            if decision is not None:
                raise RuleCompilationError(f"Multiple decisions found in outcome: {rem!r}")
            decision = code
            working = re.sub(rf"\b{re.escape(word)}\b", "", working, flags=re.IGNORECASE).strip()

    if decision is None:
        raise RuleCompilationError(f"Missing decision in outcome: {rem!r}")

    if freeze and decision != "DECLINE":
        raise RuleCompilationError("Freeze is only allowed on DECLINE rules")

    reason: str | None = None
    for phrase, code in REASON_PHRASES:
        if re.search(re.escape(phrase), working, flags=re.IGNORECASE):
            if reason is not None:
                raise RuleCompilationError(f"Multiple reasons found in outcome: {rem!r}")
            reason = code
            working = re.sub(re.escape(phrase), "", working, flags=re.IGNORECASE).strip()

    if reason is None:
        raise RuleCompilationError(f"Missing reason code phrase in outcome: {rem!r}")

    # Clean stray connectors like "for the analysts" or "when ..."
    cleaned_leftover = re.sub(
        r"\b(?:for the analysts|when|on top of both of those|once that matches)\b",
        "",
        working,
        flags=re.IGNORECASE,
    )
    cleaned_leftover = re.sub(r"[,:\s]+", "", cleaned_leftover)
    if cleaned_leftover:
        raise RuleCompilationError(f"Unparsed outcome tokens in: {rem!r}")

    return "", {"decision": decision, "reason": reason, "freeze": freeze}


def _compile_single_rule_text(rule_text: str) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Parse a single rule's English text into (when_condition, then_dict, stop_bool)."""
    if not isinstance(rule_text, str) or not rule_text.strip():
        raise RuleCompilationError("Rule text must be a non-empty string")

    body_without_stop, stop_flag = _extract_stop_flag(_normalize_ws(rule_text))

    # Pattern A: "If <cond>, then <outcome>"
    m_if_then = re.fullmatch(
        r"if\s+(.+?),\s*then\s+(.+)", body_without_stop, flags=re.IGNORECASE
    )
    if m_if_then:
        cond_part = m_if_then.group(1)
        outcome_part = m_if_then.group(2)
        _, then_obj = _extract_outcome(outcome_part)
        when_obj = _compile_condition(cond_part)
        return when_obj, then_obj, stop_flag

    # Pattern B: "<outcome> when three things come together: <item1>, <item2>, and <item3>."
    m_three = re.fullmatch(
        r"(.+?)\s+when three things come together:\s*(.+)",
        body_without_stop,
        flags=re.IGNORECASE,
    )
    if m_three:
        outcome_part = m_three.group(1)
        list_part = m_three.group(2)
        _, then_obj = _extract_outcome(outcome_part)
        items = _split_top_level_conjunction(list_part)
        if len(items) != 3:
            raise RuleCompilationError(
                f"Expected 3 items after 'three things come together:', got {len(items)}"
            )
        when_obj = {"all": [_compile_condition(item) for item in items]}
        return when_obj, then_obj, stop_flag

    # Pattern C: "<outcome> when <cond>"
    m_when = re.fullmatch(
        r"(.+?)\s+when\s+(.+)", body_without_stop, flags=re.IGNORECASE
    )
    if m_when:
        outcome_part = m_when.group(1)
        cond_part = m_when.group(2)
        _, then_obj = _extract_outcome(outcome_part)
        when_obj = _compile_condition(cond_part)
        return when_obj, then_obj, stop_flag

    raise RuleCompilationError(f"Unsupported rule sentence structure: {rule_text!r}")


def compile_ruleset(ruleset: dict[str, Any]) -> CompiledRuleset:
    """Compile a ruleset dict into a deterministic CompiledRuleset.

    Only enabled rules are compiled and retained, ordered by (priority, id).
    Raises RuleCompilationError if any enabled rule text cannot be compiled.
    """
    if not isinstance(ruleset, dict):
        raise RuleCompilationError("Ruleset must be a JSON object")

    version = ruleset.get("version")
    if not isinstance(version, str) or not version:
        raise RuleCompilationError("Ruleset missing valid 'version'")

    default_cfg = ruleset.get("default")
    if not isinstance(default_cfg, dict):
        raise RuleCompilationError("Ruleset missing valid 'default'")

    default_decision = default_cfg.get("decision")
    default_reason = default_cfg.get("reason")
    if default_decision not in VALID_DECISIONS or default_reason not in VALID_REASONS:
        raise RuleCompilationError("Invalid default decision or reason in ruleset")

    raw_rules = ruleset.get("rules")
    if not isinstance(raw_rules, list):
        raise RuleCompilationError("Ruleset 'rules' must be a list")

    enabled_raw = [r for r in raw_rules if isinstance(r, dict) and r.get("enabled") is True]
    enabled_raw.sort(key=lambda r: (int(r["priority"]), str(r["id"])))

    compiled_rules: list[CompiledRule] = []
    fact_set: set[str] = set()

    for raw in enabled_raw:
        rule_id = str(raw["id"])
        priority = int(raw["priority"])
        text = raw.get("text", "")
        when_obj, then_obj, stop_flag = _compile_single_rule_text(text)
        collect_facts(when_obj, fact_set)
        compiled_rules.append(
            CompiledRule(
                id=rule_id,
                priority=priority,
                enabled=True,
                when=when_obj,
                then=then_obj,
                stop=stop_flag,
            )
        )

    return CompiledRuleset(
        version=version,
        default={"decision": default_decision, "reason": default_reason},
        rules=compiled_rules,
        referenced_facts=sorted(fact_set),
    )