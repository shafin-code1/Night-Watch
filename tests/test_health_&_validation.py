import uuid
from tests.conftest import make_customer, make_session_start, make_transfer


def _sid(prefix: str = "S-VAL") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_health_endpoint(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_malformed_json_returns_400(client):
    resp = client.post_raw("/decide", "{not-valid-json")
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}


def test_non_object_json_returns_400(client):
    resp = client.post_json("/decide", ["not", "an", "object"])
    assert resp.status_code == 400
    assert resp.json() == {"error": "MALFORMED_JSON"}


def test_unknown_session_returns_400(client):
    sid = _sid("S-NOSESS")
    evt = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    resp = client.post_json("/decide", evt)
    assert resp.status_code == 400
    assert resp.json() == {"error": "UNKNOWN_SESSION"}


def test_unknown_event_type_returns_400(client):
    sid = _sid("S-UNKTYPE")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    bad_evt = {
        "session_id": sid,
        "seq": 2,
        "type": "CRYPTO_WITHDRAWAL",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:00+06:00",
    }
    resp = client.post_json("/decide", bad_evt)
    assert resp.status_code == 400
    assert resp.json() == {"error": "UNKNOWN_TYPE"}


def test_missing_required_field_and_null_value_return_400(client):
    sid = _sid("S-MISS")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    # Missing rail on TRANSFER
    evt_missing = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    del evt_missing["rail"]
    r1 = client.post_json("/decide", evt_missing)
    assert r1.status_code == 400
    assert r1.json() == {"error": "MISSING_FIELD"}

    # Null required field (amount=None) — must NOT consume seq 2
    evt_null = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    evt_null["amount"] = None
    r2 = client.post_json("/decide", evt_null)
    assert r2.status_code == 400
    assert r2.json() == {"error": "MISSING_FIELD"}

    # Valid retry on seq 2 must still succeed because invalid events do not take seq's turn
    valid_evt = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    r3 = client.post_json("/decide", valid_evt)
    assert r3.status_code == 200
    assert r3.json()["decision"] == "APPROVE"


def test_invalid_fields_return_400(client):
    sid = _sid("S-INV")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    # Non-positive amount
    zero_amt = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00", amount=0)
    r1 = client.post_json("/decide", zero_amt)
    assert r1.status_code == 400
    assert r1.json() == {"error": "INVALID_FIELD"}

    # Float amount (must be whole integer Taka)
    float_amt = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    float_amt["amount"] = 100.50
    r2 = client.post_json("/decide", float_amt)
    assert r2.status_code == 400
    assert r2.json() == {"error": "INVALID_FIELD"}

    # Boolean amount (in Python isinstance(True, int) is True; must reject booleans)
    bool_amt = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00")
    bool_amt["amount"] = True
    r3 = client.post_json("/decide", bool_amt)
    assert r3.status_code == 400
    assert r3.json() == {"error": "INVALID_FIELD"}

    # Unknown rail
    bad_rail = make_transfer(session_id=sid, seq=2, ts="2026-12-10T22:05:00+06:00", rail="SWIFT")
    r4 = client.post_json("/decide", bad_rail)
    assert r4.status_code == 400
    assert r4.json() == {"error": "INVALID_FIELD"}

    # Malformed timestamp
    bad_ts = make_transfer(session_id=sid, seq=2, ts="2026/12/10 22:05:00")
    r5 = client.post_json("/decide", bad_ts)
    assert r5.status_code == 400
    assert r5.json() == {"error": "INVALID_FIELD"}


def test_unknown_account_and_internal_counterparty_return_400(client):
    sid = _sid("S-ACC")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    # Unknown source account
    bad_src = make_transfer(
        session_id=sid,
        seq=2,
        ts="2026-12-10T22:05:00+06:00",
        account_id="A-999",
    )
    r1 = client.post_json("/decide", bad_src)
    assert r1.status_code == 400
    assert r1.json() == {"error": "UNKNOWN_ACCOUNT"}

    # INTERNAL transfer to non-existent A-account
    bad_internal = make_transfer(
        session_id=sid,
        seq=2,
        ts="2026-12-10T22:05:00+06:00",
        rail="INTERNAL",
        cp_account_id="A-999",
    )
    r2 = client.post_json("/decide", bad_internal)
    assert r2.status_code == 400
    assert r2.json() == {"error": "UNKNOWN_ACCOUNT"}


def test_extra_unknown_fields_are_ignored(client):
    sid = _sid("S-EXTRA")
    assert client.post_json("/decide", make_session_start(sid)).status_code == 200

    login_evt = {
        "session_id": sid,
        "seq": 2,
        "type": "LOGIN",
        "ts": "2026-12-10T22:05:00+06:00",
        "received_at": "2026-12-10T22:05:01+06:00",
        "customer": make_customer("C-100"),
        "device_id": "D-01",
        "geo": "Dhaka",
        "success": True,
        "undocumented_telemetry": {"ip": "10.0.0.1", "battery": 88},
    }
    resp = client.post_json("/decide", login_evt)
    assert resp.status_code == 200
    assert resp.json() == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }