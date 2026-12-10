from __future__ import annotations

import sys
import types

from fastapi.testclient import TestClient

from app.main import PipelineError, app

client = TestClient(app)


def _install_stub_modules(monkeypatch, *, duplicate_cached: bool = False, decision: str = "ACK"):
    """Install lightweight stub downstream modules solely for API contract testing."""
    validation_mod = types.ModuleType("app.validation")
    sessions_mod = types.ModuleType("app.sessions")
    sequencing_mod = types.ModuleType("app.sequencing")
    pipeline_mod = types.ModuleType("app.pipeline")

    def validate_event(raw_event):
        if "type" not in raw_event:
            raise PipelineError(400, "MISSING_FIELD")
        if raw_event["type"] == "BAD_TYPE":
            raise PipelineError(400, "UNKNOWN_TYPE")
        return raw_event

    def get_or_init_session(event):
        if event.get("session_id") == "S-MISSING":
            raise PipelineError(400, "UNKNOWN_SESSION")
        return {"session_id": event.get("session_id", "S-1")}

    def process_delivery(session, event):
        if duplicate_cached:
            return {
                "cached": True,
                "outcome": {
                    "status_code": 200,
                    "body": {
                        "decision": "ACK",
                        "reason_codes": ["NONE"],
                        "matched_rules": [],
                        "actions": [],
                    },
                },
            }
        return {"cached": False, "event_to_process": event}

    def evaluate_event(session, event):
        if event.get("type") == "FAIL_COMPILE":
            return 422, {"error": "COMPILATION_FAILED"}
        if decision == "HOLD":
            return 200, {
                "decision": "HOLD",
                "reason_codes": ["ACCOUNT_TAKEOVER"],
                "matched_rules": ["R-ATO-03"],
                "actions": [],
                "balance_after": 65000,
                "facts": {"f.mins_since_sim_swap": 15},
                "explanation": "Held for review.",
            }
        return 200, {
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        }

    validation_mod.validate_event = validate_event  # type: ignore[attr-defined]
    sessions_mod.get_or_init_session = get_or_init_session  # type: ignore[attr-defined]
    sequencing_mod.process_delivery = process_delivery  # type: ignore[attr-defined]
    pipeline_mod.evaluate_event = evaluate_event  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "app.validation", validation_mod)
    monkeypatch.setitem(sys.modules, "app.sessions", sessions_mod)
    monkeypatch.setitem(sys.modules, "app.sequencing", sequencing_mod)
    monkeypatch.setitem(sys.modules, "app.pipeline", pipeline_mod)


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_malformed_json_and_non_object_payloads():
    for bad_body in ["", "   ", "{not valid json", "[1, 2, 3]", '"just a string"', "123", "null", "true"]:
        res = client.post("/decide", content=bad_body)
        assert res.status_code == 400
        assert res.json() == {"error": "MALFORMED_JSON"}


def test_decide_ack_flow(monkeypatch):
    _install_stub_modules(monkeypatch)
    payload = {
        "session_id": "S-014",
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00",
        "received_at": "2026-12-10T22:30:00+06:00",
    }
    res = client.post("/decide", json=payload)
    assert res.status_code == 200
    assert res.json() == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def test_decide_money_event_response(monkeypatch):
    _install_stub_modules(monkeypatch, decision="HOLD")
    payload = {
        "session_id": "S-014",
        "seq": 6,
        "type": "TRANSFER",
        "ts": "2026-12-10T23:20:00+06:00",
        "received_at": "2026-12-10T23:20:03+06:00",
        "amount": 15000,
    }
    res = client.post("/decide", json=payload)
    assert res.status_code == 200
    body = res.json()
    assert body["decision"] == "HOLD"
    assert isinstance(body["balance_after"], int)
    assert body["balance_after"] == 65000
    assert body["facts"] == {"f.mins_since_sim_swap": 15}


def test_decide_duplicate_cached_outcome(monkeypatch):
    _install_stub_modules(monkeypatch, duplicate_cached=True)
    payload = {
        "session_id": "S-014",
        "seq": 2,
        "type": "LOGIN",
        "ts": "2026-12-10T22:40:00+06:00",
        "received_at": "2026-12-10T22:40:02+06:00",
    }
    res = client.post("/decide", json=payload)
    assert res.status_code == 200
    assert res.json()["decision"] == "ACK"


def test_decide_propagates_400_and_422_errors(monkeypatch):
    _install_stub_modules(monkeypatch)
    res_400 = client.post("/decide", json={"session_id": "S-MISSING", "seq": 1, "type": "LOGIN"})
    assert res_400.status_code == 400
    assert res_400.json() == {"error": "UNKNOWN_SESSION"}

    res_422 = client.post("/decide", json={"session_id": "S-1", "seq": 1, "type": "FAIL_COMPILE"})
    assert res_422.status_code == 422
    assert res_422.json() == {"error": "COMPILATION_FAILED"}


def test_disallowed_extra_endpoint_returns_404():
    res = client.get("/status")
    assert res.status_code == 404