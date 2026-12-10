
from app.features import build_facts


def ev(seq, typ, ts, **fields):
    return {
        "seq": seq,
        "type": typ,
        "ts": ts,
        **fields
    }


def test_inclusive_window_boundary_and_current_event_policy():
    history = [
        ev(
            1, "TRANSFER", "2026-12-10T22:50:00+06:00",
            account_id="A1", amount=40,
            counterparty={"account_id": "X1", "first_seen": None}
        ),
        ev(
            2, "BILL_PAY", "2026-12-10T22:59:59+06:00",
            account_id="A1", amount=5
        ),
    ]

    current = ev(
        3, "TRANSFER", "2026-12-10T23:00:00+06:00",
        account_id="A1", amount=10,
        counterparty={"account_id": "X1", "first_seen": None}
    )

    facts = build_facts(
        current,
        history,
        {},
        [
            "f.out_count_10m",
            "f.out_sum_30m_inc",
            "f.out_new_sum_90m"
        ]
    )

    assert facts == {
        "f.out_count_10m": 2,
        "f.out_sum_30m_inc": 55,
        "f.out_new_sum_90m": 40
    }


def test_inclusive_distinct_current_and_same_type_values():
    history = [
        ev(
            1, "TRANSFER", "2026-12-10T22:50:00+06:00",
            account_id="A1",
            counterparty={"account_id": "X"}
        ),
        ev(
            2, "TRANSFER", "2026-12-10T22:55:00+06:00",
            account_id="A1",
            counterparty={"account_id": "X"}
        ),
    ]

    current = ev(
        3, "TRANSFER", "2026-12-10T23:00:00+06:00",
        account_id="A2",
        counterparty={"account_id": "X"}
    )

    f = build_facts(
        current,
        history,
        {},
        [
            "f.cp_senders_30m",
            "f.payers_60m",
            "f.senders_15m"
        ]
    )

    assert f == {
        "f.cp_senders_30m": 2,
        "f.payers_60m": 1,
        "f.senders_15m": 2
    }


def test_exclusive_feature_does_not_count_current_event():
    current = ev(
        1, "CARD_TXN", "2026-12-10T23:00:00+06:00",
        card_id="C1", amount=99
    )

    f = build_facts(
        current,
        [],
        {},
        [
            "f.card_30m",
            "f.card_max_30m",
            "f.small_card_10m"
        ]
    )

    assert f == {
        "f.card_30m": 0,
        "f.card_max_30m": None,
        "f.small_card_10m": 0
    }


def test_current_included_max_and_empty_max_is_null():
    current = ev(
        2, "CARD_TXN", "2026-12-10T23:00:00+06:00",
        card_id="C1", amount=700
    )

    f = build_facts(
        current,
        [],
        {},
        ["f.card_max_120m", "f.tr_max_60m"]
    )

    assert f["f.card_max_120m"] == 700
    assert f["f.tr_max_60m"] is None


def test_dhaka_hour_and_whole_minute_floor_use_ts_not_received_at():
    history = [
        ev(
            1, "SIM_SWAP", "2026-12-10T22:00:59+06:00",
            customer={"id": "C1"}
        )
    ]

    current = ev(
        2,
        "TRANSFER",
        "2026-12-10T23:00:58+06:00",
        received_at="2026-12-11T04:59:00+06:00",
        customer={
            "id": "C1",
            "home_geo": "Rajshahi",
            "avg_monthly_out": 30000
        },
        account_id="A1",
        amount=15000,
        geo="Dhaka",
        counterparty={
            "account_id": "X",
            "first_seen": None
        }
    )

    f = build_facts(
        current,
        history,
        {"balances": {"A1": 65000}},
        [
            "txn.hour",
            "txn.geo_is_home",
            "txn.amount_pct_of_monthly_avg",
            "account.balance",
            "f.mins_since_sim_swap"
        ]
    )

    assert f == {
        "txn.hour": 23,
        "txn.geo_is_home": False,
        "txn.amount_pct_of_monthly_avg": 50,
        "account.balance": 65000,
        "f.mins_since_sim_swap": 59
    }


def test_missing_and_inapplicable_facts_are_null_but_unknown_are_omitted():
    current = ev(
        2,
        "LOGIN",
        "2026-12-10T23:00:00+06:00",
        customer={"id": "C1"}
    )

    f = build_facts(
        current,
        [],
        {},
        [
            "event.memo",
            "account.balance",
            "counterparty.is_new",
            "f.last_memo",
            "f.not_a_real_feature"
        ]
    )

    assert f == {
        "event.memo": None,
        "account.balance": None,
        "counterparty.is_new": None,
        "f.last_memo": None
    }


def test_beneficiary_latest_matching_customer_and_payee():
    history = [
        ev(
            1, "BENEFICIARY_ADD", "2026-12-10T22:00:00+06:00",
            customer={"id": "C1"},
            beneficiary={"account_id": "X"}
        ),
        ev(
            2, "BENEFICIARY_ADD", "2026-12-10T22:30:00+06:00",
            customer={"id": "C2"},
            beneficiary={"account_id": "X"}
        ),
        ev(
            3, "BENEFICIARY_ADD", "2026-12-10T22:45:30+06:00",
            customer={"id": "C1"},
            beneficiary={"account_id": "Y"}
        ),
    ]

    current = ev(
        4,
        "TRANSFER",
        "2026-12-10T23:00:00+06:00",
        customer={"id": "C1"},
        counterparty={
            "account_id": "X",
            "first_seen": None
        }
    )

    assert build_facts(
        current,
        history,
        {},
        ["counterparty.mins_since_beneficiary_add"]
    )["counterparty.mins_since_beneficiary_add"] == 60


def test_counterparty_first_seen_calendar_days_and_confirmed_fraud_verdict_history():
    transfer = ev(
        1, "TRANSFER", "2026-12-10T22:00:00+06:00",
        account_id="A1",
        counterparty={"account_id": "X"}
    )

    verdict = ev(
        2, "ANALYST_VERDICT", "2026-12-10T22:10:00+06:00",
        ref_seq=1,
        verdict="FRAUD"
    )

    current = ev(
        3, "TRANSFER", "2026-12-11T00:01:00+06:00",
        account_id="A1",
        counterparty={
            "account_id": "X",
            "first_seen": "2026-12-09"
        }
    )

    f = build_facts(
        current,
        [transfer, verdict],
        {},
        [
            "counterparty.first_seen_days",
            "counterparty.confirmed_fraud"
        ]
    )

    assert f == {
        "counterparty.first_seen_days": 2,
        "counterparty.confirmed_fraud": True
    }


def test_rules_update_does_not_reset_history():
    # History is intentionally independent of which ruleset was active
    # when the LOGIN was processed. The caller passes all processed events.

    earlier = ev(
        2, "LOGIN", "2026-12-10T22:40:00+06:00",
        customer={"id": "C1"},
        success=False
    )

    earlier2 = ev(
        3, "LOGIN", "2026-12-10T23:03:00+06:00",
        customer={"id": "C1"},
        success=False
    )

    current = ev(
        6,
        "TRANSFER",
        "2026-12-10T23:20:00+06:00",
        customer={"id": "C1"},
        account_id="A1",
        counterparty={
            "account_id": "X",
            "first_seen": None
        }
    )

    assert build_facts(
        current,
        [earlier, earlier2],
        {},
        ["f.failed_logins_45m"]
    )["f.failed_logins_45m"] == 2


def test_features_are_session_scoped_by_caller_history_and_balance():
    current = ev(
        2, "TRANSFER", "2026-12-10T23:00:00+06:00",
        account_id="A1",
        amount=1
    )

    a = build_facts(
        current,
        [
            ev(
                1, "BILL_PAY", "2026-12-10T22:59:00+06:00",
                account_id="A1"
            )
        ],
        {"balances": {"A1": 10}},
        ["f.out_count_10m", "account.balance"]
    )

    b = build_facts(
        current,
        [],
        {"balances": {"A1": 20}},
        ["f.out_count_10m", "account.balance"]
    )

    assert a == {
        "f.out_count_10m": 1,
        "account.balance": 10
    }

    assert b == {
        "f.out_count_10m": 0,
        "account.balance": 20
    }
