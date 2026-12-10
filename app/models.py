from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


DecisionType = Literal["APPROVE", "HOLD", "DECLINE", "ACK"]
VerdictType = Literal["FRAUD", "LEGIT"]
RailType = Literal["NPSB", "BEFTN", "RTGS", "INTERNAL"]
EntryModeType = Literal["ONLINE", "POS"]
SegmentType = Literal[
    "STUDENT",
    "SALARIED",
    "BUSINESS",
    "ELDERLY",
    "EXPAT_FAMILY",
    "GENERAL",
]
AgeBandType = Literal["18-25", "26-35", "36-45", "46-59", "60+"]
ReasonCodeType = Literal[
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
    "ACCOUNT_FROZEN",
    "INSUFFICIENT_FUNDS",
    "HOLD_CAPACITY_EXCEEDED",
]
ErrorCodeType = Literal[
    "MALFORMED_JSON",
    "MISSING_FIELD",
    "INVALID_FIELD",
    "UNKNOWN_TYPE",
    "UNKNOWN_SESSION",
    "UNKNOWN_ACCOUNT",
    "PAYLOAD_MISMATCH",
    "STALE_SEQ",
    "COMPILATION_FAILED",
]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ErrorResponse(BaseModel):
    error: ErrorCodeType


class FreezeAction(BaseModel):
    type: Literal["FREEZE"] = "FREEZE"
    account_id: str


class DecideResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    decision: DecisionType
    reason_codes: list[str] = Field(default_factory=lambda: ["NONE"])
    matched_rules: list[str] = Field(default_factory=list)
    actions: list[FreezeAction] = Field(default_factory=list)
    balance_after: int | None = None
    facts: dict[str, Any] | None = None
    explanation: str | None = None


class CustomerBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    segment: SegmentType
    age_band: AgeBandType
    account_age_days: int
    last_active_days: int
    avg_monthly_out: int
    home_geo: str


class CounterpartyBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    account_id: str
    bank: str
    name: str
    first_seen: str | None = None


class BeneficiaryBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    account_id: str
    bank: str
    name: str


class MerchantBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    category: str
    country: str


class AccountConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    account_id: str
    customer_id: str
    balance: int


class RulesetInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: str
    default: dict[str, Any]
    rules: list[dict[str, Any]] = Field(default_factory=list)


class SessionConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    night_start: str
    night_end: str
    hold_capacity_per_hour: int
    gap_timeout_ms: int
    accounts: list[AccountConfig]
    rules: RulesetInput


class EventEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")

    session_id: str
    seq: int
    type: str
    ts: str
    received_at: str


@dataclass
class RecordedOutcome:
    """Stored response for a sequence number to guarantee idempotency."""

    status_code: int
    body: dict[str, Any]
    payload_fingerprint: str | None = None


@dataclass
class SessionState:
    """Basic in-memory session state container shared across modules."""

    session_id: str
    config: dict[str, Any] = field(default_factory=dict)
    accounts: dict[str, int] = field(default_factory=dict)
    frozen_accounts: set[str] = field(default_factory=set)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    active_ruleset: dict[str, Any] | None = None
    outcomes_by_seq: dict[int, RecordedOutcome] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)