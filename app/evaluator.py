"""Deterministic evaluator for already-compiled Night Watch rules.

Compiled rule shape (compiler output):
  {"id": str, "priority": int, "enabled": bool,
   "when": condition,
   "then": {"decision": "APPROVE|HOLD|DECLINE", "reason": str,
            "freeze": bool (optional, defaults False)},
   "stop": bool}

Condition shapes are the Rule Language forms: {fact, op, value}, {all:[...]},
{any:[...]}, and {not: ...}.

`evaluate_rules(compiled_rules, facts, default)` returns a JSON-friendly dict:
  decision: final decision (last matching rule, otherwise default)
  reason_codes: distinct non-NONE matched reasons in encounter order; ["NONE"]
                when there are no reportable matched reasons
  matched_rules: matching IDs in evaluation order
  freeze: true iff final decision is DECLINE and at least one matched DECLINE
          rule requested freeze
  facts_read: sorted distinct keyword names referenced by enabled rules

Priority is ascending; ties use rule id ascending by Unicode/code-point order.
"""
from __future__ import annotations

import unicodedata
from typing import Any, Iterable

_MISSING = object()


def _strict_equal(a: Any, b: Any) -> bool:
    """JSON equality with no Python bool/int conflation."""
    if type(a) is not type(b):
        return False
    if isinstance(a, (dict, list)):
        return a == b
    return a == b


def _get_fact(facts: dict[str, Any], name: str) -> Any:
    """Accept canonical flat dotted-key maps and nested dictionaries."""
    if name in facts:
        return facts[name]
    cur: Any = facts
    for part in name.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _leaf(facts: dict[str, Any], node: dict[str, Any]) -> bool:
    name = node.get("fact")
    value = _get_fact(facts, name) if isinstance(name, str) else _MISSING
    op = node.get("op")

    if op == "is_missing":
        return value is _MISSING or value is None
    if value is _MISSING or value is None:
        return False

    rhs = node.get("value", _MISSING)
    if op in ("eq", "neq"):
        if rhs is _MISSING or type(value) is not type(rhs):
            return False
        equal = _strict_equal(value, rhs)
        return equal if op == "eq" else not equal

    if op in ("gt", "gte", "lt", "lte"):
        # The language's numeric domain is whole JSON integers; bool is not int.
        if type(value) is not int or type(rhs) is not int:
            return False
        return {"gt": value > rhs, "gte": value >= rhs,
                "lt": value < rhs, "lte": value <= rhs}[op]

    if op in ("in", "not_in"):
        if not isinstance(rhs, list):
            return False
        equal_any = any(_strict_equal(value, item) for item in rhs)
        return equal_any if op == "in" else not equal_any

    if op == "contains_any":
        if not isinstance(value, str) or not isinstance(rhs, list):
            return False
        if not all(isinstance(item, str) for item in rhs):
            return False
        haystack = unicodedata.normalize("NFC", value).lower()
        return any(unicodedata.normalize("NFC", item).lower() in haystack
                   for item in rhs)

    # Unknown/malformed operators fail closed; compiler is expected to emit valid ones.
    return False


def evaluate_condition(condition: dict[str, Any], facts: dict[str, Any]) -> bool:
    """Evaluate a condition tree as a total Boolean function (never raises)."""
    if not isinstance(condition, dict):
        return False
    if "fact" in condition:
        return _leaf(facts, condition)
    if "all" in condition:
        children = condition.get("all")
        return isinstance(children, list) and all(
            evaluate_condition(child, facts) for child in children
        )
    if "any" in condition:
        children = condition.get("any")
        return isinstance(children, list) and any(
            evaluate_condition(child, facts) for child in children
        )
    if "not" in condition:
        return not evaluate_condition(condition.get("not"), facts)
    return False


def _collect_fact_names(condition: Any, out: set[str]) -> None:
    if not isinstance(condition, dict):
        return
    if "fact" in condition and isinstance(condition.get("fact"), str):
        out.add(condition["fact"])
        return
    for key in ("all", "any"):
        children = condition.get(key)
        if isinstance(children, list):
            for child in children:
                _collect_fact_names(child, out)
    if "not" in condition:
        _collect_fact_names(condition["not"], out)


def evaluate_rules(
        compiled_rules: Iterable[dict[str, Any]],
        facts: dict[str, Any],
        default: dict[str, Any],
) -> dict[str, Any]:
    """Run enabled compiled rules and return decision/reasons/matches/freeze/read set.

    A matching rule replaces the current decision and reason (so the last match
    before a stop wins). All matched rule IDs are retained. `stop=True` terminates
    after that matching rule; a nonmatching stop rule has no effect.
    """
    rules = list(compiled_rules or [])
    enabled = [r for r in rules if r.get("enabled", True) is True]
    facts_read: set[str] = set()
    for rule in enabled:
        _collect_fact_names(rule.get("when"), facts_read)

    ordered = sorted(enabled, key=lambda r: (r.get("priority", 0), str(r.get("id", ""))))
    decision = default.get("decision", "APPROVE")
    default_reason = default.get("reason", "NONE")
    matched: list[str] = []
    reason_codes: list[str] = []
    freeze_requested_by_decline = False

    for rule in ordered:
        if not evaluate_condition(rule.get("when"), facts):
            continue
        outcome = rule.get("then") or {}
        rule_decision = outcome.get("decision", decision)
        rule_reason = outcome.get("reason", "NONE")
        decision = rule_decision
        matched.append(str(rule.get("id", "")))
        if rule_reason != "NONE" and rule_reason not in reason_codes:
            reason_codes.append(rule_reason)
        if rule_decision == "DECLINE" and outcome.get("freeze", False) is True:
            freeze_requested_by_decline = True
        if rule.get("stop", False) is True:
            break

    if not matched:
        reason_codes = [default_reason]
    elif not reason_codes:
        reason_codes = ["NONE"]

    return {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched,
        "freeze": decision == "DECLINE" and freeze_requested_by_decline,
        "facts_read": sorted(facts_read),
    }
