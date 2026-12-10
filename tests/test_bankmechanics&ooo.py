import copy
import uuid
from tests.conftest import make_customer, make_session_start, make_transfer


def _sid(prefix: str = "S-MECH") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_duplicate_event_idempotency_across_rules_update(client):
    """
    A duplicate delivery (same seq, same payload) must return the exact first response,
    even if a RULES_UPDATE occurred in between.
    """
    sid = _sid("S-DUP")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    tx = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00", amount=10000)
    first_resp = client.post_json("/decide", tx)
    assert first_resp.status_code == 200
    first_body = first_resp.json()
    assert first_body["decision"] == "APPROVE"
    assert first_body["balance_after"] == 90000

    # Push a strict rule that would otherwise decline everything
    rules_update = {
        "session_id": sid,
        "seq": 3,
        "type": "RULES_UPDATE",
        "ts": "2026-12-10T22:06:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "rules": {
            "version": "R-STRICT",
            "default": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER"},
            "rules": [],
        },
    }
    assert client.post_json("/decide", rules_update).status_code == 200

    # Replay seq 2 with identical payload
    dup_resp = client.post_json("/decide", copy.deepcopy(tx))
    assert dup_resp.status_code == 200
    assert dup_resp.json() == first_body


def test_payload_mismatch_on_existing_seq_returns_409(client):
    sid = _sid("S-MISMATCH")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    tx = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00", amount=5000)
    assert client.post_json("/decide", tx).status_code == 200

    altered_tx = copy.deepcopy(tx)
    altered_tx["amount"] = 9000
    resp = client.post_json("/decide", altered_tx)
    assert resp.status_code == 409
    assert resp.json() == {"error": "PAYLOAD_MISMATCH"}


def test_hold_analyst_verdicts_and_confirmed_fraud(client):
    """
    Tests:
    1. HOLD reserves funds and reduces available balance.
    2. ANALYST_VERDICT=FRAUD releases reserved funds back to sender and sets counterparty.confirmed_fraud=true.
    3. ANALYST_VERDICT=LEGIT captures reserved funds permanently and credits INTERNAL recipient.
    """
    sid = _sid("S-HOLD")
    rules = {
        "version": "R-HOLD",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-HOLD-NEW",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If it's a transfer to a payee they have never paid before, "
                    "and the amount is 10000 Taka or more, then hold it for the analysts "
                    "as mule activity, and don't check any further rules."
                ),
            },
            {
                "id": "R-CONFIRMED-FRAUD",
                "priority": 5,
                "enabled": True,
                "text": (
                    "If the bank's analysts have confirmed this payee as a fraudster, "
                    "then decline it as mule activity, and don't check any further rules."
                ),
            },
        ],
    }
    assert client.post_json("/decide", make_session_start(sid, rules=rules)).status_code == 200

    # seq 2: Held external transfer of 20,000 -> available balance becomes 80,000
    tx1 = make_transfer(
        session_id=sid,
        seq=2,
        ts="2026-12-10T22:05:00+06:00",
        amount=20000,
        cp_account_id="X-BAD-1",
        first_seen=None,
    )
    r1 = client.post_json("/decide", tx1)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["decision"] == "HOLD"
    assert b1["reason_codes"] == ["MULE_ACTIVITY"]
    assert b1["matched_rules"] == ["R-HOLD-NEW"]
    assert b1["balance_after"] == 80000

    # seq 3: Analyst marks seq 2 as FRAUD -> releases 20,000 back to A-100 (100,000) and flags X-BAD-1
    verdict_fraud = {
        "session_id": sid,
        "seq": 3,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:06:00+06:00",
        "received_at": "2026-12-10T22:06:00+06:00",
        "ref_seq": 2,
        "verdict": "FRAUD",
    }
    r2 = client.post_json("/decide", verdict_fraud)
    assert r2.status_code == 200
    assert r2.json()["decision"] == "ACK"

    # seq 4: Subsequent transfer to X-BAD-1 triggers R-CONFIRMED-FRAUD; balance remains 100,000
    tx2 = make_transfer(
        session_id=sid,
        seq=4,
        ts="2026-12-10T22:07:00+06:00",
        amount=5000,
        cp_account_id="X-BAD-1",
        first_seen="2026-12-10",
    )
    r3 = client.post_json("/decide", tx2)
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["decision"] == "DECLINE"
    assert b3["reason_codes"] == ["MULE_ACTIVITY"]
    assert b3["matched_rules"] == ["R-CONFIRMED-FRAUD"]
    assert b3["balance_after"] == 100000

    # seq 5: Held INTERNAL transfer of 15,000 to A-200 (starts at 50,000)
    tx3 = make_transfer(
        session_id=sid,
        seq=5,
        ts="2026-12-10T22:08:00+06:00",
        amount=15000,
        rail="INTERNAL",
        cp_account_id="A-200",
        first_seen=None,
    )
    r4 = client.post_json("/decide", tx3)
    assert r4.status_code == 200
    assert r4.json()["decision"] == "HOLD"
    assert r4.json()["balance_after"] == 85000

    # seq 6: Analyst marks seq 5 as LEGIT -> captures 15,000 from A-100 and credits A-200 (now 65,000)
    verdict_legit = {
        "session_id": sid,
        "seq": 6,
        "type": "ANALYST_VERDICT",
        "ts": "2026-12-10T22:09:00+06:00",
        "received_at": "2026-12-10T22:09:00+06:00",
        "ref_seq": 5,
        "verdict": "LEGIT",
    }
    assert client.post_json("/decide", verdict_legit).status_code == 200

    # seq 7: A-200 spends 60,000 (proves 15,000 INTERNAL credit landed after LEGIT verdict)
    tx_from_a200 = make_transfer(
        session_id=sid,
        seq=7,
        ts="2026-12-10T22:10:00+06:00",
        account_id="A-200",
        customer_id="C-200",
        amount=60000,
        cp_account_id="X-300",
        first_seen="2026-11-01",
    )
    r5 = client.post_json("/decide", tx_from_a200)
    assert r5.status_code == 200
    assert r5.json()["decision"] == "APPROVE"
    assert r5.json()["balance_after"] == 5000


def test_hold_capacity_exceeded_converts_hold_to_approve(client):
    sid = _sid("S-CAP")
    rules = {
        "version": "R-CAP",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-ALWAYS-HOLD",
                "priority": 10,
                "enabled": True,
                "text": "If the amount is 1000 Taka or more, then hold it for the analysts as card testing, and don't check any further rules.",
            }
        ],
    }
    assert (
        client.post_json(
            "/decide",
            make_session_start(sid, rules=rules, hold_capacity_per_hour=1),
        ).status_code
        == 200
    )

    # First hold in hour 22 uses the sole capacity slot
    t1 = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:10:00+06:00", amount=2000)
    r1 = client.post_json("/decide", t1).json()
    assert r1["decision"] == "HOLD"
    assert r1["reason_codes"] == ["CARD_TESTING"]
    assert r1["matched_rules"] == ["R-ALWAYS-HOLD"]

    # Second hold in hour 22 exceeds capacity -> becomes APPROVE with HOLD_CAPACITY_EXCEEDED
    t2 = make_transfer(session_id=sid, seq=3, ts="2026-12-10T22:20:00+06:00", amount=3000)
    r2 = client.post_json("/decide", t2).json()
    assert r2["decision"] == "APPROVE"
    assert r2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r2["matched_rules"] == ["R-ALWAYS-HOLD"]
    assert r2["balance_after"] == 95000


def test_freeze_blocks_money_out_but_allows_money_in_and_insufficient_funds(client):
    sid = _sid("S-FREEZE")
    rules = {
        "version": "R-FRZ",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-FREEZE-BIG",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 50000 Taka or more, then decline it as an account takeover, "
                    "freeze the account, and don't check any further rules."
                ),
            }
        ],
    }
    assert client.post_json("/decide", make_session_start(sid, rules=rules)).status_code == 200

    # seq 2: Insufficient funds on A-200 (balance 50,000, amount 60,000) -> checked before rules
    insuff = make_transfer(
        session_id=sid,
        seq=2,
        ts="2026-12-10T22:05:00+06:00",
        account_id="A-200",
        customer_id="C-200",
        amount=60000,
    )
    r_insuff = client.post_json("/decide", insuff).json()
    assert r_insuff["decision"] == "DECLINE"
    assert r_insuff["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert r_insuff["matched_rules"] == []
    assert r_insuff["actions"] == []
    assert r_insuff["balance_after"] == 50000

    # seq 3: Triggers R-FREEZE-BIG on A-100
    trigger = make_transfer(
        session_id=sid,
        seq=3,
        ts="2026-12-10T22:06:00+06:00",
        account_id="A-100",
        customer_id="C-100",
        amount=50000,
    )
    r_frz = client.post_json("/decide", trigger).json()
    assert r_frz["decision"] == "DECLINE"
    assert r_frz["reason_codes"] == ["ACCOUNT_TAKEOVER"]
    assert r_frz["matched_rules"] == ["R-FREEZE-BIG"]
    assert r_frz["actions"] == [{"type": "FREEZE", "account_id": "A-100"}]
    assert r_frz["balance_after"] == 100000

    # seq 4: Money coming in (SALARY_CREDIT) still succeeds on frozen account A-100
    salary = {
        "session_id": sid,
        "seq": 4,
        "type": "SALARY_CREDIT",
        "ts": "2026-12-10T22:07:00+06:00",
        "received_at": "2026-12-10T22:07:00+06:00",
        "customer": make_customer("C-100"),
        "account_id": "A-100",
        "amount": 25000,
        "source": "Byte City Corp",
    }
    r_sal = client.post_json("/decide", salary).json()
    assert r_sal["decision"] == "APPROVE"
    assert r_sal["reason_codes"] == ["NONE"]
    assert r_sal["balance_after"] == 125000

    # seq 5: Subsequent small transfer on frozen A-100 fails at step 2 with ACCOUNT_FROZEN
    small_out = make_transfer(
        session_id=sid,
        seq=5,
        ts="2026-12-10T22:08:00+06:00",
        account_id="A-100",
        customer_id="C-100",
        amount=100,
    )
    r_blocked = client.post_json("/decide", small_out).json()
    assert r_blocked["decision"] == "DECLINE"
    assert r_blocked["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert r_blocked["matched_rules"] == []
    assert r_blocked["actions"] == []
    assert r_blocked["balance_after"] == 125000


def test_session_isolation(client):
    """Two concurrent sessions sharing identical account/customer IDs must not share state."""
    sid_a = _sid("S-ISO-A")
    sid_b = _sid("S-ISO-B")

    assert client.post_json("/decide", make_session_start(sid_a)).status_code == 200
    assert client.post_json("/decide", make_session_start(sid_b)).status_code == 200

    tx_a = make_transfer(session_id=sid_a, seq=2, ts="2026-12-10T22:05:00+06:00", amount=40000)
    tx_b = make_transfer(session_id=sid_b, seq=2, ts="2026-12-10T22:05:00+06:00", amount=10000)

    res_a = client.post_json("/decide", tx_a).json()
    res_b = client.post_json("/decide", tx_b).json()

    assert res_a["balance_after"] == 60000
    assert res_b["balance_after"] == 90000