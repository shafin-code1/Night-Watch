"""Unit tests for app.rules.compiler."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from app.rules.compiler import RuleCompilationError, compile_ruleset


def test_compile_night_0_rulesets() -> None:
    night0_path = Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json"
    data = json.loads(night0_path.read_text(encoding="utf-8"))

    r1 = data["deliveries"][0]["event"]["config"]["rules"]
    compiled_r1 = compile_ruleset(r1)
    assert compiled_r1.version == "R-1"
    assert len(compiled_r1.rules) == 1
    assert compiled_r1.rules[0].id == "R-ATO-02"
    assert compiled_r1.rules[0].stop is True
    assert compiled_r1.rules[0].then == {
        "decision": "DECLINE",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": True,
    }
    assert compiled_r1.rules[0].when == {
        "all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        ]
    }

    r2 = data["deliveries"][4]["event"]["rules"]
    compiled_r2 = compile_ruleset(r2)
    assert compiled_r2.version == "R-2"
    assert [r.id for r in compiled_r2.rules] == ["R-ATO-02", "R-ATO-03"]
    assert compiled_r2.rules[1].when == {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    }
    assert compiled_r2.rules[1].then == {
        "decision": "HOLD",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": False,
    }
    assert compiled_r2.rules[1].stop is False
    assert set(compiled_r2.referenced_facts) == {
        "f.mins_since_sim_swap",
        "counterparty.is_new",
        "event.amount",
        "f.out_count_10m",
        "f.failed_logins_45m",
    }


def test_disabled_rules_are_skipped_and_priority_tie_broken_by_id() -> None:
    ruleset = {
        "version": "R-TEST",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-2",
                "priority": 5,
                "enabled": True,
                "text": 'If the rail is "RTGS", then hold it for the analysts as mule activity, and keep checking the rest.',
            },
            {
                "id": "R-1",
                "priority": 5,
                "enabled": True,
                "text": "If the amount is more than 10000 Taka, then decline it as a social engineering scam, and don't check any further rules.",
            },
            {
                "id": "R-DISABLED",
                "priority": 1,
                "enabled": False,
                "text": "completely invalid or uncompilable text because rule is disabled",
            },
        ],
    }
    compiled = compile_ruleset(ruleset)
    assert [r.id for r in compiled.rules] == ["R-1", "R-2"]


def test_paraphrases_and_negation_and_lists() -> None:
    ruleset = {
        "version": "R-PARA",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-NEG",
                "priority": 10,
                "enabled": True,
                "text": "If it is not the case that the rail is one of these: \"NPSB\", \"RTGS\", then approve it with no fraud reason, and keep checking the rest.",
            },
            {
                "id": "R-MISSING",
                "priority": 20,
                "enabled": True,
                "text": "If the memo is missing or null, then hold it for the analysts as card testing, and don't check any further rules.",
            },
        ],
    }
    compiled = compile_ruleset(ruleset)
    assert compiled.rules[0].when == {
        "not": {"fact": "event.rail", "op": "in", "value": ["NPSB", "RTGS"]}
    }
    assert compiled.rules[0].then == {
        "decision": "APPROVE",
        "reason": "NONE",
        "freeze": False,
    }
    assert compiled.rules[1].when == {
        "fact": "event.memo",
        "op": "is_missing",
        "value": None,
    }


def test_compilation_failures() -> None:
    bad_texts = [
        # Vague boundary word ("around")
        "If the amount is around 50000 Taka, then decline it as mule activity, and don't check any further rules.",
        # Forbidden outcome verb ("block")
        "If the amount is 50000 Taka or more, then block it as mule activity, and don't check any further rules.",
        # Missing stop/continue clause
        "If the amount is 50000 Taka or more, then decline it as mule activity.",
        # Unsupported window (12m not in {10, 15, 20, 25, 30})
        "If the account has already sent 2 or more outgoing payments in the 12 minutes before this one, then decline it as mule activity, and don't check any further rules.",
        # Freeze on non-DECLINE
        "If the amount is 50000 Taka or more, then hold it as mule activity, freeze the account, and don't check any further rules.",
    ]
    for idx, bad_text in enumerate(bad_texts):
        ruleset = {
            "version": f"R-BAD-{idx}",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": f"R-{idx}", "priority": 1, "enabled": True, "text": bad_text}
            ],
        }
        with pytest.raises(RuleCompilationError):
            compile_ruleset(ruleset)