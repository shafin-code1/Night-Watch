import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest


class LiveOrLocalClient:
    """Unified test client supporting both FastAPI in-process TestClient and a live URL."""

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = base_url.rstrip("/") if base_url else None
        if self.base_url:
            self._client = httpx.Client(base_url=self.base_url, timeout=8.0)
        else:
            from fastapi.testclient import TestClient
            from app.main import app

            self._client = TestClient(app)

    def get(self, path: str) -> httpx.Response:
        return self._client.get(path)

    def post_json(self, path: str, payload: Any) -> httpx.Response:
        return self._client.post(path, json=payload)

    def post_raw(self, path: str, raw_body: str) -> httpx.Response:
        return self._client.post(
            path,
            content=raw_body.encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    def close(self) -> None:
        self._client.close()


@pytest.fixture
def client():
    base_url = os.getenv("NIGHT_WATCH_BASE_URL")
    c = LiveOrLocalClient(base_url=base_url)
    yield c
    c.close()


@pytest.fixture(scope="session")
def night_0_data() -> Dict[str, Any]:
    candidates = [
        Path("Night_Watch_Night_0.json"),
        Path(__file__).resolve().parent.parent / "Night_Watch_Night_0.json",
    ]
    for p in candidates:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    pytest.fail("Night_Watch_Night_0.json not found in project root.")


def make_customer(
    cid: str = "C-100",
    segment: str = "SALARIED",
    age_band: str = "26-35",
    account_age_days: int = 730,
    last_active_days: int = 2,
    avg_monthly_out: int = 25000,
    home_geo: str = "Dhaka",
) -> Dict[str, Any]:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "account_age_days": account_age_days,
        "last_active_days": last_active_days,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def make_session_start(
    session_id: str,
    accounts: Optional[List[Dict[str, Any]]] = None,
    rules: Optional[Dict[str, Any]] = None,
    hold_capacity_per_hour: int = 5,
    gap_timeout_ms: int = 200,
    ts: str = "2026-12-10T22:00:00+06:00",
) -> Dict[str, Any]:
    if accounts is None:
        accounts = [
            {"account_id": "A-100", "customer_id": "C-100", "balance": 100000},
            {"account_id": "A-200", "customer_id": "C-200", "balance": 50000},
        ]
    if rules is None:
        rules = {
            "version": "R-TEST-1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [],
        }
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": ts,
        "config": {
            "night_start": ts,
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_capacity_per_hour,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": copy.deepcopy(accounts),
            "rules": copy.deepcopy(rules),
        },
    }


def make_transfer(
    session_id: str,
    seq: int,
    ts: str,
    account_id: str = "A-100",
    customer_id: str = "C-100",
    amount: int = 5000,
    rail: str = "NPSB",
    device_id: str = "D-01",
    geo: str = "Dhaka",
    cp_account_id: str = "X-900",
    cp_bank: str = "BRAC Bank",
    cp_name: str = "Test Payee",
    first_seen: Optional[str] = None,
    memo: Optional[str] = "payment",
    customer_overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cust = make_customer(cid=customer_id)
    if customer_overrides:
        cust.update(customer_overrides)
    evt: Dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": cust,
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": device_id,
        "geo": geo,
        "counterparty": {
            "account_id": cp_account_id,
            "bank": cp_bank,
            "name": cp_name,
            "first_seen": first_seen,
        },
    }
    if memo is not None:
        evt["memo"] = memo
    return evt