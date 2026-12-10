from __future__ import annotations

from typing import Any

from app.pipeline import PipelineDependencies, PipelineSessionState, process_event


def _make_deps(
    rule_outcome: dict[str, Any] | None = None,
    facts_out: dict[str, Any] | None = None,
) -> PipelineDependencies:
    outcome = rule_outcome or {
        "decision": "APPROVE",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "freeze": False,
    }
    facts = facts_out if facts_out is not None else {}

    def eval_fn(state: Any, event: dict[str, Any], computed_facts: dict[str, Any]) -> dict[str, Any]:
        # Support dynamic rule outcomes keyed by seq if supplied as dict mapping seq -> outcome
        if isinstance(outcome, dict) and event.get("seq") in outcome:
            return dict(outcome[event["seq"]])
        return dict(outcome)

    def facts_fn(state: Any, event: dict[str, Any], ruleset: dict[str, Any] | None) -> dict[str, Any]:
        return dict(facts)

    base = PipelineDependencies(
        get_available_balance=lambda s, acct: int(s.balances.get(acct, 0))
        - int(getattr(s, "reserved_by_account", {}).get(acct, 0)),
        apply_money_in=lambda s, acct, amt: (
            s.balances.__setitem__(acct, int(s.balances.get(acct, 0)) + amt)
            or (int(s.balances.get(acct, 0)) - int(getattr(s, "reserved_by_account", {}).get(acct, 0)))
        ),
        apply_approve_out=lambda s, acct, amt, ev: _approve_out(s, acct, amt, ev),
        apply_hold_out=lambda s, seq, acct, amt, ev: _hold_out(s, seq, acct, amt, ev),
        resolve_hold_verdict=lambda s, ref_seq, verdict, hold: _resolve_hold(s, ref_seq, verdict, hold),
        compute_facts=facts_fn,
        evaluate_rules=eval_fn,
    )
    return base


def _approve_out(state: Any, acct: str, amt: int, ev: dict[str, Any]) -> int:
    state.balances[acct] = int(state.balances.get(acct, 0)) - amt
    if ev.get("type") == "TRANSFER" and ev.get("rail") == "INTERNAL":
        cp_acct = (ev.get("counterparty") or {}).get("account_id")
        if isinstance(cp_acct, str) and cp_acct.startswith("A-"):
            state.balances[cp_acct] = int(state.balances.get(cp_acct, 0)) + amt
    res = int(getattr(state, "reserved_by_account", {}).get(acct, 0))
    return int(state.balances.get(acct, 0)) - res


def _hold_out(state: Any, seq: int, acct: str, amt: int, ev: dict[str, Any]) -> int:
    if not hasattr(state, "reserved_by_account"):
        state.reserved_by_account = {}
    state.reserved_by_account[acct] = int(state.reserved_by_account.get(acct, 0)) + amt
    state.reserved[seq] = amt
    return int(state.balances.get(acct, 0)) - int(state.reserved_by_account[acct])


def _resolve_hold(state: Any, ref_seq: int, verdict: str, hold: Any) -> None:
    if not hasattr(state, "reserved_by_account"):
        state.reserved_by_account = {}
    reserved_amt = int(state.reserved.pop(ref_seq, hold.amount))
    state.reserved_by_account[hold.account_id] = max(
        0, int(state.reserved_by_account.get(hold.account_id, 0)) - reserved_amt
    )
    if verdict == "LEGIT":
        state.balances[hold.account_id] = int(state.balances.get(hold.account_id, 0)) - hold.amount
        if hold.event_type == "TRANSFER" and hold.rail == "INTERNAL":
            if hold.counterparty_account_id and hold.counterparty_account_id.startswith("A-"):
                state.balances[hold.counterparty_account_id] = (
                    int(state.balances.get(hold.counterparty_account_id, 0)) + hold.amount
                )


def test_non_money_event_returns_ack() -> None:
    state = PipelineSessionState(session_id="S-1", balances={"A-1": 10000})
    ev = {
        "session_id": "S-1",
        "seq": 2,
        "type": "LOGIN",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:01+06:00",
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }
    resp = process_event(ev, state, _make_deps())
    assert resp == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def test_money_in_bypasses_rules_and_credits_even_when_frozen() -> None:
    state = PipelineSessionState(
        session_id="S-2",
        balances={"A-1": 5000},
        frozen_accounts={"A-1"},
    )
    called_rules = False

    def spy_eval(s: Any, ev: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
        nonlocal called_rules
        called_rules = True
        return {"decision": "DECLINE", "reason_codes": ["MULE_ACTIVITY"], "matched_rules": ["R-1"], "freeze": True}

    deps = _make_deps()
    deps = PipelineDependencies(
        **{**deps.__dict__, "evaluate_rules": spy_eval},
    )

    ev = {
        "session_id": "S-2",
        "seq": 2,
        "type": "SALARY_CREDIT",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
        "account_id": "A-1",
        "amount": 25000,
        "source": "Employer",
    }
    resp = process_event(ev, state, deps)
    assert called_rules is False
    assert resp["decision"] == "APPROVE"
    assert resp["reason_codes"] == ["NONE"]
    assert resp["matched_rules"] == []
    assert resp["balance_after"] == 30000
    assert "A-1" in state.frozen_accounts


def test_frozen_account_declines_money_out_before_rules() -> None:
    state = PipelineSessionState(
        session_id="S-3",
        balances={"A-1": 50000},
        frozen_accounts={"A-1"},
    )
    ev = {
        "session_id": "S-3",
        "seq": 2,
        "type": "CARD_TXN",
        "ts": "2026-12-10T22:10:00+06:00",
        "received_at": "2026-12-10T22:10:00+06:00",
        "account_id": "A-1",
        "amount": 1000,
        "card_id": "CD-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
        "entry_mode": "POS",
    }
    resp = process_event(ev, state, _make_deps())
    assert resp["decision"] == "DECLINE"
    assert resp["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert resp["matched_rules"] == []
    assert resp["actions"] == []
    assert resp["balance_after"] == 50000


def test_insufficient_funds_declines_without_mutating_balance() -> None:
    state = PipelineSessionState(session_id="S-4", balances={"A-1": 400})
    ev = {
        "session_id": "S-4",
        "seq": 2,
        "type": "BILL_PAY",
        "ts": "2026-12-10T22:10:00+06:00",
        "received_at": "2026-12-10T22:10:00+06:00",
        "account_id": "A-1",
        "amount": 500,
        "biller_category": "ELECTRICITY",
    }
    resp = process_event(ev, state, _make_deps())
    assert resp["decision"] == "DECLINE"
    assert resp["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert resp["matched_rules"] == []
    assert resp["balance_after"] == 400


def test_hold_capacity_by_dhaka_hour_converts_excess_hold_to_approve() -> None:
    state = PipelineSessionState(
        session_id="S-5",
        config={"hold_capacity_per_hour": 1},
        balances={"A-1": 100000},
    )
    deps = _make_deps(
        rule_outcome={
            "decision": "HOLD",
            "reason_codes": ["ACCOUNT_TAKEOVER"],
            "matched_rules": ["R-HOLD-1"],
            "freeze": False,
        },
        facts_out={"txn.hour": 23},
    )

    ev1 = {
        "session_id": "S-5",
        "seq": 2,
        "type": "MFS_CASHOUT",
        "ts": "2026-12-10T23:10:00+06:00",
        "received_at": "2026-12-10T23:10:00+06:00",
        "account_id": "A-1",
        "amount": 10000,
        "agent_id": "AG-1",
        "geo": "Dhaka",
    }
    r1 = process_event(ev1, state, deps)
    assert r1["decision"] == "HOLD"
    assert r1["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert r1["matched_rules"] == ["R-HOLD-1"]
    assert r1["balance_after"] == 90000

    # Second hold in same Dhaka hour 23 exceeds capacity=1 -> becomes APPROVE with HOLD_CAPACITY_EXCEEDED
    ev2 = {**ev1, "seq": 3, "ts": "2026-12-10T23:45:00+06:00", "amount": 5000}
    r2 = process_event(ev2, state, deps)
    assert r2["decision"] == "APPROVE"
    assert r2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r2["matched_rules"] == ["R-HOLD-1"]
    assert r2["balance_after"] == 85000


def test_freeze_action_on_decline_freezes_account_permanently() -> None:
    state = PipelineSessionState(
        session_id="S-6",
        config={"hold_capacity_per_hour": 5},
        balances={"A-1": 50000},
    )
    deps = _make_deps(
        rule_outcome={
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_TAKEOVER"],
            "matched_rules": ["R-ATO-02"],
            "freeze": True,
        }
    )
    ev1 = {
        "session_id": "S-6",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:10:00+06:00",
        "received_at": "2026-12-10T23:10:00+06:00",
        "account_id": "A-1",
        "amount": 20000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-100", "bank": "Other", "name": "Payee", "first_seen": None},
    }
    r1 = process_event(ev1, state, deps)
    assert r1["decision"] == "DECLINE"
    assert r1["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert r1["balance_after"] == 50000
    assert "A-1" in state.frozen_accounts

    # Subsequent money-out hits step 2 ACCOUNT_FROZEN
    ev2 = {**ev1, "seq": 3, "amount": 1000}
    r2 = process_event(ev2, state, _make_deps())
    assert r2["decision"] == "DECLINE"
    assert r2["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert r2["matched_rules"] == []


def test_analyst_verdict_fraud_releases_and_marks_payee_confirmed_fraud() -> None:
    state = PipelineSessionState(
        session_id="S-7",
        config={"hold_capacity_per_hour": 5},
        balances={"A-1": 50000},
    )
    deps = _make_deps(
        rule_outcome={
            "decision": "HOLD",
            "reason_codes": ["SOCIAL_ENGINEERING_SCAM"],
            "matched_rules": ["R-SCAM-1"],
            "freeze": False,
        }
    )
    transfer_ev = {
        "session_id": "S-7",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:10:00+06:00",
        "received_at": "2026-12-10T23:10:00+06:00",
        "account_id": "A-1",
        "amount": 15000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-999", "bank": "BankB", "name": "Scammer", "first_seen": None},
    }
    r_hold = process_event(transfer_ev, state, deps)
    assert r_hold["decision"] == "HOLD"
    assert r_hold["balance_after"] == 35000

    verdict_ev = {
        "session_id": "S-7",
        "seq": 3,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T23:15:00+06:00",
        "received_at": "2026-12-10T23:15:00+06:00",
        "ref_seq": 2,
        "verdict": "FRAUD",
    }
    r_ack = process_event(verdict_ev, state, deps)
    assert r_ack["decision"] == "ACK"
    assert "X-999" in state.confirmed_fraud_payees
    # Reservation released: available balance back to 50000
    assert state.balances["A-1"] - state.reserved_by_account["A-1"] == 50000

    # Repeated verdict must not change anything further
    r_ack_repeat = process_event({**verdict_ev, "seq": 4}, state, deps)
    assert r_ack_repeat["decision"] == "ACK"
    assert state.balances["A-1"] - state.reserved_by_account["A-1"] == 50000


def test_analyst_verdict_legit_captures_and_credits_internal_payee() -> None:
    state = PipelineSessionState(
        session_id="S-8",
        config={"hold_capacity_per_hour": 5},
        balances={"A-1": 40000, "A-2": 1000},
    )
    deps = _make_deps(
        rule_outcome={
            "decision": "HOLD",
            "reason_codes": ["NONE"],
            "matched_rules": ["R-HOLD-INT"],
            "freeze": False,
        }
    )
    ev_int = {
        "session_id": "S-8",
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:10:00+06:00",
        "received_at": "2026-12-10T23:10:00+06:00",
        "account_id": "A-1",
        "amount": 12000,
        "rail": "INTERNAL",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "A-2", "bank": "ByteCity", "name": "Other A", "first_seen": None},
    }
    r1 = process_event(ev_int, state, deps)
    assert r1["decision"] == "HOLD"
    assert r1["balance_after"] == 28000
    assert state.balances["A-2"] == 1000  # Not credited until LEGIT

    verdict_legit = {
        "session_id": "S-8",
        "seq": 3,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T23:12:00+06:00",
        "received_at": "2026-12-10T23:12:00+06:00",
        "ref_seq": 2,
        "verdict": "LEGIT",
    }
    process_event(verdict_legit, state, deps)
    assert state.balances["A-1"] == 28000
    assert state.balances["A-2"] == 13000
    assert "A-2" not in state.confirmed_fraud_payees

    # Repeated LEGIT verdict must not credit A-2 again
    process_event({**verdict_legit, "seq": 4}, state, deps)
    assert state.balances["A-2"] == 13000