"""Per-session account ledger for Night Watch (Problem Statement 7, 8, 10).

One Ledger instance belongs to exactly one session (one simulated night).
All money is integer Taka. `available` is the spendable balance: opening
balance, plus credits, minus approved debits, minus holds that are open or
captured.

The ledger moves money only. It does not decide, validate requests, track
freezes or count hold capacity.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

__all__ = [
    "Ledger",
    "LedgerEntry",
    "Hold",
    "LedgerError",
    "UnknownAccount",
    "InsufficientFunds",
    "DuplicateMovement",
]


class LedgerError(Exception):
    """A call that would corrupt the ledger. It indicates a caller bug."""


class UnknownAccount(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    pass


class DuplicateMovement(LedgerError):
    """A money event with this seq has already been applied."""


@dataclass(frozen=True)
class Hold:
    seq: int
    account_id: str
    amount: int
    internal_to: str | None  # receiving A-account of a held INTERNAL transfer
    status: str = "OPEN"  # OPEN | RELEASED | CAPTURED


@dataclass(frozen=True)
class LedgerEntry:
    kind: str  # CREDIT | DEBIT | RESERVE | RELEASE | CAPTURE
    account_id: str
    amount: int
    available_delta: int  # change in this account's available balance
    balance_after: int
    seq: int | None  # event that caused the movement
    ref_seq: int | None = None  # for RELEASE / CAPTURE: the held event


def _read(item: Any, name: str) -> Any:
    return item[name] if isinstance(item, Mapping) else getattr(item, name)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_amount(amount: Any) -> None:
    if not _is_int(amount) or amount <= 0:
        raise ValueError(f"amount must be a positive integer, got {amount!r}")


class Ledger:
    def __init__(self, accounts: Iterable[Any]) -> None:
        """Build from SESSION_START `config.accounts`.

        Each item is a dict or an object with account_id, customer_id, balance.
        """
        self._available: dict[str, int] = {}
        self._customers: dict[str, str] = {}
        self._holds: dict[int, Hold] = {}
        self._moved_seqs: set[int] = set()
        self._history: list[LedgerEntry] = []
        self._lock = threading.RLock()

        for item in accounts:
            account_id = _read(item, "account_id")
            balance = _read(item, "balance")
            if account_id in self._available:
                raise ValueError(f"duplicate account {account_id!r}")
            if not _is_int(balance) or balance < 0:
                raise ValueError(f"invalid opening balance {balance!r}")
            self._available[account_id] = balance
            self._customers[account_id] = _read(item, "customer_id")

    # ---------------------------------------------------------------- lookup

    def has_account(self, account_id: str) -> bool:
        return account_id in self._available

    def customer_of(self, account_id: str) -> str:
        self._require_account(account_id)
        return self._customers[account_id]

    def available(self, account_id: str) -> int:
        """Spendable balance now (the `account.balance` fact before an event)."""
        self._require_account(account_id)
        return self._available[account_id]

    def can_afford(self, account_id: str, amount: int) -> bool:
        """Pipeline step 3. A balance equal to the amount is enough."""
        _require_amount(amount)
        return self.available(account_id) >= amount

    def reserved(self, account_id: str) -> int:
        """Total of this account's open holds."""
        self._require_account(account_id)
        with self._lock:
            return sum(
                h.amount
                for h in self._holds.values()
                if h.account_id == account_id and h.status == "OPEN"
            )

    def get_hold(self, seq: int) -> Hold | None:
        return self._holds.get(seq)

    @property
    def history(self) -> tuple[LedgerEntry, ...]:
        with self._lock:
            return tuple(self._history)

    # -------------------------------------------------------------- movement

    def credit(self, account_id: str, amount: int, *, seq: int) -> int:
        """SALARY_CREDIT / REMITTANCE_IN. Applies to frozen accounts too."""
        with self._lock:
            _require_amount(amount)
            self._require_account(account_id)
            self._require_new_seq(seq)
            self._moved_seqs.add(seq)
            self._post("CREDIT", account_id, amount, amount, seq)
            return self._available[account_id]

    def debit(
        self,
        account_id: str,
        amount: int,
        *,
        seq: int,
        internal_to: str | None = None,
    ) -> int:
        """Approved money-out. `internal_to` is credited immediately."""
        with self._lock:
            self._check_out(account_id, amount, seq, internal_to)
            self._moved_seqs.add(seq)
            self._post("DEBIT", account_id, amount, -amount, seq)
            if internal_to is not None:
                self._post("CREDIT", internal_to, amount, amount, seq)
            # Read after the credit, so a transfer to itself nets to zero.
            return self._available[account_id]

    def reserve(
        self,
        account_id: str,
        amount: int,
        *,
        seq: int,
        internal_to: str | None = None,
    ) -> int:
        """Held money-out. `internal_to` is credited only on capture."""
        with self._lock:
            self._check_out(account_id, amount, seq, internal_to)
            self._moved_seqs.add(seq)
            self._holds[seq] = Hold(seq, account_id, amount, internal_to)
            self._post("RESERVE", account_id, amount, -amount, seq)
            return self._available[account_id]

    def release(self, ref_seq: int, *, seq: int | None = None) -> bool:
        """FRAUD verdict: return the money. False if there is no open hold."""
        with self._lock:
            hold = self._open_hold(ref_seq)
            if hold is None:
                return False
            self._holds[ref_seq] = replace(hold, status="RELEASED")
            self._post(
                "RELEASE", hold.account_id, hold.amount, hold.amount, seq, ref_seq
            )
            return True

    def capture(self, ref_seq: int, *, seq: int | None = None) -> bool:
        """LEGIT verdict: make the debit final. False if there is no open hold."""
        with self._lock:
            hold = self._open_hold(ref_seq)
            if hold is None:
                return False
            self._holds[ref_seq] = replace(hold, status="CAPTURED")
            self._post("CAPTURE", hold.account_id, hold.amount, 0, seq, ref_seq)
            if hold.internal_to is not None:
                self._post(
                    "CREDIT", hold.internal_to, hold.amount, hold.amount, seq, ref_seq
                )
            return True

    # ------------------------------------------------------- pipeline helpers

    def apply_verdict(
        self, ref_seq: int, verdict: str, *, seq: int | None = None
    ) -> bool:
        """Money effect of ANALYST_VERDICT. True only if an open hold changed."""
        if verdict == "FRAUD":
            return self.release(ref_seq, seq=seq)
        if verdict == "LEGIT":
            return self.capture(ref_seq, seq=seq)
        raise ValueError(f"unknown verdict {verdict!r}")

    def apply_money_out(
        self,
        *,
        seq: int,
        account_id: str,
        amount: int,
        decision: str,
        rail: str | None = None,
        counterparty_account_id: str | None = None,
    ) -> int:
        """Pipeline step 7 for money-out events. Returns `balance_after`.

        `decision` is the FINAL decision (after hold capacity). Pass `rail` and
        `counterparty_account_id` for transfers; only INTERNAL credits a payee.
        Also use it for the DECLINEs of steps 2 and 3.
        """
        internal_to = None
        if rail == "INTERNAL":
            if counterparty_account_id is None:
                raise ValueError("INTERNAL transfer needs a counterparty account")
            internal_to = counterparty_account_id

        if decision == "APPROVE":
            return self.debit(account_id, amount, seq=seq, internal_to=internal_to)
        if decision == "HOLD":
            return self.reserve(account_id, amount, seq=seq, internal_to=internal_to)
        if decision == "DECLINE":
            with self._lock:
                _require_amount(amount)
                self._require_account(account_id)
                self._require_new_seq(seq)
                self._moved_seqs.add(seq)
                return self._available[account_id]
        raise ValueError(f"unknown decision {decision!r}")

    # --------------------------------------------------------------- internal

    def _require_account(self, account_id: str) -> None:
        if account_id not in self._available:
            raise UnknownAccount(account_id)

    def _require_new_seq(self, seq: int) -> None:
        if seq in self._moved_seqs:
            raise DuplicateMovement(f"seq {seq} already applied")

    def _check_out(
        self, account_id: str, amount: int, seq: int, internal_to: str | None
    ) -> None:
        """Every check runs before any change, so a failed call changes nothing."""
        _require_amount(amount)
        self._require_account(account_id)
        if internal_to is not None:
            self._require_account(internal_to)
        self._require_new_seq(seq)
        if self._available[account_id] < amount:
            raise InsufficientFunds(
                f"{account_id}: {self._available[account_id]} < {amount}"
            )

    def _open_hold(self, ref_seq: int) -> Hold | None:
        hold = self._holds.get(ref_seq)
        return hold if hold is not None and hold.status == "OPEN" else None

    def _post(
        self,
        kind: str,
        account_id: str,
        amount: int,
        delta: int,
        seq: int | None,
        ref_seq: int | None = None,
    ) -> None:
        self._available[account_id] += delta
        self._history.append(
            LedgerEntry(
                kind, account_id, amount, delta, self._available[account_id], seq, ref_seq
            )
        )
