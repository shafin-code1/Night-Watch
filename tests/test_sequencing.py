import threading
import time
from typing import Any, Dict, List, Tuple

import pytest

from app.sequencing import SequenceConflictError, Sequencer


def _make_event(session_id: str, seq: int, ev_type: str = "LOGIN", extra: Dict[str, Any] | None = None) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "ts": f"2026-12-10T22:30:{seq:02d}+06:00",
        "received_at": f"2026-12-10T22:30:{seq + 1:02d}+06:00",
        "type": ev_type,
    }
    if extra:
        base.update(extra)
    return base


def _ack_processor(ev: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    return 200, {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
        "echo_seq": ev["seq"],
    }


def test_normal_in_order_processing() -> None:
    seq = Sequencer(default_gap_timeout_ms=1500)
    processed: List[int] = []

    def proc(ev: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        processed.append(ev["seq"])
        return _ack_processor(ev)

    for i in (1, 2, 3):
        ev = _make_event("S-1", i)
        status, body = seq.submit_event("S-1", i, ev, proc)
        assert status == 200
        assert body["echo_seq"] == i

    assert processed == [1, 2, 3]


def test_out_of_order_wave_within_gap_timeout() -> None:
    seq = Sequencer(default_gap_timeout_ms=1500)
    processed: List[int] = []
    results: Dict[int, Tuple[int, Dict[str, Any]]] = {}
    lock = threading.Lock()

    def proc(ev: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        with lock:
            processed.append(ev["seq"])
        return _ack_processor(ev)

    def worker(s_num: int, delay_s: float = 0.0) -> None:
        if delay_s > 0:
            time.sleep(delay_s)
        ev = _make_event("S-OOO", s_num)
        res = seq.submit_event("S-OOO", s_num, ev, proc)
        with lock:
            results[s_num] = res

    # seq 1 arrives first normally
    seq.submit_event("S-OOO", 1, _make_event("S-OOO", 1), proc)

    # Wave [4, 3, 2]: 4 and 3 arrive ahead of 2, then 2 arrives after 80ms (< 1500ms)
    t4 = threading.Thread(target=worker, args=(4, 0.0))
    t3 = threading.Thread(target=worker, args=(3, 0.02))
    t2 = threading.Thread(target=worker, args=(2, 0.08))

    t4.start()
    t3.start()
    t2.start()
    t4.join(timeout=3.0)
    t3.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert processed == [1, 2, 3, 4]
    assert set(results.keys()) == {2, 3, 4}
    assert all(results[k][0] == 200 for k in (2, 3, 4))


def test_duplicate_returns_exact_first_response() -> None:
    seq = Sequencer(default_gap_timeout_ms=1500)
    calls = 0

    def proc(ev: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        nonlocal calls
        calls += 1
        return 200, {
            "decision": "HOLD",
            "reason_codes": ["ACCOUNT_TAKEOVER"],
            "matched_rules": ["R-1"],
            "actions": [],
            "call_num": calls,
        }

    ev = _make_event("S-DUP", 1, "TRANSFER", {"amount": 20000})
    s1, b1 = seq.submit_event("S-DUP", 1, ev, proc)
    # Even if a caller passes a different processor later, duplicate returns first stored response
    s2, b2 = seq.submit_event("S-DUP", 1, ev, _ack_processor)

    assert calls == 1
    assert (s1, b1) == (s2, b2)
    assert b2["call_num"] == 1


def test_payload_mismatch_raises_409() -> None:
    seq = Sequencer(default_gap_timeout_ms=1500)
    ev1 = _make_event("S-MIS", 1, "TRANSFER", {"amount": 10000})
    ev2 = _make_event("S-MIS", 1, "TRANSFER", {"amount": 99999})

    seq.submit_event("S-MIS", 1, ev1, _ack_processor)

    with pytest.raises(SequenceConflictError) as exc_info:
        seq.submit_event("S-MIS", 1, ev2, _ack_processor)

    assert exc_info.value.status_code == 409
    assert exc_info.value.error == "PAYLOAD_MISMATCH"
    assert exc_info.value.to_body() == {"error": "PAYLOAD_MISMATCH"}


def test_missing_sequence_timeout_and_late_event_stale_seq() -> None:
    # Short gap timeout (80ms) for fast deterministic test execution
    seq = Sequencer(default_gap_timeout_ms=80)
    processed: List[int] = []

    def proc(ev: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        processed.append(ev["seq"])
        return _ack_processor(ev)

    # seq 1 processed normally; seq 2 never arrives; seq 3 arrives and times out waiting for seq 2
    seq.submit_event("S-GAP", 1, _make_event("S-GAP", 1), proc)
    status3, body3 = seq.submit_event("S-GAP", 3, _make_event("S-GAP", 3), proc)

    assert status3 == 200
    assert body3["echo_seq"] == 3
    assert processed == [1, 3]
    assert 2 in seq.skipped_seqs("S-GAP")

    # Late arrival of missing seq 2 must get STALE_SEQ (409)
    with pytest.raises(SequenceConflictError) as exc_info:
        seq.submit_event("S-GAP", 2, _make_event("S-GAP", 2), proc)

    assert exc_info.value.status_code == 409
    assert exc_info.value.error == "STALE_SEQ"
    assert exc_info.value.to_body() == {"error": "STALE_SEQ"}
    assert processed == [1, 3]


def test_separate_sessions_isolated() -> None:
    seq = Sequencer(default_gap_timeout_ms=80)

    # Session A advances past seq 1 and times out seq 2 when seq 3 arrives
    seq.submit_event("S-A", 1, _make_event("S-A", 1), _ack_processor)
    seq.submit_event("S-A", 3, _make_event("S-A", 3), _ack_processor)

    # Session B is completely independent and still expects seq 1
    assert seq.check_readiness("S-B", 1) == "ready"
    status_b1, body_b1 = seq.submit_event("S-B", 1, _make_event("S-B", 1), _ack_processor)
    assert status_b1 == 200
    assert body_b1["echo_seq"] == 1
    assert seq.skipped_seqs("S-B") == []