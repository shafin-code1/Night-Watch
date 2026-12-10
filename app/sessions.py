"""
app/sessions.py -- per-night session state and safe concurrent access.

One ``session_id`` is one independent simulated night.  This module owns:

* ``SessionState``   -- everything the bank remembers about ONE night.
* ``SessionManager`` -- create / retrieve / lock sessions.
* ``SessionStore``   -- tiny storage protocol (+ in-memory implementation) so the
                        storage can be replaced later.

It contains NO routes, NO rule compilation, NO feature maths and NO banking
rules.  Other modules call the primitives below.

LOCKING STRATEGY
----------------
1. Every ``SessionState`` owns ONE re-entrant lock (``state.lock``) and ONE
   ``threading.Condition`` built on it (``state.cond``).  All reads-modify-writes
   of a night happen while holding that lock, so two requests for the same night
   are fully serialised and two requests for different nights never touch the
   same lock.
2. The store has a short "registry" lock that only guards the ``session_id ->
   SessionState`` dictionary (a few dict operations, microseconds).  It is never
   held while a session lock is being acquired or held, so it cannot deadlock and
   is not a global bottleneck.
3. Lock order: registry lock (briefly, released) -> ONE session lock.  Never hold
   two session locks at once (nights never interact, so this is never needed).
4. The pipeline must process a whole event (duplicate check -> rules -> ledger ->
   store response) inside ONE ``with manager.locked(...)`` block.  The only place
   a thread may release the lock mid-request is ``state.cond.wait(...)`` /
   ``state.wait_for(...)`` while waiting for an earlier seq (out-of-order
   handling).  While a request waits, its event is registered as *pending*, so a
   simultaneous duplicate is recognised and cannot be processed twice.
5. Every mutator on ``SessionState`` checks that the calling thread holds the
   lock and raises ``LockNotHeld`` otherwise, so a missing ``with`` is a loud
   bug and not a silent race.

HOW main.py / sequencing.py / pipeline.py SHOULD USE IT
--------------------------------------------------------
Use ordinary ``def`` (not ``async def``) route handlers so FastAPI runs them in
its thread pool and a request may block on the session lock or condition without
freezing the event loop.  RAISE the thread-pool limit at start-up (see "Known
limitations" in the hand-over notes): waiting out-of-order requests occupy threads.

    manager = SessionManager()                       # one per process

    # --- SESSION_START (event already passed shape validation) ---------------
    with manager.locked_for_start(sid) as st:        # get-or-create + lock
        r = st.register_arrival(seq, event_fingerprint(event), event)
        if r.kind is Arrival.NEW:
            st.initialize(seq, event["config"])
            ...compile rules (pure)...
            st.install_ruleset(seq=seq, raw=rules, compiled=c)     # or record_failed_ruleset
            resp = st.commit(seq, 200, ack_body)     # 422 is committed too
        elif r.kind is Arrival.DUPLICATE_DONE: return r.response
        elif r.kind is Arrival.PAYLOAD_MISMATCH: 409 PAYLOAD_MISMATCH

    # --- any other event ------------------------------------------------------
    try:
        with manager.locked(sid) as st:              # UnknownSession -> 400 UNKNOWN_SESSION
            r = st.register_arrival(seq, fp, event)
            NEW               -> wait for st.next_seq == seq (st.cond.wait with the
                                 gap timeout; st.give_up(st.next_seq) when a missing,
                                 non-pending seq times out), then run the pipeline,
                                 st.append_history(event), st.commit(seq, status, body)
            DUPLICATE_DONE    -> return r.response (exactly the first answer)
            DUPLICATE_PENDING -> st.wait_for_response(seq, timeout) and return it
            PAYLOAD_MISMATCH  -> 409 PAYLOAD_MISMATCH
            STALE             -> 409 STALE_SEQ
    except UnknownSession: ...400

400 responses must NOT be committed (they change no state and do not take the
seq's turn).  A 422 (COMPILATION_FAILED) IS committed (it takes the turn).
If the pipeline raises, call ``st.discard_pending(seq)`` before propagating.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Set,
    Tuple,
)

__all__ = [
    "Account",
    "Arrival",
    "ArrivalResult",
    "CapacityExceeded",
    "DHAKA_TZ",
    "DEFAULT_LOCK_TIMEOUT_S",
    "Hold",
    "HoldStatus",
    "InMemorySessionStore",
    "LockNotHeld",
    "PendingEvent",
    "SessionError",
    "SessionLockTimeout",
    "SessionManager",
    "SessionState",
    "SessionStateError",
    "SessionStore",
    "StoredResponse",
    "UnknownSession",
    "dhaka_hour_key",
    "event_fingerprint",
]

# Bangladesh has no DST; the contest uses a fixed +06:00 offset everywhere.
DHAKA_TZ = timezone(timedelta(hours=6), "Asia/Dhaka")

# Per-request budget is 8 s (Problem Statement s.12); fail loudly before it.
DEFAULT_LOCK_TIMEOUT_S = 7.0

_UNSET: Any = object()


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class SessionError(Exception):
    """Base class for all errors raised by this module."""


class UnknownSession(SessionError):
    """No initialised session with that id (maps to 400 UNKNOWN_SESSION)."""


class SessionLockTimeout(SessionError):
    """The session lock could not be acquired within the timeout."""


class SessionStateError(SessionError):
    """A caller broke the state contract (a programming error, not a bad request)."""


class LockNotHeld(SessionStateError):
    """A mutator was called without holding the session lock."""


class CapacityExceeded(SessionStateError):
    """consume_capacity() called for an hour whose capacity is already used up."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def event_fingerprint(
    event: Mapping[str, Any], ignore: Tuple[str, ...] = ("received_at",)
) -> str:
    """Stable SHA-256 of an event's payload, used to tell a duplicate from a
    PAYLOAD_MISMATCH.

    ``received_at`` is excluded by default: the Problem Statement says it is
    network-delay noise that "has no order" and no rule or step uses it, so a
    re-delivery of the same event may legitimately carry another value.  Pass
    ``ignore=()`` to fingerprint the raw body instead.
    """
    cleaned = {k: v for k, v in event.items() if k not in ignore}
    blob = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def dhaka_hour_key(ts: Any) -> str:
    """Hour bucket of a timestamp on the Dhaka clock, e.g. ``'2026-12-10T23'``.

    Used as the key of the analyst-capacity counters (Problem Statement s.10.3:
    "in each hour, by the Dhaka clock, in which the held events happened").
    Accepts an ISO-8601 string with an offset or an aware ``datetime``.
    """
    if isinstance(ts, str):
        dt = datetime.fromisoformat(ts)  # ValueError on malformed input
    elif isinstance(ts, datetime):
        dt = ts
    else:
        raise TypeError(f"timestamp must be str or datetime, got {type(ts).__name__}")
    if dt.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return dt.astimezone(DHAKA_TZ).strftime("%Y-%m-%dT%H")


# --------------------------------------------------------------------------- #
# Plain data records
# --------------------------------------------------------------------------- #
@dataclass
class Account:
    """One A- account of the night.  ``balance`` is the AVAILABLE balance
    (after approved debits, reserved holds and credits).  Money arithmetic is
    owned by ledger.py; all values are integer Taka."""

    account_id: str
    customer_id: str
    opening_balance: int
    balance: int


class HoldStatus(str, Enum):
    OPEN = "OPEN"
    CAPTURED = "CAPTURED"  # analyst said LEGIT
    RELEASED = "RELEASED"  # analyst said FRAUD


@dataclass
class Hold:
    """A reserved amount awaiting an analyst (keyed by the held event's seq)."""

    seq: int
    account_id: str
    amount: int
    hour_key: str
    credit_account_id: Optional[str] = None  # INTERNAL receiver credited on LEGIT
    payee_account_id: Optional[str] = None  # counterparty.account_id for transfers
    event_type: Optional[str] = None
    status: HoldStatus = HoldStatus.OPEN


@dataclass(frozen=True)
class StoredResponse:
    """The first answer given to a seq: HTTP status + JSON body."""

    status: int
    body: Dict[str, Any]


@dataclass
class PendingEvent:
    """An event that has arrived and is waiting for its turn (or being run)."""

    seq: int
    fingerprint: str
    event: Optional[Dict[str, Any]]
    arrived_at: float  # time.monotonic() would be set by the caller if needed


class Arrival(str, Enum):
    NEW = "NEW"  # first sighting, now registered as pending
    DUPLICATE_DONE = "DUPLICATE_DONE"  # already answered -> ``response`` is set
    DUPLICATE_PENDING = "DUPLICATE_PENDING"  # same event is waiting / in flight
    PAYLOAD_MISMATCH = "PAYLOAD_MISMATCH"  # 409: same seq, different payload
    STALE = "STALE"  # 409: night moved past this seq without it


class ArrivalResult(NamedTuple):
    kind: Arrival
    response: Optional[StoredResponse] = None


# --------------------------------------------------------------------------- #
# SessionState
# --------------------------------------------------------------------------- #
class SessionState:
    """Everything the bank knows about ONE night.

    Attributes are public so pipeline / ledger / features / sequencing can read
    them while holding the lock.  Mutate only through the methods below (or,
    for ledger-owned structures, while holding ``state.lock``).
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id

        # Concurrency primitives (see module docstring).
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)

        # Lifecycle
        self.initialized = False  # True only after SESSION_START initialisation
        self.closed = False  # True after SessionManager.discard()
        self.ended = False  # callers set True after SESSION_END is processed

        # Config copied from SESSION_START
        self.config: Dict[str, Any] = {}
        self.start_seq: Optional[int] = None
        self.hold_capacity_per_hour: int = 0
        self.gap_timeout_ms: int = 1500

        # Money
        self.accounts: Dict[str, Account] = {}
        self.frozen_accounts: Set[str] = set()
        self.holds: Dict[int, Hold] = {}
        self.hold_capacity_used: Dict[str, int] = {}  # Dhaka hour key -> holds used
        self.confirmed_fraud_payees: Set[str] = set()

        # Live ruleset.  ``ruleset_compiled`` is opaque to this module.
        self.ruleset_raw: Optional[Dict[str, Any]] = None
        self.ruleset_compiled: Any = None
        self.ruleset_version: Optional[str] = None
        self.ruleset_log: List[Dict[str, Any]] = []

        # History of processed events (strictly increasing seq) + answers.
        self.history: List[Dict[str, Any]] = []
        self.responses: Dict[int, StoredResponse] = {}
        self.fingerprints: Dict[int, str] = {}  # committed seq -> payload hash

        # Sequencing state.  Invariant: ``next_seq`` is the lowest seq that has
        # neither been committed nor given up.
        self.next_seq: int = 1
        self.pending: Dict[int, PendingEvent] = {}
        self.given_up: Set[int] = set()

        # Free slot for other modules (e.g. cached feature indexes).
        self.scratch: Dict[str, Any] = {}

    # ------------------------------------------------------------------ guards
    def _require_lock(self) -> None:
        is_owned = getattr(self.lock, "_is_owned", None)  # CPython RLock
        if is_owned is not None and not is_owned():
            raise LockNotHeld(
                f"session {self.session_id!r}: lock must be held "
                "(use `with manager.locked(session_id) as state:`)"
            )

    # ------------------------------------------------------------ waiting API
    def wait_for(self, predicate: Callable[[], bool], timeout: Optional[float]) -> bool:
        """Block (releasing the lock while waiting) until ``predicate()`` is true
        or ``timeout`` seconds pass.  Returns the final predicate value.  The
        lock is held again on return.  Woken by every commit / give_up."""
        self._require_lock()
        return self.cond.wait_for(predicate, timeout)

    def wait_for_response(self, seq: int, timeout: Optional[float]) -> Optional[StoredResponse]:
        """Wait until ``seq`` has a stored response; return a copy, or None on
        timeout.  Used by simultaneous duplicates of an in-flight event."""
        self._require_lock()
        self.cond.wait_for(lambda: seq in self.responses or self.closed, timeout)
        return self.get_response(seq)

    # -------------------------------------------------------------- lifecycle
    def initialize(self, seq: int, config: Mapping[str, Any]) -> None:
        """Populate the night from SESSION_START's ``config``.

        Atomic: if the config is structurally unusable, a SessionStateError is
        raised and the state stays uninitialised.  Does NOT touch the ruleset
        (call ``install_ruleset`` / ``record_failed_ruleset``) and does NOT store
        the START response (call ``commit``).  Semantic validation of the config
        belongs to validation.py; this only builds the structures it needs.
        """
        self._require_lock()
        if self.initialized:
            raise SessionStateError(f"session {self.session_id!r} is already initialised")
        try:
            accounts = {
                a["account_id"]: Account(
                    account_id=a["account_id"],
                    customer_id=a["customer_id"],
                    opening_balance=int(a["balance"]),
                    balance=int(a["balance"]),
                )
                for a in config["accounts"]
            }
            capacity = int(config["hold_capacity_per_hour"])
            gap_ms = int(config["gap_timeout_ms"])
            cfg_copy = copy.deepcopy(dict(config))
        except (KeyError, TypeError, ValueError) as exc:
            raise SessionStateError(f"unusable SESSION_START config: {exc!r}") from exc

        self.accounts = accounts
        self.hold_capacity_per_hour = capacity
        self.gap_timeout_ms = gap_ms
        self.config = cfg_copy
        self.start_seq = seq
        self.next_seq = seq
        self.initialized = True

    # ---------------------------------------------------------------- ruleset
    def install_ruleset(self, *, seq: int, raw: Mapping[str, Any], compiled: Any) -> None:
        """A ruleset compiled successfully: it becomes the live one."""
        self._require_lock()
        self.ruleset_raw = copy.deepcopy(dict(raw))
        self.ruleset_compiled = compiled
        self.ruleset_version = self.ruleset_raw.get("version")
        self.ruleset_log.append(
            {"seq": seq, "version": self.ruleset_version, "compiled": True}
        )

    def record_failed_ruleset(self, *, seq: int, raw: Mapping[str, Any], is_start: bool) -> None:
        """A ruleset could not be compiled (422).

        * failed SESSION_START  -> the night exists with the raw ruleset stored
          (so its ``default`` stays readable) but ``ruleset_compiled`` is None.
        * failed RULES_UPDATE   -> the previous ruleset stays in force.
        """
        self._require_lock()
        version = raw.get("version") if isinstance(raw, Mapping) else None
        if is_start:
            self.ruleset_raw = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else None
            self.ruleset_compiled = None
            self.ruleset_version = version
        self.ruleset_log.append({"seq": seq, "version": version, "compiled": False})

    # -------------------------------------------- arrival / duplicate handling
    def register_arrival(
        self,
        seq: int,
        fingerprint: str,
        event: Optional[Mapping[str, Any]] = None,
        arrived_at: float = 0.0,
    ) -> ArrivalResult:
        """Atomically classify a (validated) event that just reached us.

        Must be called with the lock held, once per request.  Because the check
        and the registration happen under the same lock, two simultaneous
        deliveries of one event can never both come back NEW.
        """
        self._require_lock()
        done = self.responses.get(seq)
        if done is not None:
            if self.fingerprints[seq] == fingerprint:
                return ArrivalResult(Arrival.DUPLICATE_DONE, self.get_response(seq))
            return ArrivalResult(Arrival.PAYLOAD_MISMATCH)

        pend = self.pending.get(seq)
        if pend is not None:
            if pend.fingerprint == fingerprint:
                return ArrivalResult(Arrival.DUPLICATE_PENDING)
            return ArrivalResult(Arrival.PAYLOAD_MISMATCH)

        if seq < self.next_seq:
            # The night already moved past this seq (given up / skipped).
            return ArrivalResult(Arrival.STALE)

        self.pending[seq] = PendingEvent(
            seq=seq,
            fingerprint=fingerprint,
            event=copy.deepcopy(dict(event)) if event is not None else None,
            arrived_at=arrived_at,
        )
        return ArrivalResult(Arrival.NEW)

    def is_pending(self, seq: int) -> bool:
        self._require_lock()
        return seq in self.pending

    def discard_pending(self, seq: int) -> None:
        """Forget a pending event without answering (error path after the
        pipeline raised).  Wakes waiters so duplicates can retry."""
        self._require_lock()
        self.pending.pop(seq, None)
        self.cond.notify_all()

    def commit(
        self,
        seq: int,
        status: int,
        body: Mapping[str, Any],
        fingerprint: Optional[str] = None,
    ) -> StoredResponse:
        """Store the first answer for ``seq``, take its turn and wake waiters.

        Requires ``seq == next_seq`` (sequencing must have waited / given up the
        gaps).  Use for every answer that takes a turn: 200 responses and 422.
        NEVER for 400 or 409 answers.  Returns a copy of what was stored.
        """
        self._require_lock()
        if seq in self.responses:
            raise SessionStateError(f"seq {seq} already has a stored response")
        if seq != self.next_seq:
            raise SessionStateError(
                f"commit out of order: seq {seq}, next_seq {self.next_seq}"
            )
        fp = fingerprint
        if fp is None:
            pend = self.pending.get(seq)
            if pend is None:
                raise SessionStateError(f"seq {seq}: no fingerprint and no pending entry")
            fp = pend.fingerprint
        self.responses[seq] = StoredResponse(status, copy.deepcopy(dict(body)))
        self.fingerprints[seq] = fp
        self.pending.pop(seq, None)
        self.next_seq = seq + 1
        self.cond.notify_all()
        return self.get_response(seq)  # type: ignore[return-value]

    def give_up(self, seq: int) -> None:
        """Stop waiting for ``seq``: it will never take its turn.

        Only legal for ``seq == next_seq`` when that seq is neither committed
        nor pending (an event that is waiting its turn must be processed, not
        skipped).  A late copy arriving later is classified STALE.
        """
        self._require_lock()
        if seq != self.next_seq:
            raise SessionStateError(f"can only give up next_seq={self.next_seq}, not {seq}")
        if seq in self.pending or seq in self.responses:
            raise SessionStateError(f"seq {seq} is pending or already answered")
        self.given_up.add(seq)
        self.next_seq = seq + 1
        self.cond.notify_all()

    def get_response(self, seq: int) -> Optional[StoredResponse]:
        """Copy of the stored first answer for ``seq`` (or None)."""
        self._require_lock()
        r = self.responses.get(seq)
        if r is None:
            return None
        return StoredResponse(r.status, copy.deepcopy(r.body))

    # ---------------------------------------------------------------- history
    def append_history(self, event: Mapping[str, Any]) -> None:
        """Record a valid, non-duplicate event that was processed (whatever
        decision it got).  Seq must strictly increase."""
        self._require_lock()
        seq = event["seq"]
        if self.history and seq <= self.history[-1]["seq"]:
            raise SessionStateError(
                f"history must be in increasing seq order: {seq} after {self.history[-1]['seq']}"
            )
        self.history.append(copy.deepcopy(dict(event)))

    # ------------------------------------------------------- money-side state
    def get_account(self, account_id: str) -> Optional[Account]:
        return self.accounts.get(account_id)

    def freeze_account(self, account_id: str) -> None:
        """Freezes last for the rest of the night and cannot be undone."""
        self._require_lock()
        self.frozen_accounts.add(account_id)

    def is_frozen(self, account_id: str) -> bool:
        return account_id in self.frozen_accounts

    def add_hold(self, hold: Hold) -> None:
        self._require_lock()
        if hold.seq in self.holds:
            raise SessionStateError(f"hold for seq {hold.seq} already exists")
        self.holds[hold.seq] = hold

    def get_hold(self, seq: int) -> Optional[Hold]:
        return self.holds.get(seq)

    def mark_payee_fraud(self, payee_account_id: str) -> bool:
        """Record a FRAUD verdict on a payee. Returns True if newly recorded."""
        self._require_lock()
        new = payee_account_id not in self.confirmed_fraud_payees
        self.confirmed_fraud_payees.add(payee_account_id)
        return new

    def is_confirmed_fraud_payee(self, payee_account_id: str) -> bool:
        return payee_account_id in self.confirmed_fraud_payees

    # ------------------------------------------------------ analyst capacity
    def capacity_used(self, hour_key: str) -> int:
        return self.hold_capacity_used.get(hour_key, 0)

    def has_capacity(self, hour_key: str) -> bool:
        return self.capacity_used(hour_key) < self.hold_capacity_per_hour

    def consume_capacity(self, hour_key: str) -> None:
        """Use one analyst slot of that Dhaka hour.  Capacity never comes back
        (not even when a hold is resolved), so there is no release method."""
        self._require_lock()
        if not self.has_capacity(hour_key):
            raise CapacityExceeded(
                f"hour {hour_key}: {self.capacity_used(hour_key)}/{self.hold_capacity_per_hour} used"
            )
        self.hold_capacity_used[hour_key] = self.capacity_used(hour_key) + 1

    # ------------------------------------------------------------- debugging
    def balances(self) -> Dict[str, int]:
        """Snapshot of available balances (useful for tests / logging)."""
        return {a.account_id: a.balance for a in self.accounts.values()}


# --------------------------------------------------------------------------- #
# Storage (replaceable)
# --------------------------------------------------------------------------- #
class SessionStore(Protocol):
    """Storage interface.  An implementation MUST return the same live
    ``SessionState`` object for a given id within a process (identity map), so
    that the per-state lock actually serialises callers.  A persistent
    implementation can load/save around that identity map (e.g. write-through
    in ``SessionManager.locked`` exit) and add cross-process locking."""

    def get(self, session_id: str) -> Optional[SessionState]: ...

    def get_or_create(self, session_id: str) -> Tuple[SessionState, bool]: ...

    def remove(self, session_id: str) -> Optional[SessionState]: ...

    def ids(self) -> List[str]: ...


class InMemorySessionStore:
    """Dictionary store guarded by a short registry lock (dict ops only)."""

    def __init__(self) -> None:
        self._registry_lock = threading.Lock()
        self._sessions: Dict[str, SessionState] = {}

    def get(self, session_id: str) -> Optional[SessionState]:
        with self._registry_lock:
            return self._sessions.get(session_id)

    def get_or_create(self, session_id: str) -> Tuple[SessionState, bool]:
        with self._registry_lock:
            st = self._sessions.get(session_id)
            if st is not None:
                return st, False
            st = SessionState(session_id)
            self._sessions[session_id] = st
            return st, True

    def remove(self, session_id: str) -> Optional[SessionState]:
        with self._registry_lock:
            return self._sessions.pop(session_id, None)

    def ids(self) -> List[str]:
        with self._registry_lock:
            return list(self._sessions)


# --------------------------------------------------------------------------- #
# SessionManager
# --------------------------------------------------------------------------- #
class SessionManager:
    """Create, retrieve and lock sessions.

    ``locked`` / ``locked_for_start`` are the ONLY ways other modules should
    obtain a state they intend to change.  Different session ids never share a
    lock; the same id is fully serialised.
    """

    def __init__(
        self,
        store: Optional[SessionStore] = None,
        lock_timeout: Optional[float] = DEFAULT_LOCK_TIMEOUT_S,
    ) -> None:
        self._store: SessionStore = store if store is not None else InMemorySessionStore()
        self._lock_timeout = lock_timeout

    # ------------------------------------------------------------- retrieval
    def get(self, session_id: str) -> Optional[SessionState]:
        """The initialised session, or None.  The returned object is UNLOCKED:
        use it for read-only peeks; mutators will refuse without the lock."""
        st = self._store.get(session_id)
        if st is None or not st.initialized or st.closed:
            return None
        return st

    def exists(self, session_id: str) -> bool:
        return self.get(session_id) is not None

    def session_ids(self) -> List[str]:
        return self._store.ids()

    # --------------------------------------------------------------- locking
    def _acquire(self, state: SessionState, timeout: Any) -> None:
        t = self._lock_timeout if timeout is _UNSET else timeout
        ok = state.lock.acquire(timeout=-1 if t is None else t)
        if not ok:
            raise SessionLockTimeout(
                f"could not lock session {state.session_id!r} within {t} s"
            )

    @contextmanager
    def locked(self, session_id: str, timeout: Any = _UNSET) -> Iterator[SessionState]:
        """Lock an EXISTING, initialised session for the ``with`` block.

        Raises ``UnknownSession`` if the id never had a SESSION_START (or was
        discarded while we waited for the lock) and ``SessionLockTimeout`` if the
        lock is not obtained in time.  Re-entrant for the same thread.
        """
        state = self.get(session_id)
        if state is None:
            raise UnknownSession(session_id)
        self._acquire(state, timeout)
        try:
            if state.closed or self._store.get(session_id) is not state:
                raise UnknownSession(session_id)
            yield state
        finally:
            state.lock.release()

    @contextmanager
    def locked_for_start(
        self, session_id: str, timeout: Any = _UNSET
    ) -> Iterator[SessionState]:
        """Get-or-create the session shell for a SESSION_START and lock it.

        The yielded state has ``initialized == False`` the first time.  The shell
        is invisible to ``get`` / ``locked`` until ``state.initialize`` succeeds,
        so a failed or abandoned start never makes the session "known".  Call it
        only AFTER the START event passed shape validation (an invalid START must
        not create anything).  Two simultaneous STARTs for one id are serialised:
        the second sees ``initialized == True`` and a stored response.
        """
        for _ in range(3):  # retry if discard() raced with us
            state, _created = self._store.get_or_create(session_id)
            self._acquire(state, timeout)
            if not state.closed and self._store.get(session_id) is state:
                break
            state.lock.release()
        else:
            raise SessionStateError(f"session {session_id!r} kept being discarded")
        try:
            yield state
        finally:
            state.lock.release()

    # ---------------------------------------------------------------- cleanup
    def discard(self, session_id: str, timeout: Any = _UNSET) -> bool:
        """Remove a session (tests / future cleanup).  Waiters blocked on its
        condition are woken and see ``state.closed``.  Returns True if removed."""
        state = self._store.remove(session_id)
        if state is None:
            return False
        self._acquire(state, timeout)
        try:
            state.closed = True
            state.cond.notify_all()
        finally:
            state.lock.release()
        return True