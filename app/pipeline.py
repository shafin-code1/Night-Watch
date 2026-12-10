from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

DHAKA_TZ = ZoneInfo("Asia/Dhaka")

MONEY_IN_TYPES = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})
MONEY_OUT_TYPES = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


class LedgerLike(Protocol):
    """Expected interface for app/ledger.py."""

    def get_available_balance(self, account_id: str) -> int: ...

    def credit(self, account_id: str, amount: int) -> int: ...

    def debit(self, account_id: str, amount: int) -> int: ...

    def reserve_hold(self, seq: int, account_id: str, amount: int, event: dict[str, Any]) -> int: ...

    def resolve_hold(self, ref_seq: int, verdict: str) -> bool: ...


class EvaluatorLike(Protocol):
    """Expected interface for app/rules/evaluator.py."""

    def evaluate(
        self,
        event: dict[str, Any],
        facts: dict[str, Any],
        ruleset: dict[str, Any] | None,
    ) -> dict[str, Any]: ...


class FeatureComputerLike(Protocol):
    """Expected interface for app/features.py."""

    def compute_facts(
        self,
        event: dict[str, Any],
        session_state: Any,
        ruleset: dict[str, Any] | None,
    ) -> dict[str, Any]: ...


@dataclass
class HoldRecord:
    seq: int
    account_id: str
    amount: int
    dhaka_hour: int
    event_type: str
    counterparty_account_id: str | None = None
    rail: str | None = None
    status: str = "OPEN"  # "OPEN" | "FRAUD" | "LEGIT"


@dataclass
class PipelineSessionState:
    """Minimal fallback session state if a caller passes a plain object/dict."""

    session_id: str
    config: dict[str, Any] = field(default_factory=dict)
    ruleset: dict[str, Any] | None = None
    balances: dict[str, int] = field(default_factory=dict)
    reserved: dict[int, int] = field(default_factory=dict)
    frozen_accounts: set[str] = field(default_factory=set)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    holds: dict[int, HoldRecord] = field(default_factory=dict)
    hold_counts_by_hour: dict[int, int] = field(default_factory=dict)
    responses_by_seq: dict[int, dict[str, Any]] = field(default_factory=dict)
    processed_events: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PipelineDependencies:
    """Injectable collaborators so pipeline works with real or stub modules."""

    get_available_balance: Callable[[Any, str], int]
    apply_money_in: Callable[[Any, str, int], int]
    apply_approve_out: Callable[[Any, str, int, dict[str, Any]], int]
    apply_hold_out: Callable[[Any, int, str, int, dict[str, Any]], int]
    resolve_hold_verdict: Callable[[Any, int, str, HoldRecord], None]
    compute_facts: Callable[[Any, dict[str, Any], dict[str, Any] | None], dict[str, Any]]
    evaluate_rules: Callable[[Any, dict[str, Any], dict[str, Any] | None], dict[str, Any]]


def _parse_dhaka_hour(ts_value: Any) -> int:
    if isinstance(ts_value, datetime):
        dt = ts_value.astimezone(DHAKA_TZ) if ts_value.tzinfo else ts_value.replace(tzinfo=DHAKA_TZ)
        return dt.hour
    if isinstance(ts_value, str):
        dt = datetime.fromisoformat(ts_value)
        dt = dt.astimezone(DHAKA_TZ) if dt.tzinfo else dt.replace(tzinfo=DHAKA_TZ)
        return dt.hour
    raise ValueError(f"Invalid timestamp for Dhaka hour: {ts_value!r}")


def _ensure_state_containers(session_state: Any) -> None:
    if not hasattr(session_state, "frozen_accounts") or session_state.frozen_accounts is None:
        session_state.frozen_accounts = set()
    if not hasattr(session_state, "confirmed_fraud_payees") or session_state.confirmed_fraud_payees is None:
        session_state.confirmed_fraud_payees = set()
    if not hasattr(session_state, "holds") or session_state.holds is None:
        session_state.holds = {}
    if not hasattr(session_state, "hold_counts_by_hour") or session_state.hold_counts_by_hour is None:
        session_state.hold_counts_by_hour = {}
    if not hasattr(session_state, "responses_by_seq") or session_state.responses_by_seq is None:
        session_state.responses_by_seq = {}
    if not hasattr(session_state, "processed_events") or session_state.processed_events is None:
        session_state.processed_events = []
    if not hasattr(session_state, "balances") or session_state.balances is None:
        session_state.balances = {}
    if not hasattr(session_state, "reserved") or session_state.reserved is None:
        session_state.reserved = {}


def _get_hold_capacity_per_hour(session_state: Any) -> int:
    config = getattr(session_state, "config", None) or {}
    if isinstance(config, dict):
        if "hold_capacity_per_hour" in config and config["hold_capacity_per_hour"] is not None:
            return int(config["hold_capacity_per_hour"])
        inner = config.get("config")
        if isinstance(inner, dict) and inner.get("hold_capacity_per_hour") is not None:
            return int(inner["hold_capacity_per_hour"])
    cap = getattr(session_state, "hold_capacity_per_hour", None)
    return int(cap) if cap is not None else 0


def _get_active_ruleset(session_state: Any) -> dict[str, Any] | None:
    ruleset = getattr(session_state, "ruleset", None)
    if ruleset is not None:
        return ruleset
    config = getattr(session_state, "config", None)
    if isinstance(config, dict):
        if isinstance(config.get("rules"), dict):
            return config["rules"]
        inner = config.get("config")
        if isinstance(inner, dict) and isinstance(inner.get("rules"), dict):
            return inner["rules"]
    return None


def _default_get_available_balance(state: Any, account_id: str) -> int:
    ledger = getattr(state, "ledger", None)
    if ledger is not None and hasattr(ledger, "get_available_balance"):
        return int(ledger.get_available_balance(account_id))
    bal = int(state.balances.get(account_id, 0))
    res = int(state.reserved_by_account.get(account_id, 0)) if hasattr(state, "reserved_by_account") else 0
    return bal - res


def _default_apply_money_in(state: Any, account_id: str, amount: int) -> int:
    ledger = getattr(state, "ledger", None)
    if ledger is not None and hasattr(ledger, "credit"):
        return int(ledger.credit(account_id, amount))
    state.balances[account_id] = int(state.balances.get(account_id, 0)) + amount
    return _default_get_available_balance(state, account_id)


def _default_apply_approve_out(state: Any, account_id: str, amount: int, event: dict[str, Any]) -> int:
    ledger = getattr(state, "ledger", None)
    if ledger is not None and hasattr(ledger, "debit"):
        new_avail = int(ledger.debit(account_id, amount))
    else:
        state.balances[account_id] = int(state.balances.get(account_id, 0)) - amount
        new_avail = _default_get_available_balance(state, account_id)

    if event.get("type") == "TRANSFER" and event.get("rail") == "INTERNAL":
        cp = event.get("counterparty") or {}
        cp_acct = cp.get("account_id")
        if isinstance(cp_acct, str) and cp_acct.startswith("A-"):
            if ledger is not None and hasattr(ledger, "credit"):
                ledger.credit(cp_acct, amount)
            else:
                state.balances[cp_acct] = int(state.balances.get(cp_acct, 0)) + amount
    return new_avail


def _default_apply_hold_out(state: Any, seq: int, account_id: str, amount: int, event: dict[str, Any]) -> int:
    ledger = getattr(state, "ledger", None)
    if ledger is not None and hasattr(ledger, "reserve_hold"):
        return int(ledger.reserve_hold(seq, account_id, amount, event))
    if not hasattr(state, "reserved_by_account"):
        state.reserved_by_account = {}
    state.reserved_by_account[account_id] = int(state.reserved_by_account.get(account_id, 0)) + amount
    state.reserved[seq] = amount
    return _default_get_available_balance(state, account_id)


def _default_resolve_hold_verdict(state: Any, ref_seq: int, verdict: str, hold: HoldRecord) -> None:
    ledger = getattr(state, "ledger", None)
    if ledger is not None and hasattr(ledger, "resolve_hold"):
        ledger.resolve_hold(ref_seq, verdict)
        if verdict == "LEGIT" and hold.event_type == "TRANSFER" and hold.rail == "INTERNAL":
            if hold.counterparty_account_id and hold.counterparty_account_id.startswith("A-"):
                if hasattr(ledger, "credit"):
                    ledger.credit(hold.counterparty_account_id, hold.amount)
        return

    if not hasattr(state, "reserved_by_account"):
        state.reserved_by_account = {}
    reserved_amt = int(state.reserved.pop(ref_seq, hold.amount))
    state.reserved_by_account[hold.account_id] = max(
        0, int(state.reserved_by_account.get(hold.account_id, 0)) - reserved_amt
    )

    if verdict == "FRAUD":
        # Reservation is released back to sender's available balance (no debit applied).
        return
    if verdict == "LEGIT":
        # Reservation becomes a final debit on the sender account.
        state.balances[hold.account_id] = int(state.balances.get(hold.account_id, 0)) - hold.amount
        if hold.event_type == "TRANSFER" and hold.rail == "INTERNAL":
            if hold.counterparty_account_id and hold.counterparty_account_id.startswith("A-"):
                state.balances[hold.counterparty_account_id] = (
                    int(state.balances.get(hold.counterparty_account_id, 0)) + hold.amount
                )


def _default_compute_facts(state: Any, event: dict[str, Any], ruleset: dict[str, Any] | None) -> dict[str, Any]:
    features_mod = getattr(state, "features", None)
    if features_mod is not None and hasattr(features_mod, "compute_facts"):
        return dict(features_mod.compute_facts(event, state, ruleset))
    return {}


def _default_evaluate_rules(state: Any, event: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    evaluator = getattr(state, "evaluator", None)
    ruleset = _get_active_ruleset(state)
    if evaluator is not None and hasattr(evaluator, "evaluate"):
        return dict(evaluator.evaluate(event, facts, ruleset))
    default_cfg = (ruleset or {}).get("default") or {}
    return {
        "decision": default_cfg.get("decision", "APPROVE"),
        "reason_codes": [default_cfg.get("reason", "NONE")],
        "matched_rules": [],
        "freeze": False,
    }


DEFAULT_DEPENDENCIES = PipelineDependencies(
    get_available_balance=_default_get_available_balance,
    apply_money_in=_default_apply_money_in,
    apply_approve_out=_default_apply_approve_out,
    apply_hold_out=_default_apply_hold_out,
    resolve_hold_verdict=_default_resolve_hold_verdict,
    compute_facts=_default_compute_facts,
    evaluate_rules=_default_evaluate_rules,
)


def _ack_response() -> dict[str, Any]:
    return {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def _handle_analyst_verdict(session_state: Any, event: dict[str, Any], deps: PipelineDependencies) -> None:
    ref_seq = event.get("ref_seq")
    verdict = event.get("verdict")
    if not isinstance(ref_seq, int) or verdict not in ("FRAUD", "LEGIT"):
        return

    # Find target event from already-processed history (in the past, not future).
    target_event: dict[str, Any] | None = None
    for past in session_state.processed_events:
        if past.get("seq") == ref_seq:
            target_event = past
            break

    if target_event is None:
        return

    # A FRAUD verdict on a TRANSFER marks the payee as confirmed fraud for later transfers,
    # regardless of what was decided about that transfer, and repeated verdicts change nothing more.
    if verdict == "FRAUD" and target_event.get("type") == "TRANSFER":
        cp = target_event.get("counterparty") or {}
        cp_acct = cp.get("account_id")
        if isinstance(cp_acct, str) and cp_acct:
            session_state.confirmed_fraud_payees.add(cp_acct)

    stored_resp = session_state.responses_by_seq.get(ref_seq)
    hold = session_state.holds.get(ref_seq)
    if stored_resp is None or stored_resp.get("decision") != "HOLD" or hold is None:
        return

    if hold.status != "OPEN":
        return

    hold.status = verdict
    deps.resolve_hold_verdict(session_state, ref_seq, verdict, hold)


def _format_explanation(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    facts: dict[str, Any] | None = None,
    detail: str | None = None,
) -> str:
    if detail:
        return detail
    rules_part = ",".join(matched_rules) if matched_rules else "default"
    reasons_part = ",".join(reason_codes)
    if facts:
        facts_str = ", ".join(f"{k}={v}" for k, v in facts.items())
        return f"{decision} by {rules_part} ({reasons_part}); facts: {facts_str}."
    return f"{decision} by {rules_part} ({reasons_part})."


def process_event(
    event: dict[str, Any],
    session_state: Any,
    deps: PipelineDependencies = DEFAULT_DEPENDENCIES,
) -> dict[str, Any]:
    """
    Process a single validated, non-duplicate event in its night sequence order.
    Returns the response dict (HTTP 200 body) and stores it under event["seq"].
    """
    _ensure_state_containers(session_state)

    seq: int = event["seq"]
    event_type: str = event["type"]

    # Record event in history before/as it is processed (non-duplicate valid event).
    session_state.processed_events.append(event)

    if event_type == "ANALYST_VERDICT":
        _handle_analyst_verdict(session_state, event, deps)
        resp = _ack_response()
        session_state.responses_by_seq[seq] = resp
        return resp

    is_money_in = event_type in MONEY_IN_TYPES
    is_money_out = event_type in MONEY_OUT_TYPES

    if not is_money_in and not is_money_out:
        resp = _ack_response()
        session_state.responses_by_seq[seq] = resp
        return resp

    account_id: str = event["account_id"]
    amount: int = int(event["amount"])

    # Step 1: Money coming in -> credit (even if frozen) and APPROVE with ["NONE"], no rules.
    if is_money_in:
        balance_after = deps.apply_money_in(session_state, account_id, amount)
        resp = {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": balance_after,
            "facts": {},
            "explanation": _format_explanation(
                "APPROVE",
                ["NONE"],
                [],
                detail=f"APPROVE money-in ({event_type}) of {amount} Taka to {account_id}; balance_after={balance_after}.",
            ),
        }
        session_state.responses_by_seq[seq] = resp
        return resp

    # Money-out path: Step 2 -> Frozen account
    current_avail = deps.get_available_balance(session_state, account_id)
    if account_id in session_state.frozen_accounts:
        resp = {
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_FROZEN"],
            "matched_rules": [],
            "actions": [],
            "balance_after": current_avail,
            "facts": {},
            "explanation": _format_explanation(
                "DECLINE",
                ["ACCOUNT_FROZEN"],
                [],
                detail=f"DECLINE money-out from frozen account {account_id}; balance_after={current_avail}.",
            ),
        }
        session_state.responses_by_seq[seq] = resp
        return resp

    # Step 3: Insufficient funds
    if current_avail < amount:
        resp = {
            "decision": "DECLINE",
            "reason_codes": ["INSUFFICIENT_FUNDS"],
            "matched_rules": [],
            "actions": [],
            "balance_after": current_avail,
            "facts": {},
            "explanation": _format_explanation(
                "DECLINE",
                ["INSUFFICIENT_FUNDS"],
                [],
                detail=(
                    f"DECLINE money-out of {amount} Taka from {account_id}: "
                    f"available balance {current_avail} is insufficient."
                ),
            ),
        }
        session_state.responses_by_seq[seq] = resp
        return resp

    # Step 4: Evaluate live ruleset (compute facts/features for events reaching rule engine)
    ruleset = _get_active_ruleset(session_state)
    facts = deps.compute_facts(session_state, event, ruleset)
    eval_result = deps.evaluate_rules(session_state, event, facts)

    decision: str = eval_result.get("decision", "APPROVE")
    reason_codes: list[str] = list(eval_result.get("reason_codes") or ["NONE"])
    matched_rules: list[str] = list(eval_result.get("matched_rules") or [])
    rule_requests_freeze: bool = bool(eval_result.get("freeze", False))

    # Step 5: Hold capacity (counted by Dhaka clock hour of held event's ts; only final HOLDs consume capacity)
    if decision == "HOLD":
        dhaka_hour = _parse_dhaka_hour(event["ts"])
        capacity = _get_hold_capacity_per_hour(session_state)
        used_in_hour = session_state.hold_counts_by_hour.get(dhaka_hour, 0)
        if used_in_hour >= capacity:
            decision = "APPROVE"
            reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
            rule_requests_freeze = False
        else:
            session_state.hold_counts_by_hour[dhaka_hour] = used_in_hour + 1

    # Step 6: Freeze (final decision is DECLINE and any matched DECLINE rule requested freeze)
    actions: list[dict[str, Any]] = []
    if decision == "DECLINE" and rule_requests_freeze:
        session_state.frozen_accounts.add(account_id)
        actions = [{"type": "FREEZE", "account_id": account_id}]

    # Step 7: Apply money effect, set balance_after, and store response
    if decision == "APPROVE":
        balance_after = deps.apply_approve_out(session_state, account_id, amount, event)
    elif decision == "HOLD":
        dhaka_hour = _parse_dhaka_hour(event["ts"])
        cp = event.get("counterparty") or {}
        cp_acct = cp.get("account_id") if isinstance(cp, dict) else None
        session_state.holds[seq] = HoldRecord(
            seq=seq,
            account_id=account_id,
            amount=amount,
            dhaka_hour=dhaka_hour,
            event_type=event_type,
            counterparty_account_id=cp_acct if isinstance(cp_acct, str) else None,
            rail=event.get("rail") if isinstance(event.get("rail"), str) else None,
            status="OPEN",
        )
        balance_after = deps.apply_hold_out(session_state, seq, account_id, amount, event)
    else:
        # DECLINE changes nothing on money
        balance_after = deps.get_available_balance(session_state, account_id)

    resp = {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts,
        "explanation": _format_explanation(decision, reason_codes, matched_rules, facts=facts),
    }
    session_state.responses_by_seq[seq] = resp
    return resp