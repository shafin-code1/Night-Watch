
"""Night Watch facts and historical features (Rule Language §1.5–§1.6, §2).

Public API:
    build_facts(event, history, session_state, required_fact_names) -> dict

`history` must contain only valid, non-duplicate events already processed in
this session, in seq order; it must not contain the current event. `session_state`
is a session-local mapping/object. Recognized state keys are `balances` or
`account_balances` (account_id -> available integer balance), and
`confirmed_fraud_payees` (iterable of payee account IDs). A history of
ANALYST_VERDICT events is also consulted for confirmed-fraud facts.

Only requested facts are calculated. Unsupported/unknown names are omitted;
known but inapplicable or unavailable facts are returned as None (JSON null).
Feature counts/sums return zero when their defined population is empty.
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo
from typing import Any, Iterable, Mapping

_DHAKA = ZoneInfo("Asia/Dhaka")
_MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
_OUTGOING = _MONEY_OUT


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _path(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, Mapping):
            if part not in cur:
                return None
            cur = cur[part]
        else:
            if not hasattr(cur, part):
                return None
            cur = getattr(cur, part)
    return cur


def _ts(event: Any) -> datetime | None:
    value = _get(event, "ts")
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None

    if dt.tzinfo is None:
        # The API contract supplies +06:00 timestamps. Naive values are not
        # valid inputs, so do not silently reinterpret them.
        return None

    return dt.astimezone(_DHAKA)


def _minutes_between(earlier: datetime, later: datetime) -> int:
    return int((later - earlier).total_seconds() // 60)


def _typed_key(value: Any) -> tuple[type, Any]:
    # Python considers True == 1; the spec explicitly says different types differ.
    try:
        hash(value)
        payload = value
    except TypeError:
        payload = repr(value)
    return type(value), payload


def _state_value(state: Any, *names: str) -> Any:
    for name in names:
        value = _get(state, name)
        if value is not None:
            return value
    return None


# Each entry: (event types, grouping key path on event, window minutes,
# current event counts, result kind, optional filter).
# The table below is transcribed from the published keyword table.
_FEATURES: dict[str, tuple] = {}


def _add(name: str, types: set[str], key: str, window: int | None,
         include_current: bool, kind: str = "count", filt=None) -> None:
    _FEATURES[name] = (types, key, window, include_current, kind, filt)


_add("f.agents_90m", {"MFS_CASHOUT"}, "account_id", 90, True, "distinct:agent_id")
_add("f.bills_20m", {"BILL_PAY"}, "account_id", 20, False)
_add("f.card_30m", {"CARD_TXN"}, "card_id", 30, False)
_add("f.card_cnt_5m", {"CARD_TXN"}, "card_id", 5, False)
_add("f.card_count_10m", {"CARD_TXN"}, "card_id", 10, False)
_add("f.card_max_120m", {"CARD_TXN"}, "card_id", 120, True, "max:amount")
_add("f.card_max_30m", {"CARD_TXN"}, "card_id", 30, False, "max:amount")
_add("f.card_txn_15m", {"CARD_TXN"}, "card_id", 15, False)
_add("f.cash_count_60m", {"MFS_CASHOUT"}, "customer.id", 60, False)
_add("f.cash_max_45m", {"MFS_CASHOUT"}, "account_id", 45, False, "max:amount")
_add("f.cashouts_10m", {"MFS_CASHOUT"}, "account_id", 10, False)
_add("f.cp_senders_30m", {"TRANSFER"}, "counterparty.account_id", 30, True, "distinct:account_id")
_add("f.cust_amt_60m", {"TRANSFER", "LOGIN"}, "customer.id", 60, False, "sum:amount")
_add("f.dev_big_60m", {"TRANSFER", "MFS_CASHOUT"}, "device_id", 60, False, "count",
     lambda e: type(_path(e, "amount")) is int and _path(e, "amount") >= 10000)
_add("f.dev_fail_30m", {"LOGIN"}, "device_id", 30, False, "count",
     lambda e: _path(e, "success") is False)
_add("f.dev_people_60m", {"LOGIN", "TRANSFER"}, "device_id", 60, False, "distinct:customer.id")
_add("f.devices_60m", {"LOGIN"}, "customer.id", 60, False, "distinct:device_id")
_add("f.failed_25m", {"LOGIN"}, "customer.id", 25, False, "count",
     lambda e: _path(e, "success") is False)

for n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{n}m", {"LOGIN"}, "customer.id", n, False, "count",
         lambda e: _path(e, "success") is False)

_add("f.last_memo", {"TRANSFER"}, "account_id", None, False, "latest:memo")
_add("f.last_out_memo", {"TRANSFER", "MFS_CASHOUT"}, "account_id", None, False, "latest:memo")
_add("f.last_reset_method", {"PASSWORD_RESET"}, "customer.id", None, False, "latest:method")
_add("f.mins_since_device_change", {"DEVICE_CHANGE"}, "customer.id", None, False, "since")
_add("f.mins_since_fail", {"LOGIN"}, "customer.id", None, False, "since",
     lambda e: _path(e, "success") is False)
_add("f.mins_since_login", {"LOGIN"}, "customer.id", None, False, "since",
     lambda e: _path(e, "success") is True)
_add("f.mins_since_out", _OUTGOING, "account_id", None, False, "since")
_add("f.mins_since_reset", {"PASSWORD_RESET"}, "customer.id", None, False, "since")
_add("f.mins_since_sim_swap", {"SIM_SWAP"}, "customer.id", None, False, "since")
_add("f.new_device", {"DEVICE_CHANGE"}, "customer.id", None, False, "latest:new_device_id")
_add("f.out_cnt_60m", _OUTGOING, "account_id", 60, False)

for n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{n}m", _OUTGOING, "account_id", n, False)

_add("f.out_new_sum_90m", {"TRANSFER"}, "account_id", 90, False, "sum:amount",
     lambda e: _path(e, "counterparty.first_seen") is None)
_add("f.out_sum_30m_inc", _OUTGOING, "account_id", 30, True, "sum:amount")

for n in (15, 30, 60, 90):
    _add(f"f.out_sum_{n}m", _OUTGOING, "account_id", n, False, "sum:amount")

_add("f.payers_60m", {"TRANSFER"}, "counterparty.account_id", 60, False, "distinct:account_id")
_add("f.senders_15m", {"TRANSFER"}, "counterparty.account_id", 15, True, "distinct:account_id")
_add("f.senders_to_cp_60m", {"TRANSFER"}, "counterparty.account_id", 60, True, "distinct:account_id")
_add("f.small_card_10m", {"CARD_TXN"}, "card_id", 10, False, "count",
     lambda e: type(_path(e, "amount")) is int and _path(e, "amount") <= 100)
_add("f.tr_max_60m", {"TRANSFER"}, "account_id", 60, False, "max:amount")


def _matches_key(candidate: Any, current: Any, path: str) -> bool:
    a, b = _path(candidate, path), _path(current, path)
    return a is not None and b is not None and _typed_key(a) == _typed_key(b)


def _history_events(history: Iterable[Any]) -> list[Any]:
    result = []
    for item in history or ():
        # Support either raw events or wrappers {event: ...}; no other
        # wrapper metadata is used to determine time/order.
        ev = _get(item, "event", item)
        if ev is not None:
            result.append(ev)
    return result


def _within_window(candidate: Any, current_ts: datetime, minutes: int) -> bool:
    past_ts = _ts(candidate)
    if past_ts is None:
        return False
    delta = current_ts - past_ts
    return 0 <= delta.total_seconds() <= minutes * 60


def _feature_value(name: str, event: Any, history: list[Any], now: datetime) -> Any:
    types, key, window, include_current, kind, filt = _FEATURES[name]
    current_key = _path(event, key)

    if current_key is None:
        return None

    candidates = []

    for past in history:
        if _get(past, "type") not in types or not _matches_key(past, event, key):
            continue

        pts = _ts(past)
        if pts is None or pts > now:
            continue

        if window is not None and not _within_window(past, now, window):
            continue

        if filt is not None and not filt(past):
            continue

        candidates.append(past)

    # Explicitly inclusive features count the current event, but only when
    # its type/key/time/filter satisfy the same definition. All other features
    # count history only.
    current_qualifies = (
        _get(event, "type") in types and (filt is None or filt(event))
    )

    if include_current and current_qualifies:
        if window is None or _within_window(event, now, window):
            candidates.append(event)

    if kind.startswith("distinct:"):
        path = kind.split(":", 1)[1]
        values = [_path(e, path) for e in candidates]
        return len({_typed_key(v) for v in values if v is not None})

    if kind == "count":
        return len(candidates)

    if kind == "sum:amount":
        return sum(
            v for e in candidates
            if type(v := _path(e, "amount")) is int
        )

    if kind == "max:amount":
        values = [
            v for e in candidates
            if type(v := _path(e, "amount")) is int
        ]
        return max(values) if values else None

    if kind.startswith("latest:"):
        value_path = kind.split(":", 1)[1]

        if not candidates:
            return None

        latest = max(
            candidates,
            key=lambda e: (_ts(e), _get(e, "seq", -1))
        )

        return _path(latest, value_path)

    if kind == "since":
        if not candidates:
            return None

        latest = max(
            candidates,
            key=lambda e: (_ts(e), _get(e, "seq", -1))
        )

        past_ts = _ts(latest)
        return _minutes_between(past_ts, now) if past_ts else None

    return None


def _confirmed_fraud(event: Any, history: list[Any], state: Any) -> bool:
    payee = _path(event, "counterparty.account_id")

    if payee is None:
        return False

    known = _state_value(
        state,
        "confirmed_fraud_payees",
        "fraudulent_payees"
    ) or ()

    if payee in known:
        return True

    by_seq = {_get(e, "seq"): e for e in history}

    for verdict in history:
        if (
            _get(verdict, "type") != "ANALYST_VERDICT"
            or _get(verdict, "verdict") != "FRAUD"
        ):
            continue

        target = by_seq.get(_get(verdict, "ref_seq"))

        if (
            target is not None
            and _get(target, "type") == "TRANSFER"
            and _path(target, "counterparty.account_id") == payee
        ):
            return True

    return False


def _beneficiary_minutes(
    event: Any,
    history: list[Any],
    now: datetime
) -> int | None:

    customer = _path(event, "customer.id")
    payee = _path(event, "counterparty.account_id")

    matches = []

    for past in history:
        if (
            _get(past, "type") == "BENEFICIARY_ADD"
            and _path(past, "customer.id") == customer
            and _path(past, "beneficiary.account_id") == payee
        ):
            pt = _ts(past)

            if pt is not None and pt <= now:
                matches.append((pt, _get(past, "seq", -1)))

    if not matches:
        return None

    return _minutes_between(max(matches)[0], now)


def _built_in(
    name: str,
    event: Any,
    history: list[Any],
    state: Any,
    now: datetime
) -> tuple[bool, Any]:

    typ = _get(event, "type")

    if name == "account.balance":
        if typ not in _MONEY_OUT:
            return True, None

        account = _get(event, "account_id")
        balances = _state_value(state, "balances", "account_balances")

        if isinstance(balances, Mapping) and account in balances:
            return True, balances[account]

        # A flat account_id -> balance state is also a supported mapping form.
        if (
            isinstance(state, Mapping)
            and account in state
            and type(state[account]) is int
        ):
            return True, state[account]

        return True, None

    if name in {
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg"
    }:

        if typ not in _MONEY_OUT:
            return True, None

        if name == "txn.hour":
            return True, now.hour

        if name == "txn.geo_is_home":
            geo = _get(event, "geo")
            home = _path(event, "customer.home_geo")

            return (
                (True, geo == home)
                if geo is not None and home is not None
                else (True, None)
            )

        amount = _get(event, "amount")
        avg = _path(event, "customer.avg_monthly_out")

        if type(amount) is not int or type(avg) is not int:
            return True, None

        return True, amount * 100 // max(1, avg)

    if name.startswith("counterparty."):
        if typ != "TRANSFER":
            return True, None

        first_seen = _path(event, "counterparty.first_seen")

        if name == "counterparty.is_new":
            return True, first_seen is None

        if name == "counterparty.first_seen_days":
            if first_seen is None:
                return True, None

            try:
                first_date = (
                    date.fromisoformat(first_seen)
                    if isinstance(first_seen, str)
                    else first_seen
                )

                if isinstance(first_date, datetime):
                    first_date = first_date.date()

                return True, (now.date() - first_date).days

            except (TypeError, ValueError):
                return True, None

        if name == "counterparty.confirmed_fraud":
            return True, _confirmed_fraud(event, history, state)

        if name == "counterparty.mins_since_beneficiary_add":
            return True, _beneficiary_minutes(event, history, now)

    return False, None


def build_facts(
    event: Mapping[str, Any] | Any,
    history: Iterable[Mapping[str, Any] | Any],
    session_state: Mapping[str, Any] | Any,
    required_fact_names: Iterable[str]
) -> dict[str, Any]:
    """Build exactly the requested, specification-defined facts for one event.

    Args:
        event: Current event object/dict (must include timezone-aware ``ts``).
        history: Earlier processed valid non-duplicate events in seq order.
        session_state: Session-local balances and optional confirmed-fraud set.
        required_fact_names: Fact keywords referenced by enabled rules and
            mandatory response facts. Unknown names are intentionally omitted.

    Returns:
        Mapping from each recognized requested keyword to its value. Missing
        or inapplicable known facts map to ``None``. Event paths are resolved
        only when present and non-null. No history is mutated.
    """
    events = _history_events(history)
    now = _ts(event)
    result: dict[str, Any] = {}

    for name in dict.fromkeys(required_fact_names or ()):
        if not isinstance(name, str):
            continue

        if name.startswith("event."):
            value = _path(event, name[6:])
            result[name] = value

        elif name in _FEATURES:
            result[name] = (
                _feature_value(name, event, events, now)
                if now is not None
                else None
            )

        else:
            known, value = (
                _built_in(name, event, events, session_state, now)
                if now is not None
                else (
                    name in {
                        "account.balance",
                        "txn.hour",
                        "txn.geo_is_home",
                        "txn.amount_pct_of_monthly_avg",
                        "counterparty.is_new",
                        "counterparty.first_seen_days",
                        "counterparty.confirmed_fraud",
                        "counterparty.mins_since_beneficiary_add"
                    },
                    None
                )
            )

            if known:
                result[name] = value

    return result
