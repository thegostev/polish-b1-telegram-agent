"""Per-learner session lifecycle — the seam the card loop plugs into later (T-07 item 2).

A session opens at anchor time, tracks replies, and closes on completion or timeout. That
is the entire model, and it is **pedagogy-agnostic on purpose**: no cards, no boxes, no
correctness, no score. Plan C sequences the foundations before the learning approach so
that this layer cannot pre-empt the choice T-09 has to make; what a session *contains*
arrives through :mod:`babciobot.session.seam` and its own tables.

Layout:

* :mod:`babciobot.session.state` — states, the enumerated legal transitions, errors.
* :mod:`babciobot.session.clock` — the injectable clock timeouts are measured against.
* :mod:`babciobot.session.repository` — SQL over ``sessions``; guarded, atomic updates.
* :mod:`babciobot.session.machine` — the transitions and the query surface restart
  catch-up (FYR-191) reads.
* :mod:`babciobot.session.seam` — the extension point, with a placeholder implementation.
* :mod:`babciobot.session.runner` — the small piece that joins the two.

See ``docs/session-state-machine.md`` for the diagram and the reasoning.
"""

from __future__ import annotations

from babciobot.session.clock import (
    Clock,
    InstantFormatError,
    ManualClock,
    SystemClock,
    normalise_instant,
    to_iso,
)
from babciobot.session.machine import (
    REASON_COMPLETED,
    REASON_MISSED,
    REASON_TIMEOUT,
    SessionMachine,
    SweepResult,
)
from babciobot.session.repository import SessionRepository
from babciobot.session.runner import HandledReply, OpenedSession, SessionRunner
from babciobot.session.seam import (
    PLACEHOLDER_TEXT,
    Delivery,
    PlaceholderSeam,
    ReplyOutcome,
    SessionSeam,
)
from babciobot.session.state import (
    LEGAL_TRANSITIONS,
    TERMINAL_STATES,
    IllegalTransitionError,
    Session,
    SessionError,
    SessionNotOpenError,
    SessionState,
    TimeoutPolicy,
    UnknownSessionError,
)

__all__ = [
    "Clock",
    "Delivery",
    "HandledReply",
    "IllegalTransitionError",
    "InstantFormatError",
    "LEGAL_TRANSITIONS",
    "ManualClock",
    "OpenedSession",
    "PLACEHOLDER_TEXT",
    "PlaceholderSeam",
    "REASON_COMPLETED",
    "REASON_MISSED",
    "REASON_TIMEOUT",
    "ReplyOutcome",
    "Session",
    "SessionError",
    "SessionMachine",
    "SessionRepository",
    "SessionRunner",
    "SessionNotOpenError",
    "SessionSeam",
    "SessionState",
    "SweepResult",
    "SystemClock",
    "TERMINAL_STATES",
    "TimeoutPolicy",
    "UnknownSessionError",
    "normalise_instant",
    "to_iso",
]
