"""The session lifecycle as data: states, the legal moves between them, and errors.

This module is the answer to "what is a session allowed to do next?", kept separate from
"how is that written to SQLite" (:mod:`babciobot.session.repository`) and "who decides to
do it" (:mod:`babciobot.session.machine`), so the rules can be read and tested without a
database.

**Pedagogy-agnostic, hard.** A session here is a container with a lifecycle and a reply
count, nothing more. There are no cards, no boxes, no notion of a correct answer, no
score, no difficulty. That is not an oversight — plan C sequences the foundations *before*
the learning approach precisely so this layer cannot smuggle the choice in, and T-09 owns
it. Whatever a session turns out to *contain* arrives later through the seam in
:mod:`babciobot.session.seam` and its own tables, not by adding a column here.

The transition table is enumerated rather than inferred, and an illegal move raises rather
than silently no-opping: on a machine that gets killed mid-session by launchd, a silent
no-op is how a session ends up in a state nobody intended and nobody notices.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Mapping, Optional


class SessionState(str, Enum):
    """The six states a session row can be in, matching the CHECK constraint in the DDL.

    ``str`` mixin so instances go straight into SQLite parameters as their text value and
    compare equal to the strings stored in the ``state`` column.
    """

    SCHEDULED = "scheduled"
    """Created when the anchor occurrence was scheduled; not yet delivered to anyone."""

    OPEN = "open"
    """The bot has decided to run this occurrence and is accepting replies for it."""

    COMPLETED = "completed"
    """Closed because the work for the occurrence finished."""

    TIMED_OUT = "timed_out"
    """Closed because it went quiet for longer than the injected reply timeout."""

    MISSED = "missed"
    """Never opened at all: its anchor time passed and nothing was delivered."""

    CANCELLED = "cancelled"
    """Closed by an explicit decision (learner paused, day scrapped, bad schedule)."""


TERMINAL_STATES: frozenset[SessionState] = frozenset(
    {
        SessionState.COMPLETED,
        SessionState.TIMED_OUT,
        SessionState.MISSED,
        SessionState.CANCELLED,
    }
)
"""States with no outgoing transitions. A row here is history; it is never reopened."""


LEGAL_TRANSITIONS: Mapping[SessionState, frozenset[SessionState]] = {
    SessionState.SCHEDULED: frozenset(
        {SessionState.OPEN, SessionState.MISSED, SessionState.CANCELLED}
    ),
    SessionState.OPEN: frozenset(
        {SessionState.COMPLETED, SessionState.TIMED_OUT, SessionState.CANCELLED}
    ),
    SessionState.COMPLETED: frozenset(),
    SessionState.TIMED_OUT: frozenset(),
    SessionState.MISSED: frozenset(),
    SessionState.CANCELLED: frozenset(),
}
"""Every legal move, enumerated. Anything not listed here raises.

Note what is absent: ``timed_out -> open`` and ``missed -> open``. A learner who answers
an hour late does not resurrect yesterday's session; the next anchor occurrence is a new
row. Reopening would make ``reply_count`` and ``closed_at`` ambiguous for no gain.
"""


class SessionError(Exception):
    """Base class for every error this package raises."""


class UnknownSessionError(SessionError):
    """Raised when a session id is not in the database."""


class IllegalTransitionError(SessionError):
    """Raised when a caller asks for a transition that :data:`LEGAL_TRANSITIONS` forbids.

    Carries both ends of the attempted move so the log line is useful without a debugger.
    """

    def __init__(self, session_id: int, current: SessionState, target: SessionState) -> None:
        self.session_id = session_id
        self.current = current
        self.target = target
        super().__init__(
            f"session {session_id}: illegal transition {current.value} -> {target.value} "
            f"(legal from {current.value}: "
            f"{sorted(s.value for s in LEGAL_TRANSITIONS[current]) or 'none, terminal'})"
        )


class SessionNotOpenError(IllegalTransitionError):
    """Raised when work that needs an open session arrives for a session that is not.

    A subclass of :class:`IllegalTransitionError` because that is what callers already
    catch and because the outcome is the same — the operation did not happen. It exists
    for the *message*: a reply landing after a timeout is not a transition anybody asked
    for, and logging it as "illegal transition timed_out -> open" sends whoever reads the
    log looking for a caller that does not exist.
    """

    def __init__(self, session_id: int, current: SessionState, what: str) -> None:
        """Args:
        session_id: The session the operation was aimed at.
        current: The state it is actually in.
        what: What was attempted, as a noun phrase (e.g. ``"record a reply"``).
        """
        self.what = what
        # Skip IllegalTransitionError.__init__: its message is the one we are replacing.
        SessionError.__init__(
            self,
            f"session {session_id}: cannot {what} — the session is {current.value}, "
            f"and only an open session accepts it. No transition was attempted."
        )
        self.session_id = session_id
        self.current = current
        self.target = SessionState.OPEN


def is_legal(current: SessionState, target: SessionState) -> bool:
    """Return whether ``current -> target`` is an enumerated legal transition."""
    return target in LEGAL_TRANSITIONS[current]


def check_transition(session_id: int, current: SessionState, target: SessionState) -> None:
    """Raise unless ``current -> target`` is legal.

    Args:
        session_id: Row id, for the error message.
        current: The state the row is in now.
        target: The state the caller wants.

    Raises:
        IllegalTransitionError: if the move is not in :data:`LEGAL_TRANSITIONS`.
    """
    if not is_legal(current, target):
        raise IllegalTransitionError(session_id, current, target)


@dataclass(frozen=True)
class Session:
    """An immutable snapshot of one ``sessions`` row.

    Immutable on purpose: the row in SQLite is the state, and a mutable object would
    invite code that changes the object and forgets the database — exactly the bug that
    kills a bot which gets SIGKILLed by launchd mid-session. Every transition returns a
    fresh snapshot read back from the database.
    """

    id: int
    learner_id: int
    scheduled_for: str
    state: SessionState
    opened_at: Optional[str]
    delivered_at: Optional[str]
    last_activity_at: Optional[str]
    closed_at: Optional[str]
    close_reason: Optional[str]
    reply_count: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Session":
        """Build a snapshot from a ``SELECT * FROM sessions`` row."""
        return cls(
            id=int(row["id"]),
            learner_id=int(row["learner_id"]),
            scheduled_for=row["scheduled_for"],
            state=SessionState(row["state"]),
            opened_at=row["opened_at"],
            delivered_at=row["delivered_at"],
            last_activity_at=row["last_activity_at"],
            closed_at=row["closed_at"],
            close_reason=row["close_reason"],
            reply_count=int(row["reply_count"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @property
    def is_terminal(self) -> bool:
        """Whether this session is closed for good."""
        return self.state in TERMINAL_STATES

    @property
    def is_undelivered(self) -> bool:
        """Whether this session is open but nothing reached the learner yet.

        True between the row flipping to ``open`` and :meth:`~babciobot.session.machine.
        SessionMachine.mark_delivered` confirming the Telegram send. After a crash in that
        window the occurrence should be re-delivered, not written off as ignored.
        """
        return self.state is SessionState.OPEN and self.delivered_at is None

    def activity_since(self) -> Optional[str]:
        """Return the timestamp the inactivity timeout is measured from.

        The most recent evidence that something happened: the last reply, else the
        delivery, else the open. ``None`` only for a session that is not open yet.
        """
        return self.last_activity_at or self.delivered_at or self.opened_at


@dataclass(frozen=True)
class TimeoutPolicy:
    """How long the state machine waits before giving up on a session.

    Injected rather than read from ``config.toml``: the config file is another lane's, the
    numbers are the human's to tune, and taking them as parameters is what lets the
    timeout tests run against a fake clock instead of wall time.

    Attributes:
        reply_timeout: Silence allowed on an open session before it is timed out, measured
            from the last reply (or the delivery, or the open, whichever is latest known).
        missed_after: Grace after ``scheduled_for`` before a still-``scheduled`` row counts
            as missed. Covers a boot that is a few minutes late without crying wolf.
    """

    reply_timeout: timedelta = timedelta(minutes=45)
    missed_after: timedelta = timedelta(minutes=30)
