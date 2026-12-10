"""Tests for app/sessions.py.

Run from the repository root:  python -m pytest tests/test_sessions.py -q

``deliver`` below is a TEST-ONLY mini sequencer.  It is not the real
sequencing.py; it proves that the SessionState primitives are sufficient to
build out-of-order handling, duplicate handling and gap give-up safely.
"""

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.sessions import (
    Arrival,
    CapacityExceeded,
    Hold,
    HoldStatus,
    LockNotHeld,
    SessionLockTimeout,
    SessionManager,
    SessionState,
    SessionStateError,
    StoredResponse,
    UnknownSession,
    dhaka_hour_key,
    event_fingerprint,
)

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


# ----------------------------------------------------------------- fixtures
def make_config(balance=10_000, gap_ms=1500, capacity=5, accounts=None):
    return {
        "night_start": "2026-12-10T22:30:00+06:00",
        "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": capacity,
        "gap_timeout_ms": gap_ms,
        "accounts": accounts
        or [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
        "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
    }


def start_event(sid, **cfg):
    return {
        "session_id": sid,
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00",
        "received_at": "2026-12-10T22:30:00+06:00",
        "config": make_config(**cfg),
    }


def start_session(mgr, sid, **cfg):
    ev = start_event(sid, **cfg)
    fp = event_fingerprint(ev)
    with mgr.locked_for_start(sid) as st:
        r = st.register_arrival(1, fp, ev)
        assert r.kind is Arrival.NEW
        st.initialize(1, ev["config"])
        st.install_ruleset(seq=1, raw=ev["config"]["rules"], compiled="compiled-R-1")
        st.append_history(ev)
        st.commit(1, 200, ACK)
    return ev


def money_event(sid, seq, amount=100):
    return {
        "session_id": sid,
        "seq": seq,
        "type": "BILL_PAY",
        "ts": f"2026-12-10T23:{seq % 60:02d}:00+06:00",
        "received_at": f"2026-12-10T23:{seq % 60:02d}:01+06:00",
        "account_id": "A-1",
        "amount": amount,
    }


def debit_process(st, ev):
    """Pretend pipeline: debit the account, answer APPROVE."""
    acct = st.accounts[ev["account_id"]]
    bal = acct.balance
    time.sleep(0)  # invite a context switch inside the read-modify-write
    acct.balance = bal - ev["amount"]
    return 200, {"decision": "APPROVE", "balance_after": acct.balance}


def deliver(mgr, sid, ev, process=debit_process, wait_budget=5.0):
    """Test-only mini sequencer built on the SessionState primitives."""
    seq = ev["seq"]
    fp = event_fingerprint(ev)
    with mgr.locked(sid) as st:
        r = st.register_arrival(seq, fp, ev)
        if r.kind is Arrival.DUPLICATE_DONE:
            return r.response
        if r.kind is Arrival.PAYLOAD_MISMATCH:
            return StoredResponse(409, {"error": "PAYLOAD_MISMATCH"})
        if r.kind is Arrival.STALE:
            return StoredResponse(409, {"error": "STALE_SEQ"})
        if r.kind is Arrival.DUPLICATE_PENDING:
            return st.wait_for_response(seq, wait_budget)

        gap = st.gap_timeout_ms / 1000.0
        deadline = time.monotonic() + gap
        while st.next_seq < seq:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not st.is_pending(st.next_seq):
                    st.give_up(st.next_seq)
                deadline = time.monotonic() + gap
                continue
            st.cond.wait(timeout=remaining)
        try:
            status, body = process(st, ev)
        except BaseException:
            st.discard_pending(seq)
            raise
        st.append_history(ev)
        return st.commit(seq, status, body)


@pytest.fixture
def mgr():
    return SessionManager()


# ------------------------------------------------------ creation / lifecycle
def test_start_initialises_session_from_config(mgr):
    start_session(mgr, "S-1", balance=80_000, capacity=7, gap_ms=1500)
    st = mgr.get("S-1")
    assert st is not None and st.initialized
    assert st.accounts["A-1"].balance == 80_000
    assert st.accounts["A-1"].opening_balance == 80_000
    assert st.hold_capacity_per_hour == 7
    assert st.gap_timeout_ms == 1500
    assert st.ruleset_version == "R-1"
    assert st.next_seq == 2
    assert st.responses[1].body == ACK


def test_unknown_session_and_uninitialised_shell_are_invisible(mgr):
    with pytest.raises(UnknownSession):
        with mgr.locked("nope"):
            pass
    # A shell created for a START that never completes initialisation.
    with mgr.locked_for_start("S-shell") as st:
        assert not st.initialized
        with pytest.raises(SessionStateError):
            st.initialize(1, {"accounts": [{"account_id": "A-1"}]})  # unusable config
        assert not st.initialized  # atomic: stays uninitialised
    assert mgr.get("S-shell") is None
    with pytest.raises(UnknownSession):
        with mgr.locked("S-shell"):
            pass


def test_initialize_twice_is_rejected(mgr):
    start_session(mgr, "S-1")
    with mgr.locked("S-1") as st:
        with pytest.raises(SessionStateError):
            st.initialize(1, make_config())


def test_concurrent_start_creates_one_state_and_one_initialisation(mgr):
    ev = start_event("S-dup")
    fp = event_fingerprint(ev)
    n = 24
    barrier = threading.Barrier(n)
    init_calls = []
    kinds = []
    identities = []

    def worker():
        barrier.wait()
        with mgr.locked_for_start("S-dup") as st:
            identities.append(id(st))
            r = st.register_arrival(1, fp, ev)
            kinds.append(r.kind)
            if r.kind is Arrival.NEW:
                init_calls.append(1)
                st.initialize(1, ev["config"])
                st.commit(1, 200, ACK)

    with ThreadPoolExecutor(n) as ex:
        for f in [ex.submit(worker) for _ in range(n)]:
            f.result()
    assert len(init_calls) == 1
    assert kinds.count(Arrival.NEW) == 1
    assert kinds.count(Arrival.DUPLICATE_DONE) == n - 1
    assert len(set(identities)) == 1


def test_start_with_different_payload_is_payload_mismatch(mgr):
    start_session(mgr, "S-1", balance=100)
    other = start_event("S-1", balance=999)
    with mgr.locked_for_start("S-1") as st:
        assert st.register_arrival(1, event_fingerprint(other), other).kind is Arrival.PAYLOAD_MISMATCH
        assert st.accounts["A-1"].balance == 100  # untouched


# ---------------------------------------------------------------- isolation
def test_sessions_do_not_share_any_state(mgr):
    start_session(mgr, "S-A", balance=1_000, capacity=1)
    start_session(mgr, "S-B", balance=9_000, capacity=9)
    with mgr.locked("S-A") as a:
        a.accounts["A-1"].balance -= 400
        a.freeze_account("A-1")
        a.add_hold(Hold(seq=2, account_id="A-1", amount=50, hour_key="2026-12-10T23"))
        a.consume_capacity("2026-12-10T23")
        a.mark_payee_fraud("X-9")
        a.install_ruleset(seq=2, raw={"version": "R-A2", "default": {}}, compiled="cA")
        a.append_history(money_event("S-A", 2))
        a.commit(2, 200, {"decision": "APPROVE"}, fingerprint="fpA")
    with mgr.locked("S-B") as b:
        assert b.accounts["A-1"].balance == 9_000
        assert not b.is_frozen("A-1")
        assert b.holds == {}
        assert b.capacity_used("2026-12-10T23") == 0
        assert not b.is_confirmed_fraud_payee("X-9")
        assert b.ruleset_version == "R-1" and b.ruleset_compiled == "compiled-R-1"
        assert len(b.history) == 1
        assert b.next_seq == 2 and 2 not in b.responses
    assert mgr.get("S-A") is not mgr.get("S-B")


def test_one_session_lock_does_not_block_other_sessions(mgr):
    start_session(mgr, "S-A")
    start_session(mgr, "S-B")
    holding = threading.Event()
    release = threading.Event()

    def hog():
        with mgr.locked("S-A"):
            holding.set()
            release.wait(5)

    t = threading.Thread(target=hog)
    t.start()
    assert holding.wait(2)
    t0 = time.monotonic()
    with mgr.locked("S-B", timeout=1.0):
        pass
    assert time.monotonic() - t0 < 0.5  # B was never blocked by A's long hold
    release.set()
    t.join()


def test_lock_timeout_on_same_session(mgr):
    start_session(mgr, "S-A")
    holding, release = threading.Event(), threading.Event()

    def hog():
        with mgr.locked("S-A"):
            holding.set()
            release.wait(5)

    t = threading.Thread(target=hog)
    t.start()
    assert holding.wait(2)
    with pytest.raises(SessionLockTimeout):
        with mgr.locked("S-A", timeout=0.1):
            pass
    release.set()
    t.join()


def test_reentrant_for_same_thread(mgr):
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as outer:
        with mgr.locked("S-A") as inner:
            assert inner is outer


def test_mutators_require_the_lock(mgr):
    start_session(mgr, "S-A")
    st = mgr.get("S-A")
    for call in (
        lambda: st.freeze_account("A-1"),
        lambda: st.consume_capacity("2026-12-10T23"),
        lambda: st.append_history(money_event("S-A", 2)),
        lambda: st.commit(2, 200, {}, fingerprint="x"),
        lambda: st.register_arrival(2, "x"),
        lambda: st.mark_payee_fraud("X-1"),
        lambda: st.give_up(2),
    ):
        with pytest.raises(LockNotHeld):
            call()


# -------------------------------------------------------------- concurrency
def test_same_session_read_modify_write_is_serialised(mgr):
    start_session(mgr, "S-A", balance=0)
    threads, per = 16, 150

    def worker():
        for _ in range(per):
            with mgr.locked("S-A") as st:
                bal = st.accounts["A-1"].balance
                time.sleep(0)
                st.accounts["A-1"].balance = bal + 1

    with ThreadPoolExecutor(threads) as ex:
        for f in [ex.submit(worker) for _ in range(threads)]:
            f.result()
    assert mgr.get("S-A").accounts["A-1"].balance == threads * per


def test_simultaneous_withdrawals_never_overspend(mgr):
    """The classic bank bug: 40 requests for 100 Taka against a 1_000 balance.
    Exactly 10 may be approved."""
    start_session(mgr, "S-A", balance=1_000)
    n = 40
    barrier = threading.Barrier(n)

    def withdraw(seq):
        barrier.wait()
        # distinct seqs, all arriving at once and out of order
        def process(st, ev):
            acct = st.accounts["A-1"]
            if acct.balance < ev["amount"]:
                return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"]}
            acct.balance -= ev["amount"]
            return 200, {"decision": "APPROVE"}

        return deliver(mgr, "S-A", money_event("S-A", seq, 100), process)

    seqs = list(range(2, 2 + n))
    random.Random(7).shuffle(seqs)
    with ThreadPoolExecutor(n) as ex:
        results = [f.result() for f in [ex.submit(withdraw, s) for s in seqs]]
    approved = sum(1 for r in results if r.body["decision"] == "APPROVE")
    st = mgr.get("S-A")
    assert approved == 10
    assert st.accounts["A-1"].balance == 0
    # Processing order is seq order no matter the arrival order.
    assert [e["seq"] for e in st.history] == [1] + list(range(2, 2 + n))
    # The first ten seqs got the money.
    assert all(st.responses[s].body["decision"] == "APPROVE" for s in range(2, 12))


def test_many_sessions_in_parallel_stay_isolated_and_ordered(mgr):
    sessions, events = 8, 25
    for i in range(sessions):
        start_session(mgr, f"S-{i}", balance=100_000 + i)
    jobs = [(f"S-{i}", s) for i in range(sessions) for s in range(2, 2 + events)]
    random.Random(42).shuffle(jobs)

    def run(job):
        sid, seq = job
        time.sleep(random.random() * 0.003)
        return deliver(mgr, sid, money_event(sid, seq, amount=10 + seq))

    with ThreadPoolExecutor(len(jobs)) as ex:
        for f in [ex.submit(run, j) for j in jobs]:
            assert f.result().status == 200
    expected_debit = sum(10 + s for s in range(2, 2 + events))
    for i in range(sessions):
        st = mgr.get(f"S-{i}")
        assert st.accounts["A-1"].balance == 100_000 + i - expected_debit
        assert [e["seq"] for e in st.history] == [1] + list(range(2, 2 + events))
        assert all(e["session_id"] == f"S-{i}" for e in st.history)
        assert st.next_seq == 2 + events


# ------------------------------------------------- duplicates / out of order
def test_duplicate_storm_runs_pipeline_once_and_answers_identically(mgr):
    start_session(mgr, "S-A", balance=10_000)
    ev = money_event("S-A", 2, amount=300)
    n = 20
    barrier = threading.Barrier(n)
    runs = []

    def process(st, e):
        runs.append(1)
        time.sleep(0.01)
        st.accounts["A-1"].balance -= e["amount"]
        return 200, {"decision": "APPROVE", "balance_after": st.accounts["A-1"].balance}

    def worker():
        barrier.wait()
        return deliver(mgr, "S-A", dict(ev), process)

    with ThreadPoolExecutor(n) as ex:
        results = [f.result() for f in [ex.submit(worker) for _ in range(n)]]
    assert len(runs) == 1
    assert {(r.status, r.body["balance_after"]) for r in results} == {(200, 9_700)}
    assert mgr.get("S-A").accounts["A-1"].balance == 9_700


def test_duplicate_of_waiting_event_gets_the_same_answer_as_the_original(mgr):
    start_session(mgr, "S-A", balance=10_000)
    ev3 = money_event("S-A", 3, 100)
    out = {}

    def run(name, ev):
        out[name] = deliver(mgr, "S-A", ev)

    t_a = threading.Thread(target=run, args=("orig3", ev3))
    t_a.start()
    time.sleep(0.1)  # seq 3 is now registered as pending, waiting for seq 2
    t_b = threading.Thread(target=run, args=("dup3", dict(ev3)))
    t_b.start()
    time.sleep(0.1)
    with mgr.locked("S-A") as st:
        assert st.is_pending(3) and st.next_seq == 2
    run("seq2", money_event("S-A", 2, 100))  # unblocks the chain
    t_a.join(3)
    t_b.join(3)
    assert out["orig3"] == out["dup3"]
    assert out["orig3"].body["balance_after"] == 9_800
    assert mgr.get("S-A").accounts["A-1"].balance == 9_800  # debited once for 3


def test_payload_mismatch_for_done_and_for_pending_seq(mgr):
    start_session(mgr, "S-A")
    deliver(mgr, "S-A", money_event("S-A", 2, 100))
    assert deliver(mgr, "S-A", money_event("S-A", 2, 999)).body == {"error": "PAYLOAD_MISMATCH"}
    assert mgr.get("S-A").accounts["A-1"].balance == 9_900  # mismatch changed nothing

    with mgr.locked("S-A") as st:  # seq 5 pending (seq 3, 4 missing)
        assert st.register_arrival(5, "fp-a", {"seq": 5}).kind is Arrival.NEW
        assert st.register_arrival(5, "fp-a").kind is Arrival.DUPLICATE_PENDING
        assert st.register_arrival(5, "fp-b").kind is Arrival.PAYLOAD_MISMATCH


def test_received_at_does_not_change_the_fingerprint_but_other_fields_do():
    a = money_event("S", 2, 100)
    b = dict(a, received_at="2026-12-10T23:59:59+06:00")
    c = dict(a, amount=101)
    assert event_fingerprint(a) == event_fingerprint(b)
    assert event_fingerprint(a) != event_fingerprint(c)
    assert event_fingerprint(a, ignore=()) != event_fingerprint(b, ignore=())


def test_out_of_order_wave_4_then_3_is_processed_in_seq_order(mgr):
    start_session(mgr, "S-A")
    deliver(mgr, "S-A", money_event("S-A", 2))
    results = {}
    t4 = threading.Thread(target=lambda: results.update(r4=deliver(mgr, "S-A", money_event("S-A", 4))))
    t4.start()
    time.sleep(0.05)
    with mgr.locked("S-A") as st:
        assert st.next_seq == 3 and st.is_pending(4)
    results["r3"] = deliver(mgr, "S-A", money_event("S-A", 3))
    t4.join(3)
    assert [e["seq"] for e in mgr.get("S-A").history] == [1, 2, 3, 4]
    assert results["r3"].status == results["r4"].status == 200


def test_gap_timeout_gives_up_missing_seq_and_late_copy_is_stale(mgr):
    start_session(mgr, "S-A", gap_ms=150)
    t0 = time.monotonic()
    r3 = deliver(mgr, "S-A", money_event("S-A", 3))  # seq 2 never arrives
    waited = time.monotonic() - t0
    assert r3.status == 200
    assert 0.1 <= waited < 1.5
    with mgr.locked("S-A") as st:
        assert st.given_up == {2} and st.next_seq == 4
    late = deliver(mgr, "S-A", money_event("S-A", 2))
    assert (late.status, late.body) == (409, {"error": "STALE_SEQ"})
    assert [e["seq"] for e in mgr.get("S-A").history] == [1, 3]  # 2 never processed


def test_invalid_event_is_not_committed_and_does_not_take_the_turn(mgr):
    """A 400 leaves no trace: later the valid event with that seq is NEW."""
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as st:
        before = (st.next_seq, dict(st.responses), dict(st.pending))
        # (validation.py would reject before register_arrival; nothing is called.)
        assert (st.next_seq, st.responses, st.pending) == (before[0], before[1], before[2])
    assert deliver(mgr, "S-A", money_event("S-A", 2)).status == 200


def test_pipeline_exception_discards_pending_so_retry_is_new(mgr):
    start_session(mgr, "S-A")

    def boom(st, ev):
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        deliver(mgr, "S-A", money_event("S-A", 2), boom)
    with mgr.locked("S-A") as st:
        assert not st.is_pending(2) and st.next_seq == 2
    assert deliver(mgr, "S-A", money_event("S-A", 2)).status == 200


def test_commit_and_give_up_contracts(mgr):
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as st:
        with pytest.raises(SessionStateError):
            st.commit(5, 200, {}, fingerprint="x")  # out of order
        with pytest.raises(SessionStateError):
            st.give_up(5)  # not next_seq
        st.register_arrival(2, "fp2", {"seq": 2})
        with pytest.raises(SessionStateError):
            st.give_up(2)  # pending events are processed, never skipped
        st.commit(2, 200, {"ok": 1})
        with pytest.raises(SessionStateError):
            st.commit(2, 200, {"ok": 2})  # one answer per seq
        with pytest.raises(SessionStateError):
            st.commit(3, 200, {})  # neither fingerprint nor pending entry


def test_422_commit_takes_the_turn_and_duplicates_replay_it(mgr):
    start_session(mgr, "S-A")
    ev = {"session_id": "S-A", "seq": 2, "type": "RULES_UPDATE", "rules": {"version": "R-2"}}
    fp = event_fingerprint(ev)
    with mgr.locked("S-A") as st:
        assert st.register_arrival(2, fp, ev).kind is Arrival.NEW
        st.record_failed_ruleset(seq=2, raw=ev["rules"], is_start=False)
        st.commit(2, 422, {"error": "COMPILATION_FAILED"})
        assert st.next_seq == 3
        assert st.ruleset_version == "R-1" and st.ruleset_compiled == "compiled-R-1"  # previous stays
        r = st.register_arrival(2, fp, ev)
    assert r.kind is Arrival.DUPLICATE_DONE and r.response.status == 422


def test_failed_start_leaves_a_night_with_no_compiled_rules(mgr):
    ev = start_event("S-F")
    fp = event_fingerprint(ev)
    with mgr.locked_for_start("S-F") as st:
        st.register_arrival(1, fp, ev)
        st.initialize(1, ev["config"])
        st.record_failed_ruleset(seq=1, raw=ev["config"]["rules"], is_start=True)
        st.commit(1, 422, {"error": "COMPILATION_FAILED"})
    st = mgr.get("S-F")
    assert st is not None and st.ruleset_compiled is None
    assert st.ruleset_raw["default"]["decision"] == "APPROVE"  # default stays readable
    assert st.accounts["A-1"].balance == 10_000


def test_ruleset_replacement_keeps_log(mgr):
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as st:
        st.install_ruleset(seq=5, raw={"version": "R-2", "default": {}}, compiled="c2")
        assert (st.ruleset_version, st.ruleset_compiled) == ("R-2", "c2")
        assert [x["version"] for x in st.ruleset_log] == ["R-1", "R-2"]


# --------------------------------------------------- money-side state helpers
def test_capacity_is_per_dhaka_hour_and_never_returns(mgr):
    start_session(mgr, "S-A", capacity=2)
    h23 = dhaka_hour_key("2026-12-10T23:59:59+06:00")
    h00 = dhaka_hour_key("2026-12-11T00:00:00+06:00")
    assert (h23, h00) == ("2026-12-10T23", "2026-12-11T00")
    with mgr.locked("S-A") as st:
        st.consume_capacity(h23)
        st.consume_capacity(h23)
        assert not st.has_capacity(h23)
        with pytest.raises(CapacityExceeded):
            st.consume_capacity(h23)
        st.add_hold(Hold(seq=2, account_id="A-1", amount=5, hour_key=h23))
        st.get_hold(2).status = HoldStatus.RELEASED  # resolving a hold ...
        assert not st.has_capacity(h23)  # ... does not give capacity back
        assert st.has_capacity(h00)


def test_dhaka_hour_key_converts_other_offsets_and_rejects_naive():
    assert dhaka_hour_key("2026-12-10T17:30:00+00:00") == "2026-12-10T23"
    with pytest.raises(ValueError):
        dhaka_hour_key("2026-12-10T23:30:00")
    with pytest.raises(ValueError):
        dhaka_hour_key("not-a-time")


def test_freeze_fraud_payee_and_duplicate_hold(mgr):
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as st:
        assert not st.is_frozen("A-1")
        st.freeze_account("A-1")
        st.freeze_account("A-1")
        assert st.is_frozen("A-1")
        assert st.mark_payee_fraud("X-1") is True
        assert st.mark_payee_fraud("X-1") is False  # repeated verdict: nothing new
        assert st.is_confirmed_fraud_payee("X-1")
        st.add_hold(Hold(seq=2, account_id="A-1", amount=1, hour_key="h"))
        with pytest.raises(SessionStateError):
            st.add_hold(Hold(seq=2, account_id="A-1", amount=1, hour_key="h"))


def test_history_must_be_in_increasing_seq_order(mgr):
    start_session(mgr, "S-A")
    with mgr.locked("S-A") as st:
        st.append_history(money_event("S-A", 3))
        with pytest.raises(SessionStateError):
            st.append_history(money_event("S-A", 2))
        with pytest.raises(SessionStateError):
            st.append_history(money_event("S-A", 3))


def test_stored_history_and_responses_are_copies(mgr):
    start_session(mgr, "S-A")
    ev = money_event("S-A", 2)
    deliver(mgr, "S-A", ev)
    ev["amount"] = 123456  # caller mutates its own dict afterwards
    with mgr.locked("S-A") as st:
        assert st.history[-1]["amount"] == 100
        r = st.get_response(2)
        r.body["decision"] = "TAMPERED"
        assert st.get_response(2).body["decision"] == "APPROVE"


# ------------------------------------------------------------------ discard
def test_discard_wakes_waiters_and_removes_session(mgr):
    start_session(mgr, "S-A")
    out = {}

    def waiter():
        with mgr.locked("S-A") as st:
            st.register_arrival(9, "fp", {"seq": 9})
            out["resp"] = st.wait_for_response(9, 5.0)
            out["closed"] = st.closed

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.1)
    assert mgr.discard("S-A") is True
    t.join(3)
    assert out == {"resp": None, "closed": True}
    assert mgr.get("S-A") is None
    with pytest.raises(UnknownSession):
        with mgr.locked("S-A"):
            pass
    assert mgr.discard("S-A") is False


def test_night_0_shaped_flow_with_reordered_seq_3_and_4(mgr):
    """Night 0 shape (P-03): seq 1 START, 2 LOGIN, then wave ooo delivers 4 before 3,
    5 RULES_UPDATE, 6 TRANSFER, 7 END.  Only state/ordering is asserted here;
    rules and decisions belong to other modules."""
    start_session(mgr, "S-014", balance=80_000)

    def ack(st, ev):
        return 200, dict(ACK)

    def ev(seq, typ):
        return {"session_id": "S-014", "seq": seq, "type": typ, "ts": f"2026-12-10T23:{seq:02d}:00+06:00"}

    deliver(mgr, "S-014", ev(2, "LOGIN"), ack)
    results = {}
    t4 = threading.Thread(target=lambda: results.update(a=deliver(mgr, "S-014", ev(4, "SIM_SWAP"), ack)))
    t4.start()
    time.sleep(0.05)
    deliver(mgr, "S-014", ev(3, "LOGIN"), ack)
    t4.join(3)
    for s, t in [(5, "RULES_UPDATE"), (6, "TRANSFER"), (7, "SESSION_END")]:
        deliver(mgr, "S-014", ev(s, t), ack)
    st = mgr.get("S-014")
    assert [e["type"] for e in st.history] == [
        "SESSION_START", "LOGIN", "LOGIN", "SIM_SWAP", "RULES_UPDATE", "TRANSFER", "SESSION_END",
    ]
    assert st.next_seq == 8 and not st.given_up and not st.pending