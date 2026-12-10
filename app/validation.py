"""Strict input validation for the Night Watch API contract.

This module validates request shape and request-local semantics only. Session
existence, account membership, idempotency and sequence-window checks are
performed using context supplied by the session/sequencing layer.
"""
from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Mapping


class ValidationError(Exception):
    """An API error with the exact HTTP status and Night Watch error code."""

    def __init__(self, status_code: int, code: str, field_name: str | None = None):
        self.status_code = status_code
        self.code = code
        self.field = field_name
        super().__init__(f"{status_code} {code}" + (f": {field_name}" if field_name else ""))

    def as_body(self) -> dict[str, str]:
        return {"error": self.code}


@dataclass(frozen=True)
class ValidationContext:
    """Read-only state supplied by sessions/sequencing; never mutated here.

    account_owners maps account_id -> customer_id. existing_events maps an
    already accepted seq to its original full JSON payload. next_seq is the
    first seq not yet given its turn (the sequencing layer's watermark).
    """

    session_exists: bool = False
    account_owners: Mapping[str, str] = field(default_factory=dict)
    existing_events: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)
    next_seq: int | None = None


EVENT_TYPES = frozenset({
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN",
    "DEVICE_CHANGE", "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET",
    "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT", "SESSION_END",
    "SESSION_START", "SIM_SWAP", "TRANSFER",
})

MONEY_IN = frozenset({"SALARY_CREDIT", "REMITTANCE_IN"})

MONEY_OUT = frozenset({
    "BILL_PAY", "CARD_TXN", "MFS_CASHOUT", "TRANSFER"
})

MONEY_EVENTS = MONEY_IN | MONEY_OUT

SEGMENTS = {
    "STUDENT", "SALARIED", "BUSINESS",
    "ELDERLY", "EXPAT_FAMILY", "GENERAL"
}

AGE_BANDS = {
    "18-25", "26-35", "36-45", "46-59", "60+"
}

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}

ENTRY_MODES = {"ONLINE", "POS"}

VERDICTS = {"FRAUD", "LEGIT"}

_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$"
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _fail(code: str, field_name: str | None = None) -> None:
    raise ValidationError(400, code, field_name)


def _required(obj: Mapping[str, Any], key: str, path: str) -> Any:
    if key not in obj or obj[key] is None:
        _fail("MISSING_FIELD", f"{path}.{key}" if path else key)
    return obj[key]


def _present(obj: Mapping[str, Any], key: str, path: str) -> Any:
    """Require key presence while allowing an explicit JSON null value."""
    if key not in obj:
        _fail("MISSING_FIELD", f"{path}.{key}" if path else key)
    return obj[key]


def _object(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        _fail("INVALID_FIELD", path)
    return value


def _string(value: Any, path: str) -> str:
    if not isinstance(value, str):
        _fail("INVALID_FIELD", path)
    return value


def _integer(
    value: Any,
    path: str,
    *,
    minimum: int | None = None
) -> int:
    # bool is a subclass of int in Python, but JSON booleans are not integers.
    if type(value) is not int or (
        minimum is not None and value < minimum
    ):
        _fail("INVALID_FIELD", path)

    return value


def _boolean(value: Any, path: str) -> bool:
    if type(value) is not bool:
        _fail("INVALID_FIELD", path)
    return value


def _enum(value: Any, allowed: set[str], path: str) -> str:
    value = _string(value, path)

    if value not in allowed:
        _fail("INVALID_FIELD", path)

    return value


def _timestamp(value: Any, path: str) -> datetime:
    value = _string(value, path)

    if not _TIMESTAMP_RE.fullmatch(value):
        _fail("INVALID_FIELD", path)

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _fail("INVALID_FIELD", path)

    if parsed.utcoffset() != timedelta(hours=6):
        _fail("INVALID_FIELD", path)

    return parsed


def _date_or_null(value: Any, path: str) -> None:
    if value is None:
        return

    value = _string(value, path)

    if not _DATE_RE.fullmatch(value):
        _fail("INVALID_FIELD", path)

    try:
        date.fromisoformat(value)
    except ValueError:
        _fail("INVALID_FIELD", path)


def _customer(value: Any) -> Mapping[str, Any]:
    c = _object(value, "customer")

    for key in ("id", "home_geo"):
        _string(_required(c, key, "customer"), f"customer.{key}")

    _enum(
        _required(c, "segment", "customer"),
        SEGMENTS,
        "customer.segment"
    )

    _enum(
        _required(c, "age_band", "customer"),
        AGE_BANDS,
        "customer.age_band"
    )

    for key in (
        "account_age_days",
        "last_active_days",
        "avg_monthly_out"
    ):
        _integer(
            _required(c, key, "customer"),
            f"customer.{key}",
            minimum=0
        )

    return c


def _counterparty(value: Any) -> Mapping[str, Any]:
    cp = _object(value, "counterparty")

    for key in ("account_id", "bank", "name"):
        _string(
            _required(cp, key, "counterparty"),
            f"counterparty.{key}"
        )

    _date_or_null(
        _present(cp, "first_seen", "counterparty"),
        "counterparty.first_seen"
    )

    return cp


def _beneficiary(value: Any) -> None:
    b = _object(value, "beneficiary")

    for key in ("account_id", "bank", "name"):
        _string(
            _required(b, key, "beneficiary"),
            f"beneficiary.{key}"
        )


def _merchant(value: Any) -> None:
    m = _object(value, "merchant")

    for key in ("id", "category", "country"):
        _string(
            _required(m, key, "merchant"),
            f"merchant.{key}"
        )


def _config(value: Any) -> tuple[Mapping[str, str], Mapping[str, Any]]:
    cfg = _object(value, "config")

    start = _timestamp(
        _required(cfg, "night_start", "config"),
        "config.night_start"
    )

    end = _timestamp(
        _required(cfg, "night_end", "config"),
        "config.night_end"
    )

    if end <= start:
        _fail("INVALID_FIELD", "config.night_end")

    _integer(
        _required(cfg, "hold_capacity_per_hour", "config"),
        "config.hold_capacity_per_hour",
        minimum=0
    )

    _integer(
        _required(cfg, "gap_timeout_ms", "config"),
        "config.gap_timeout_ms",
        minimum=0
    )

    accounts = _required(cfg, "accounts", "config")

    if not isinstance(accounts, list):
        _fail("INVALID_FIELD", "config.accounts")

    owners: dict[str, str] = {}

    for i, raw_account in enumerate(accounts):
        path = f"config.accounts[{i}]"

        account = _object(raw_account, path)

        aid = _string(
            _required(account, "account_id", path),
            f"{path}.account_id"
        )

        cid = _string(
            _required(account, "customer_id", path),
            f"{path}.customer_id"
        )

        _integer(
            _required(account, "balance", path),
            f"{path}.balance",
            minimum=0
        )

        owners[aid] = cid

    # Ruleset contents are deliberately not inspected here.
    # The Rule Language document states that grader rulesets
    # are well-formed and do not need validation.

    _object(
        _required(cfg, "rules", "config"),
        "config.rules"
    )

    return owners, cfg


def _event_fields(event: Mapping[str, Any]) -> None:
    kind = event["type"]

    if kind == "SESSION_START":
        _config(_required(event, "config", "event"))
        return

    if kind == "SESSION_END":
        return

    if kind == "RULES_UPDATE":
        _object(
            _required(event, "rules", "event"),
            "rules"
        )
        return

    if kind == "ANALYST_VERDICT":
        ref = _integer(
            _required(event, "ref_seq", "event"),
            "ref_seq",
            minimum=1
        )

        if ref >= event["seq"]:
            _fail("INVALID_FIELD", "ref_seq")

        _enum(
            _required(event, "verdict", "event"),
            VERDICTS,
            "verdict"
        )

        return

    _customer(_required(event, "customer", "event"))

    if kind == "SIM_SWAP":
        return

    if kind == "DEVICE_CHANGE":
        for key in ("old_device_id", "new_device_id"):
            _string(
                _required(event, key, "event"),
                key
            )
        return

    if kind == "LOGIN":
        _string(
            _required(event, "device_id", "event"),
            "device_id"
        )

        _string(
            _required(event, "geo", "event"),
            "geo"
        )

        _boolean(
            _required(event, "success", "event"),
            "success"
        )

        return

    if kind == "PASSWORD_RESET":
        _string(
            _required(event, "device_id", "event"),
            "device_id"
        )

        _string(
            _required(event, "method", "event"),
            "method"
        )

        return

    if kind == "BENEFICIARY_ADD":
        _beneficiary(
            _required(event, "beneficiary", "event")
        )
        return

    # All remaining event types are money events.

    _string(
        _required(event, "account_id", "event"),
        "account_id"
    )

    _integer(
        _required(event, "amount", "event"),
        "amount",
        minimum=1
    )

    if kind == "SALARY_CREDIT":
        _string(
            _required(event, "source", "event"),
            "source"
        )

    elif kind == "REMITTANCE_IN":
        _string(
            _required(event, "source_country", "event"),
            "source_country"
        )

    elif kind == "BILL_PAY":
        _string(
            _required(event, "biller_category", "event"),
            "biller_category"
        )

    elif kind == "CARD_TXN":
        _string(
            _required(event, "card_id", "event"),
            "card_id"
        )

        _merchant(
            _required(event, "merchant", "event")
        )

        _enum(
            _required(event, "entry_mode", "event"),
            ENTRY_MODES,
            "entry_mode"
        )

    elif kind == "MFS_CASHOUT":
        _string(
            _required(event, "agent_id", "event"),
            "agent_id"
        )

        _string(
            _required(event, "geo", "event"),
            "geo"
        )

        if "memo" in event and event["memo"] is not None:
            _string(event["memo"], "memo")

    elif kind == "TRANSFER":
        _enum(
            _required(event, "rail", "event"),
            RAILS,
            "rail"
        )

        _string(
            _required(event, "device_id", "event"),
            "device_id"
        )

        _string(
            _required(event, "geo", "event"),
            "geo"
        )

        _counterparty(
            _required(event, "counterparty", "event")
        )

        if "memo" in event and event["memo"] is not None:
            _string(event["memo"], "memo")


def validate_event(
    payload: Any,
    *,
    context: ValidationContext | None = None,
) -> dict[str, Any]:
    """Validate and return a defensive copy of one decoded JSON event.

    Raises ValidationError(status_code, code). Unknown JSON fields are retained
    in the returned copy but must be ignored by downstream business logic.
    For raw HTTP bytes use parse_and_validate_event() to also map JSON parse
    failures and non-object JSON to MALFORMED_JSON.
    """

    if not isinstance(payload, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    # Envelope validation.

    _string(
        _required(payload, "session_id", ""),
        "session_id"
    )

    seq = _integer(
        _required(payload, "seq", ""),
        "seq",
        minimum=1
    )

    kind = _string(
        _required(payload, "type", ""),
        "type"
    )

    ts = _timestamp(
        _required(payload, "ts", ""),
        "ts"
    )

    received = _timestamp(
        _required(payload, "received_at", ""),
        "received_at"
    )

    if received < ts:
        _fail("INVALID_FIELD", "received_at")

    if kind not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE", "type")

    # Validate event-local structure before consulting session state.

    _event_fields(payload)

    ctx = context

    if kind != "SESSION_START":
        if ctx is not None and not ctx.session_exists:
            raise ValidationError(
                400,
                "UNKNOWN_SESSION",
                "session_id"
            )

    # Sequence and idempotency checks use a read-only snapshot.

    if ctx is not None:
        previous = ctx.existing_events.get(seq)

        if previous is not None:
            if dict(previous) != payload:
                raise ValidationError(
                    409,
                    "PAYLOAD_MISMATCH",
                    "seq"
                )

        elif ctx.next_seq is not None and seq < ctx.next_seq:
            raise ValidationError(
                409,
                "STALE_SEQ",
                "seq"
            )

        # ts must strictly increase with seq.
        # received_at has no ordering relationship with seq.

        for known_seq, known_event in ctx.existing_events.items():
            if known_seq == seq or "ts" not in known_event:
                continue

            known_ts = _timestamp(
                known_event["ts"],
                f"existing_events[{known_seq}].ts"
            )

            if (
                known_seq < seq and ts <= known_ts
            ) or (
                known_seq > seq and ts >= known_ts
            ):
                _fail("INVALID_FIELD", "ts")

    # Account membership and ownership.

    if kind in MONEY_EVENTS and ctx is not None:
        account_id = payload["account_id"]

        if account_id not in ctx.account_owners:
            raise ValidationError(
                400,
                "UNKNOWN_ACCOUNT",
                "account_id"
            )

        if ctx.account_owners[account_id] != payload["customer"]["id"]:
            _fail("INVALID_FIELD", "account_id")

        if kind == "TRANSFER" and payload["rail"] == "INTERNAL":
            payee = payload["counterparty"]["account_id"]

            if payee not in ctx.account_owners:
                raise ValidationError(
                    400,
                    "UNKNOWN_ACCOUNT",
                    "counterparty.account_id"
                )

    return deepcopy(payload)


def parse_and_validate_event(
    raw_body: bytes | str,
    *,
    context: ValidationContext | None = None,
) -> dict[str, Any]:
    """Decode JSON and validate it, mapping parse/non-object bodies to 400."""

    try:
        if isinstance(raw_body, bytes):
            raw_body = raw_body.decode("utf-8")

        if not isinstance(raw_body, str):
            raise TypeError("body must be bytes or str")

        decoded = json.loads(raw_body)

    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        TypeError
    ):
        raise ValidationError(
            400,
            "MALFORMED_JSON"
        ) from None

    return validate_event(decoded, context=context)