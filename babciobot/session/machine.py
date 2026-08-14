"""The per-learner session state machine: the only thing allowed to move a session.

A session opens at anchor time, counts replies, and closes on completion, timeout,
cancellation, or never opens at all and is written off as missed. That is the whole
model — there is nothing here about *what* is being taught, and there must not be; see
:mod:`babciobot.session.state` for why, and :mod:`babciobot.session.seam` for where the
learning layer plugs in instead.

Three properties this module exists to guarantee:

* **Crash safety.** The bot runs unattended under launchd on a Mac and will be killed
  mid-session. Every transition is a committed SQLite write, so there is no in-memory
  state to lose, and the picture after a restart is rebuilt by :meth:`SessionMachine.sweep`
  and the query methods — a SELECT, not a replay.
* **Idempotency where a retry is likely.** Re-applying a transition a session has already
  made is a no-op returning the current row, because boot-time catch-up will retry and a
  crash between the DB write and the Telegram send is normal, not exceptional.
* **Illegal moves raise.** Anything not in
  :data:`babciobot.session.state.LEGAL_TRANSITIONS` raises
  :class:`~babciobot.session.state.IllegalTransitionError`. A silent no-op would let a
  session end up in a state nobody chose, days before anyone noticed.

Timeouts and the clock are injected (:class:`~babciobot.session.state.TimeoutPolicy`,
:class:`~babciobot.session.clock.Clock`) rather than read from ``config.toml``: those
numbers are the human's to tune in one file, and injection is what makes "45 minutes of
silence" a test that runs in a millisecond.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

from babciobot.session.clock import Clock, SystemClock, normalise_instant, to_iso
from babciobot.session.repository import SessionRepository
from babciobot.session.state import (
    IllegalTransitionError,
    Session,
    SessionNotOpenError,
    SessionState,
    TimeoutPolicy,
    UnknownSessionError,
    check_transition,
)

REASON_TIMEOUT = "no reply within the timeout"
REASON_MISSED = "anchor time passed without delivery"
REASON_COMPLETED = "session finished"


@dataclass(frozen=True)
class SweepResult:
    """What one pass of :meth:`SessionMachine.sweep` found and did.

    Attributes:
        missed: Sessions moved ``scheduled -> missed`` — the anchor came and went and
            nothing was delivered. This is the silent-07:15 failure T-07 names as the one
            that kills the habit, so FYR-191 should tell someone about these.
        timed_out: Sessions moved ``open -> timed_out`` after going quiet.
        to_redeliver: Sessions left untouched because they are ``open`` but were never
            delivered — a crash between the state write and the Telegram send. The sweep
            deliberately does **not** close these: an occurrence the learner never saw is
            a bot failure, not a learner one. FYR-191 decides whether to re-send or cancel.
    """

    missed: tuple[Session, ...] = ()
    timed_out: tuple[Session, ...] = ()
    to_redeliver: tuple[Session, ...] = ()

    @property
    def is_empty(self) -> bool:
        """Whether the sweep found nothing to do — the normal case on a healthy boot."""
        return not (self.missed or self.timed_out or self.to_redeliver)


class SessionMachine:
    """Owns the lifecycle of every session row. Stateless apart from its dependencies."""

    def __init__(
        self,
        repository: SessionRepository,
        *,
        clock: Optional[Clock] = None,
        policy: Optional[TimeoutPolicy] = None,
    ) -> None:
        """Args:
        repository: Data access over ``sessions``.
        clock: Source of "now"; defaults to the system clock. Tests pass
            :class:`~babciobot.session.clock.ManualClock`.
        policy: Timeout durations; defaults to
            :class:`~babciobot.session.state.TimeoutPolicy`'s own defaults. The bot
            should pass values it read from ``config.toml`` — this package never
            reads config itself.
        """
        self._repo = repository
        self._clock = clock or SystemClock()
        self._policy = policy or TimeoutPolicy()

    @property
    def policy(self) -> TimeoutPolicy:
        """The timeout policy in force, for callers that want to report it."""
        return self._policy

    def now_iso(self) -> str:
        """Return the machine's current instant in the schema's storage format."""
        return to_iso(self._clock.now())

    # --- creating -----------------------------------------------------------------

    def schedule(self, learner_id: int, scheduled_for: str | datetime) -> Session:
        """Register that an anchor occurrence exists, before anything is delivered.

        Called by FYR-189 when it plans the day's jobs and again by FYR-191 on boot.
        Creating the row at *scheduling* time rather than delivery time is what makes a
        silent miss detectable: a row still ``scheduled`` with a past ``scheduled_for`` is
        the evidence that nothing happened.

        Idempotent — re-scheduling the same occurrence returns the existing row untouched,
        even if it has since opened or closed.

        Args:
            learner_id: ``learners.id``.
            scheduled_for: The occurrence instant, as a ``datetime`` or an ISO8601
                string. Either way it is normalised to one canonical UTC spelling before
                it is stored — see
                :func:`~babciobot.session.clock.normalise_instant` for why storing a
                caller's spelling verbatim broke both the UNIQUE constraint and the
                ordered sweeps.

        Returns:
            The session for that occurrence.

        Raises:
            InstantFormatError: if ``scheduled_for`` is a string that is not an instant.
            sqlite3.IntegrityError: if ``learner_id`` does not exist.
        """
        when = normalise_instant(scheduled_for)
        return self._repo.insert_scheduled(learner_id, when, self.now_iso())

    # --- transitions --------------------------------------------------------------

    def open(self, session_id: int) -> Session:
        """Move ``scheduled -> open``: the bot is now running this occurrence.

        Written before the message is sent, not after, so a crash in between is visible as
        an open-but-undelivered session rather than as nothing at all. Confirm the send
        with :meth:`mark_delivered`.

        Idempotent: opening an already-open session returns it unchanged, because the
        anchor job may fire again after a restart.

        Args:
            session_id: Row to open.

        Returns:
            The session, now open.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the session is already closed.
        """
        return self._transition(session_id, SessionState.OPEN)

    def mark_delivered(self, session_id: int) -> Session:
        """Record that the opening message actually reached Telegram.

        Separate from ``opened_at`` because the two answer different questions: ``opened_at``
        is when the bot decided to run the occurrence, ``delivered_at`` is when the learner
        could first have seen it. Only the second one justifies starting a silence timer.

        Idempotent: a second call on an already-delivered session is a no-op.

        Args:
            session_id: Row to stamp.

        Returns:
            The session snapshot after stamping.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the session is not open.
        """
        if self._repo.mark_delivered(session_id, self.now_iso()):
            return self._require(session_id)
        session = self._require(session_id)
        if session.state is SessionState.OPEN:
            return session  # already stamped; a retry after a crash
        raise IllegalTransitionError(session_id, session.state, SessionState.OPEN)

    def record_reply(self, session_id: int) -> Session:
        """Count one learner reply and refresh the inactivity clock.

        Not idempotent: two replies are two replies. Deduplicating a Telegram update that
        long polling redelivered happens upstream, on ``messages(chat_id,
        telegram_message_id)``.

        The reply text is not passed in and is not stored here. What a reply *means* is the
        seam's business (:mod:`babciobot.session.seam`); what it does to the lifecycle is
        this one line.

        Args:
            session_id: Row the reply belongs to.

        Returns:
            The session with the new ``reply_count``.

        Raises:
            UnknownSessionError: if there is no such row.
            SessionNotOpenError: if the session is not open — a reply arriving after a
                timeout is a real situation, and the bot layer should decide what to tell
                the learner rather than have it swallowed here. (A subclass of
                ``IllegalTransitionError``, so existing handlers still catch it.)
        """
        if self._repo.record_reply(session_id, self.now_iso()):
            return self._require(session_id)
        session = self._require(session_id)
        raise SessionNotOpenError(session_id, session.state, "record a reply")

    def complete(self, session_id: int, reason: str = REASON_COMPLETED) -> Session:
        """Move ``open -> completed``: the work for this occurrence finished.

        What "finished" means is the seam's judgement, not this package's.

        Idempotent for an already-completed session.

        Args:
            session_id: Row to close.
            reason: Free text for ``close_reason``, for the human reading the log.

        Returns:
            The closed session.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: from any state other than ``open``.
        """
        return self._transition(session_id, SessionState.COMPLETED, reason)

    def time_out(self, session_id: int, reason: str = REASON_TIMEOUT) -> Session:
        """Move ``open -> timed_out``: the session went quiet for too long.

        Usually reached through :meth:`sweep` rather than called directly.

        Idempotent for an already-timed-out session.

        Args:
            session_id: Row to close.
            reason: Free text for ``close_reason``.

        Returns:
            The closed session.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: from any state other than ``open``.
        """
        return self._transition(session_id, SessionState.TIMED_OUT, reason)

    def mark_missed(self, session_id: int, reason: str = REASON_MISSED) -> Session:
        """Move ``scheduled -> missed``: the anchor passed and nothing was delivered.

        Idempotent for an already-missed session.

        Args:
            session_id: Row to close.
            reason: Free text for ``close_reason``.

        Returns:
            The closed session.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: from any state other than ``scheduled`` — in
                particular a session that did open cannot later be called missed.
        """
        return self._transition(session_id, SessionState.MISSED, reason)

    def cancel(self, session_id: int, reason: str) -> Session:
        """Move ``scheduled`` or ``open`` to ``cancelled`` by explicit decision.

        The escape hatch for "not today": a learner pausing, a schedule generated wrong, a
        session opened against the wrong learner. Distinct from ``missed`` because someone
        chose it, and from ``timed_out`` because no timer was involved.

        Idempotent for an already-cancelled session.

        Args:
            session_id: Row to close.
            reason: Free text for ``close_reason``. Required — an unexplained cancellation
                is unreadable a week later.

        Returns:
            The cancelled session.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the session is already closed for another reason.
        """
        return self._transition(session_id, SessionState.CANCELLED, reason)

    # --- queries: the surface restart catch-up (FYR-191) reads ---------------------

    def get(self, session_id: int) -> Optional[Session]:
        """Return one session, or ``None``. State after a restart is read, never replayed."""
        return self._repo.get(session_id)

    def find(self, learner_id: int, scheduled_for: str | datetime) -> Optional[Session]:
        """Return the session for one learner's anchor occurrence, or ``None``.

        The instant is normalised the same way :meth:`schedule` normalises it, so a lookup
        spelled ``...Z`` finds the row a ``datetime`` created.

        Raises:
            InstantFormatError: if ``scheduled_for`` is a string that is not an instant.
        """
        when = normalise_instant(scheduled_for)
        return self._repo.find(learner_id, when)

    def half_open(self) -> list[Session]:
        """Return every session still ``open`` — what a crash leaves behind."""
        return self._repo.in_state(SessionState.OPEN)

    def undelivered(self) -> list[Session]:
        """Return open sessions whose opening message never reached Telegram."""
        return self._repo.open_undelivered()

    def overdue_scheduled(self) -> list[Session]:
        """Return ``scheduled`` sessions whose anchor time has already passed.

        No grace applied — this is "should have gone out by now", which is what an anchor
        job wants to know. For "has been silent long enough to write off", see
        :meth:`missed_due`.
        """
        return self._repo.scheduled_before(self.now_iso())

    def missed_due(self) -> list[Session]:
        """Return ``scheduled`` sessions past their anchor plus ``policy.missed_after``."""
        cutoff = self._clock.now() - self._policy.missed_after
        return self._repo.scheduled_before(to_iso(cutoff))

    def timed_out_due(self) -> list[Session]:
        """Return delivered open sessions silent for longer than ``policy.reply_timeout``.

        Undelivered open sessions are excluded: their silence is the bot's fault, and
        :attr:`SweepResult.to_redeliver` is where they show up instead.
        """
        cutoff = self._clock.now() - self._policy.reply_timeout
        return [
            session
            for session in self._repo.open_quiet_since(to_iso(cutoff))
            if session.delivered_at is not None
        ]

    def recent_for_learner(self, learner_id: int, limit: int = 10) -> list[Session]:
        """Return a learner's most recent sessions, newest first."""
        return self._repo.recent_for_learner(learner_id, limit)

    def count_in_states(self, states: Sequence[SessionState], since: str | datetime) -> int:
        """Count sessions in the given states scheduled at or after ``since``.

        Raises:
            InstantFormatError: if ``since`` is a string that is not an instant. The
                comparison is lexical, so an unnormalised bound silently counts the wrong
                rows — same hazard as :meth:`schedule`.
        """
        when = normalise_instant(since)
        return self._repo.count_in_states(states, when)

    def sweep(self) -> SweepResult:
        """Apply every time-driven transition that is due right now.

        The one call FYR-191 needs at boot and FYR-189 can repeat on a timer: it writes off
        anchors that never fired, closes sessions that went quiet, and reports — without
        touching — sessions that were opened but never delivered, because closing an
        occurrence the learner never saw would hide a bot failure as a learner one.

        Safe to call repeatedly; a second call immediately after the first finds nothing,
        since each transition is guarded on the state it expects.

        Returns:
            What was changed and what needs a human decision.
        """
        missed = tuple(
            self.mark_missed(session.id)
            for session in self.missed_due()
        )
        timed_out = tuple(
            self.time_out(session.id)
            for session in self.timed_out_due()
        )
        return SweepResult(
            missed=missed,
            timed_out=timed_out,
            to_redeliver=tuple(self.undelivered()),
        )

    # --- internals ----------------------------------------------------------------

    def _require(self, session_id: int) -> Session:
        """Return a session or raise.

        Raises:
            UnknownSessionError: if there is no row with that id.
        """
        session = self._repo.get(session_id)
        if session is None:
            raise UnknownSessionError(f"no session with id {session_id}")
        return session

    def _transition(
        self, session_id: int, target: SessionState, reason: Optional[str] = None
    ) -> Session:
        """Move a session to ``target``, idempotently, or raise.

        The guarded UPDATE means the state check and the write are one atomic statement,
        so a second process cannot slip a different transition in between them. If the
        write matches nothing, the row is re-read: landing on ``target`` anyway is a
        harmless race with another retry, anything else is a genuine illegal move.

        Args:
            session_id: Row to move.
            target: Desired state.
            reason: ``close_reason`` for terminal targets.

        Returns:
            The session in its new state.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the move is not legal from the current state.
        """
        session = self._require(session_id)
        if session.state is target:
            return session  # already there: a retried anchor job or a repeated boot sweep
        check_transition(session_id, session.state, target)
        moved = self._repo.set_state(
            session_id,
            expected=session.state,
            target=target,
            now_iso=self.now_iso(),
            close_reason=reason,
        )
        if not moved:
            current = self._require(session_id)
            if current.state is target:
                return current
            raise IllegalTransitionError(session_id, current.state, target)
        return self._require(session_id)
