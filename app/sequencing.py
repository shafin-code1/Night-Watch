from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

DEFAULT_GAP_TIMEOUT_MS: int = 1500
# Stay safely inside the 8000 ms /decide HTTP timeout even if a single request waits.
MAX_SAFE_WAIT_SECONDS: float = 6.5


class SequenceConflictError(Exception):
    """Raised on sequence protocol conflicts (HTTP 409 errors)."""

    def __init__(self, error: str, status_code: int = 409, detail: Optional[str] = None) -> None:
        super().__init__(detail or error)
        self.error = error
        self.status_code = status_code
        self.detail = detail or error

    def to_body(self) -> Dict[str, str]:
        return {"error": self.error}


@dataclass(frozen=True)
class StoredOutcome:
    """Stores the finalized HTTP status and JSON body for a processed seq."""

    status_code: int
    body: Dict[str, Any]
    payload_fingerprint: str

    def clone_body(self) -> Dict[str, Any]:
        return copy.deepcopy(self.body)


@dataclass
class BufferedEvent:
    """Represents an out-of-order event waiting for earlier seq numbers."""

    seq: int
    payload: Dict[str, Any]
    payload_fingerprint: str
    arrived_monotonic: float


@dataclass
class SessionSequenceState:
    """Isolated ordering state for a single session_id."""

    session_id: str
    next_expected_seq: int = 1
    gap_timeout_ms: int = DEFAULT_GAP_TIMEOUT_MS
    buffer: Dict[int, BufferedEvent] = field(default_factory=dict)
    skipped_seqs: Set[int] = field(default_factory=set)
    completed: Dict[int, StoredOutcome] = field(default_factory=dict)
    condition: threading.Condition = field(init=False)

    def __post_init__(self) -> None:
        self.condition = threading.Condition(threading.RLock())


def canonical_payload_fingerprint(event: Dict[str, Any]) -> str:
    """Produce a deterministic canonical JSON representation of an event payload."""
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Sequencer:
    """Manages per-session event ordering, gap timeouts, and seq response idempotency."""

    def __init__(self, default_gap_timeout_ms: int = DEFAULT_GAP_TIMEOUT_MS) -> None:
        if default_gap_timeout_ms < 0:
            raise ValueError("default_gap_timeout_ms must be non-negative")
        self._default_gap_timeout_ms = int(default_gap_timeout_ms)
        self._global_lock = threading.Lock()
        self._sessions: Dict[str, SessionSequenceState] = {}

    def get_or_create_session(
        self,
        session_id: str,
        gap_timeout_ms: Optional[int] = None,
    ) -> SessionSequenceState:
        """Return existing session ordering state or create a new isolated session."""
        with self._global_lock:
            state = self._sessions.get(session_id)
            if state is None:
                timeout = (
                    self._default_gap_timeout_ms
                    if gap_timeout_ms is None
                    else int(gap_timeout_ms)
                )
                state = SessionSequenceState(session_id=session_id, gap_timeout_ms=timeout)
                self._sessions[session_id] = state
            elif gap_timeout_ms is not None:
                state.gap_timeout_ms = int(gap_timeout_ms)
            return state

    def configure_gap_timeout(self, session_id: str, gap_timeout_ms: int) -> None:
        """Set or update gap_timeout_ms for a session (e.g., from SESSION_START config)."""
        if gap_timeout_ms < 0:
            raise ValueError("gap_timeout_ms must be non-negative")
        state = self.get_or_create_session(session_id, gap_timeout_ms=int(gap_timeout_ms))
        with state.condition:
            state.gap_timeout_ms = int(gap_timeout_ms)
            state.condition.notify_all()

    def remove_session(self, session_id: str) -> None:
        """Remove a session's ordering state."""
        with self._global_lock:
            self._sessions.pop(session_id, None)

    def has_completed(self, session_id: str, seq: int) -> bool:
        """Return True if seq already has a stored finalized outcome."""
        state = self.get_or_create_session(session_id)
        with state.condition:
            return seq in state.completed

    def get_response(
        self,
        session_id: str,
        seq: int,
        event: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[int, Dict[str, Any]]]:
        """Retrieve a stored (status_code, body) for seq, checking payload match if given."""
        state = self.get_or_create_session(session_id)
        with state.condition:
            outcome = state.completed.get(seq)
            if outcome is None:
                return None
            if event is not None:
                fp = canonical_payload_fingerprint(event)
                if fp != outcome.payload_fingerprint:
                    raise SequenceConflictError(
                        error="PAYLOAD_MISMATCH",
                        status_code=409,
                        detail=f"Conflicting payload for already processed seq {seq}",
                    )
            return outcome.status_code, outcome.clone_body()

    def store_response(
        self,
        session_id: str,
        seq: int,
        event: Dict[str, Any],
        status_code: int,
        body: Dict[str, Any],
        advance_past_seq: bool = True,
    ) -> Tuple[int, Dict[str, Any]]:
        """Store a finalized response for seq and optionally advance next_expected_seq."""
        state = self.get_or_create_session(session_id)
        fp = canonical_payload_fingerprint(event)
        with state.condition:
            existing = state.completed.get(seq)
            if existing is not None:
                if existing.payload_fingerprint != fp:
                    raise SequenceConflictError(
                        error="PAYLOAD_MISMATCH",
                        status_code=409,
                        detail=f"Conflicting payload for already processed seq {seq}",
                    )
                return existing.status_code, existing.clone_body()

            outcome = StoredOutcome(
                status_code=status_code,
                body=copy.deepcopy(body),
                payload_fingerprint=fp,
            )
            state.completed[seq] = outcome
            state.buffer.pop(seq, None)
            state.skipped_seqs.discard(seq)
            if advance_past_seq and state.next_expected_seq <= seq:
                state.next_expected_seq = seq + 1
            state.condition.notify_all()
            return outcome.status_code, outcome.clone_body()

    def check_readiness(
        self,
        session_id: str,
        seq: int,
        event: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Inspect readiness of `seq` without mutating state:
        - "duplicate": seq already completed with identical payload
        - "ready": seq is next_expected_seq and ready to process now
        - "buffered": seq > next_expected_seq (gap ahead)
        - "stale": seq was given up or is behind next_expected_seq without completion
        Raises SequenceConflictError(PAYLOAD_MISMATCH) if seq conflicts with buffered/completed payload.
        """
        if seq < 1:
            raise ValueError("seq must be a positive integer >= 1")
        state = self.get_or_create_session(session_id)
        fp = canonical_payload_fingerprint(event) if event is not None else None

        with state.condition:
            completed = state.completed.get(seq)
            if completed is not None:
                if fp is not None and fp != completed.payload_fingerprint:
                    raise SequenceConflictError(
                        error="PAYLOAD_MISMATCH",
                        status_code=409,
                        detail=f"Conflicting payload for completed seq {seq}",
                    )
                return "duplicate"

            buffered = state.buffer.get(seq)
            if buffered is not None and fp is not None and fp != buffered.payload_fingerprint:
                raise SequenceConflictError(
                    error="PAYLOAD_MISMATCH",
                    status_code=409,
                    detail=f"Conflicting payload for buffered seq {seq}",
                )

            if seq in state.skipped_seqs or seq < state.next_expected_seq:
                return "stale"

            if seq == state.next_expected_seq:
                return "ready"

            return "buffered"

    def advance_sequence(
        self,
        session_id: str,
        target_seq: Optional[int] = None,
        mark_skipped: bool = True,
    ) -> int:
        """
        Advance `next_expected_seq` forward (either to `target_seq` if provided and higher,
        or to the next non-completed seq). Any skipped sequence numbers in
        `[old_next, new_next]` are recorded in `skipped_seqs` when `mark_skipped=True`.
        Returns the new `next_expected_seq`.
        """
        state = self.get_or_create_session(session_id)
        with state.condition:
            old_next = state.next_expected_seq
            if target_seq is not None:
                if target_seq < old_next:
                    return state.next_expected_seq
                new_next = target_seq
            else:
                candidate = old_next
                while candidate in state.completed:
                    candidate += 1
                new_next = candidate

            if mark_skipped and new_next > old_next:
                for s in range(old_next, new_next):
                    if s not in state.completed:
                        state.skipped_seqs.add(s)

            state.next_expected_seq = max(state.next_expected_seq, new_next)
            state.condition.notify_all()
            return state.next_expected_seq

    def submit_event(
        self,
        session_id: str,
        seq: int,
        event: Dict[str, Any],
        processor: Callable[[Dict[str, Any]], Tuple[int, Dict[str, Any]]],
    ) -> Tuple[int, Dict[str, Any]]:
        """
        Submit a validated event for `seq` to be processed in sequence order.

        - If `seq` was already completed with an identical payload, returns the stored (status_code, body).
        - If `seq` conflicts with a stored/buffered payload, raises SequenceConflictError(409, PAYLOAD_MISMATCH).
        - If `seq` is stale (given up or already passed without completion), raises SequenceConflictError(409, STALE_SEQ).
        - If `seq > next_expected_seq`, buffers the event and waits up to `gap_timeout_ms` (bounded
          by MAX_SAFE_WAIT_SECONDS) for earlier seqs to arrive or time out, then drains ready buffered
          events in `seq` order and processes `seq` when its turn arrives.
        """
        if seq < 1:
            raise ValueError("seq must be a positive integer >= 1")

        state = self.get_or_create_session(session_id)
        fp = canonical_payload_fingerprint(event)
        now = time.monotonic()

        with state.condition:
            # 1. Check already completed (duplicate or payload mismatch)
            completed = state.completed.get(seq)
            if completed is not None:
                if completed.payload_fingerprint != fp:
                    raise SequenceConflictError(
                        error="PAYLOAD_MISMATCH",
                        status_code=409,
                        detail=f"Conflicting payload for seq {seq}",
                    )
                return completed.status_code, completed.clone_body()

            # 2. Check already buffered (duplicate or payload mismatch)
            existing_buf = state.buffer.get(seq)
            if existing_buf is not None:
                if existing_buf.payload_fingerprint != fp:
                    raise SequenceConflictError(
                        error="PAYLOAD_MISMATCH",
                        status_code=409,
                        detail=f"Conflicting payload for buffered seq {seq}",
                    )
                existing_buf.arrived_monotonic = now
            elif seq in state.skipped_seqs or seq < state.next_expected_seq:
                raise SequenceConflictError(
                    error="STALE_SEQ",
                    status_code=409,
                    detail=f"Sequence {seq} is stale for session {session_id}",
                )
            elif seq > state.next_expected_seq:
                state.buffer[seq] = BufferedEvent(
                    seq=seq,
                    payload=copy.deepcopy(event),
                    payload_fingerprint=fp,
                    arrived_monotonic=now,
                )
                state.condition.notify_all()

            # 3. Wait until it is `seq`'s turn, `seq` becomes completed, `seq` becomes stale,
            # or the gap timeout expires.
            timeout_s = min(state.gap_timeout_ms / 1000.0, MAX_SAFE_WAIT_SECONDS)
            deadline = time.monotonic() + timeout_s

            while True:
                # Re-check completed
                completed = state.completed.get(seq)
                if completed is not None:
                    if completed.payload_fingerprint != fp:
                        raise SequenceConflictError(
                            error="PAYLOAD_MISMATCH",
                            status_code=409,
                            detail=f"Conflicting payload for seq {seq}",
                        )
                    return completed.status_code, completed.clone_body()

                # Re-check stale
                if seq in state.skipped_seqs or seq < state.next_expected_seq:
                    raise SequenceConflictError(
                        error="STALE_SEQ",
                        status_code=409,
                        detail=f"Sequence {seq} became stale while waiting",
                    )

                # Drain any earlier buffered events that are now at next_expected_seq
                # (only when there are no further gaps blocking them)
                if state.next_expected_seq in state.buffer and state.next_expected_seq < seq:
                    earliest_buf = state.buffer[state.next_expected_seq]
                    state.condition.release()
                    try:
                        buf_status, buf_body = processor(copy.deepcopy(earliest_buf.payload))
                    finally:
                        state.condition.acquire()
                    self.store_response(
                        session_id=session_id,
                        seq=earliest_buf.seq,
                        event=earliest_buf.payload,
                        status_code=buf_status,
                        body=buf_body,
                        advance_past_seq=True,
                    )
                    continue

                if seq == state.next_expected_seq:
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    # Gap timeout expired while waiting for missing seq(s) before `seq`.
                    # Give up missing seqs below `seq` and advance to `seq`.
                    for missing_s in range(state.next_expected_seq, seq):
                        if missing_s not in state.completed and missing_s not in state.buffer:
                            state.skipped_seqs.add(missing_s)
                    state.next_expected_seq = max(state.next_expected_seq, seq)
                    state.condition.notify_all()
                    break

                state.condition.wait(timeout=remaining)

            # 4. It is `seq`'s turn: process this event
            ev_to_process = (
                state.buffer[seq].payload if seq in state.buffer else event
            )
            state.condition.release()
            try:
                status_code, body = processor(copy.deepcopy(ev_to_process))
            finally:
                state.condition.acquire()

            stored_status, stored_body = self.store_response(
                session_id=session_id,
                seq=seq,
                event=ev_to_process,
                status_code=status_code,
                body=body,
                advance_past_seq=True,
            )

            # 5. Drain any immediately contiguous buffered events (seq + 1, seq + 2, ...)
            while state.next_expected_seq in state.buffer:
                next_buf = state.buffer[state.next_expected_seq]
                state.condition.release()
                try:
                    n_status, n_body = processor(copy.deepcopy(next_buf.payload))
                finally:
                    state.condition.acquire()
                self.store_response(
                    session_id=session_id,
                    seq=next_buf.seq,
                    event=next_buf.payload,
                    status_code=n_status,
                    body=n_body,
                    advance_past_seq=True,
                )

            return stored_status, stored_body

    def pending_seqs(self, session_id: str) -> List[int]:
        """Return sorted sequence numbers currently buffered for a session."""
        state = self.get_or_create_session(session_id)
        with state.condition:
            return sorted(state.buffer.keys())

    def skipped_seqs(self, session_id: str) -> List[int]:
        """Return sorted sequence numbers given up for a session."""
        state = self.get_or_create_session(session_id)
        with state.condition:
            return sorted(state.skipped_seqs)