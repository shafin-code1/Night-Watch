from copy import deepcopy
import pytest

from app.validation import (
    ValidationContext, ValidationError, parse_and_validate_event, validate_event,
    EVENT_TYPES,
)

TS = "2026-12-10T22:30:00+06:00"
CUSTOMER = {
    "id": "C-1", "segment": "SALARIED", "age_band": "26-35",
    "account_age_days": 100, "last_active_days": 2,
    "avg_monthly_out": 5000, "home_geo": "Rajshahi",
}
CONFIG = {
    "night_start": TS, "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 9000}],
    "rules": {"version": "test", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
}

def base(kind="SESSION_START", seq=1):
    return {"session_id": "S-1", "seq": seq, "type": kind, "ts": TS, "received_at": TS}

def valid_event(kind):
    e = base(kind, 2)
    if kind == "SESSION_START": e["config"] = CONFIG
    elif kind == "SESSION_END": pass
    elif kind == "RULES_UPDATE": e["rules"] = CONFIG["rules"]
    elif kind == "ANALYST_VERDICT": e.update(ref_seq=1, verdict="FRAUD")
    else:
        e["customer"] = deepcopy(CUSTOMER)
        if kind == "SIM_SWAP": pass
        elif kind == "DEVICE_CHANGE": e.update(old_device_id="D-1", new_device_id="D-2")
        elif kind == "LOGIN": e.update(device_id="D-1", geo="Dhaka", success=True)
        elif kind == "PASSWORD_RESET": e.update(device_id="D-1", method="SMS_OTP")
        elif kind == "BENEFICIARY_ADD": e["beneficiary"] = {"account_id":"X-2", "bank":"Bank", "name":"Payee"}
        else:
            e.update(account_id="A-1", amount=100)
            if kind == "SALARY_CREDIT": e["source"] = "Employer"
            elif kind == "REMITTANCE_IN": e["source_country"] = "MY"
            elif kind == "BILL_PAY": e["biller_category"] = "ELECTRICITY"
            elif kind == "CARD_TXN":
                e.update(card_id="CARD-1", merchant={"id":"M-1", "category":"GROCERY", "country":"BD"}, entry_mode="POS")
            elif kind == "MFS_CASHOUT": e.update(agent_id="AG-1", geo="Rajshahi")
            elif kind == "TRANSFER":
                e.update(rail="NPSB", device_id="D-1", geo="Dhaka", counterparty={"account_id":"X-2", "bank":"Bank", "name":"Payee", "first_seen":None})
    return e

CTX = ValidationContext(session_exists=True, account_owners={"A-1":"C-1"}, next_seq=2)

@pytest.mark.parametrize("kind", sorted(EVENT_TYPES))
def test_all_event_types_validate(kind):
    ctx = None if kind == "SESSION_START" else CTX
    assert validate_event(valid_event(kind), context=ctx)["type"] == kind

def assert_error(payload, code, status=400, context=None):
    with pytest.raises(ValidationError) as err:
        validate_event(payload, context=context)
    assert (err.value.status_code, err.value.code) == (status, code)

def test_malformed_json_and_non_object():
    for raw in (b"{bad", b"[]", b"null", b"\xff"):
        with pytest.raises(ValidationError) as err:
            parse_and_validate_event(raw)
        assert (err.value.status_code, err.value.code) == (400, "MALFORMED_JSON")

def test_missing_and_null_are_missing_field():
    e = base(); e["config"] = CONFIG; del e["received_at"]
    assert_error(e, "MISSING_FIELD")
    e = base(); e["config"] = CONFIG; e["seq"] = None
    assert_error(e, "MISSING_FIELD")

def test_invalid_types_enums_and_timestamps():
    e = valid_event("TRANSFER"); e["amount"] = True
    assert_error(e, "INVALID_FIELD", context=CTX)
    e = valid_event("TRANSFER"); e["amount"] = 0
    assert_error(e, "INVALID_FIELD", context=CTX)
    e = valid_event("TRANSFER"); e["rail"] = "SWIFT"
    assert_error(e, "INVALID_FIELD", context=CTX)
    e = valid_event("LOGIN"); e["success"] = 1
    assert_error(e, "INVALID_FIELD", context=CTX)
    e = valid_event("SESSION_START"); e["config"] = CONFIG; e["ts"] = "2026-12-10T22:30:00Z"
    assert_error(e, "INVALID_FIELD")

def test_unknown_type():
    e = base("WHATEVER"); assert_error(e, "UNKNOWN_TYPE")

def test_unknown_session():
    e = valid_event("LOGIN")
    assert_error(e, "UNKNOWN_SESSION", context=ValidationContext(session_exists=False))

def test_unknown_account_and_internal_payee():
    e = valid_event("TRANSFER"); e["account_id"] = "A-404"
    assert_error(e, "UNKNOWN_ACCOUNT", context=CTX)
    e = valid_event("TRANSFER"); e["rail"] = "INTERNAL"; e["counterparty"]["account_id"] = "A-404"
    assert_error(e, "UNKNOWN_ACCOUNT", context=CTX)

def test_customer_account_ownership_is_invalid_field():
    e = valid_event("TRANSFER"); e["customer"]["id"] = "C-OTHER"
    assert_error(e, "INVALID_FIELD", context=CTX)

def test_payload_mismatch_and_stale_seq():
    original = valid_event("LOGIN")
    ctx = ValidationContext(True, {}, {2: original}, next_seq=3)
    changed = dict(original, geo="Sylhet")
    assert_error(changed, "PAYLOAD_MISMATCH", 409, ctx)
    stale = valid_event("LOGIN"); stale["seq"] = 1
    assert_error(stale, "STALE_SEQ", 409, ValidationContext(True, {}, {}, next_seq=3))

def test_duplicate_identical_payload_is_allowed_for_sequencer_cache():
    original = valid_event("LOGIN")
    ctx = ValidationContext(True, {}, {2: original}, next_seq=3)
    assert validate_event(original, context=ctx) == original

def test_unknown_fields_are_ignored_and_input_is_not_mutated():
    e = valid_event("LOGIN"); e["vendor_extension"] = {"anything": 1}
    out = validate_event(e, context=CTX)
    assert out["vendor_extension"] == {"anything": 1}
    assert out is not e

def test_optional_memo_accepts_absent_null_or_string():
    for memo in ("absent", None, "hello"):
        e = valid_event("TRANSFER")
        if memo != "absent": e["memo"] = memo
        assert validate_event(e, context=CTX)["type"] == "TRANSFER"
    e = valid_event("TRANSFER"); e["memo"] = 4
    assert_error(e, "INVALID_FIELD", context=CTX)

def test_received_at_cannot_precede_event_timestamp():
    e = valid_event("LOGIN"); e["received_at"] = "2026-12-10T22:29:59+06:00"
    assert_error(e, "INVALID_FIELD", context=CTX)

def test_ruleset_contents_are_not_compiled_or_validated_here():
    e = base(); e["config"] = dict(CONFIG, rules={"opaque": "rules are compiler responsibility"})
    assert validate_event(e)["type"] == "SESSION_START"


def test_event_timestamp_must_increase_with_sequence_when_neighbor_is_known():
    later = valid_event("LOGIN")
    later["seq"] = 4
    earlier_known = valid_event("LOGIN")
    earlier_known["seq"] = 3
    earlier_known["ts"] = "2026-12-10T22:31:00+06:00"
    ctx = ValidationContext(True, {}, {3: earlier_known}, next_seq=2)
    assert_error(later, "INVALID_FIELD", context=ctx)

def test_counterparty_first_seen_key_is_required_but_nullable():
    e = valid_event("TRANSFER")
    del e["counterparty"]["first_seen"]
    assert_error(e, "MISSING_FIELD", context=CTX)
    e = valid_event("TRANSFER")
    e["counterparty"]["first_seen"] = "2026-02-30"
    assert_error(e, "INVALID_FIELD", context=CTX)
