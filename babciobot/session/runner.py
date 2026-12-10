"""Wires the lifecycle to the seam — the twenty lines the card loop will eventually drive.

:class:`~babciobot.session.machine.SessionMachine` knows *when* a session changes state;
:class:`~babciobot.session.seam.SessionSeam` knows *what* to say. This module is the only
place the two meet, and it is small on purpose: it holds no state, decides no pedagogy, and
does no I/O of its own.

In particular it does **not** send Telegram messages. It returns what should be sent and
lets FYR-189's job handler do the sending, for two reasons: this package stays testable
without a bot token, and the ordering that makes a crash recoverable — write the state,
send the message, confirm the send — stays visible at the call site instead of buried here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from babciobot.session.machine import SessionMachine
from babciobot.session.seam import Delivery, ReplyOutcome, SessionSeam
from babciobot.session.state import Session


@dataclass(frozen=True)
class OpenedSession:
    """The result of opening a session: the row, and what to send for it.

    Attributes:
        session: The session, now in state ``open``, not yet marked delivered.
        delivery: What the seam wants sent. Under the placeholder seam this is the fixed
            string ``"session start"``.
    """

    session: Session
    delivery: Delivery


@dataclass(frozen=True)
class HandledReply:
    """The result of processing one learner reply.

    Attributes:
        session: The session after the reply — closed already if ``outcome.close`` was set.
        outcome: What the seam decided, including any text to send back.
    """

    session: Session
    outcome: ReplyOutcome


class SessionRunner:
    """Drives one session through the seam. One instance for the whole bot is fine."""

    def __init__(self, machine: SessionMachine, seam: SessionSeam) -> None:
        """Args:
        machine: The lifecycle owner.
        seam: The learning layer's implementation, or
            :class:`~babciobot.session.seam.PlaceholderSeam` until T-09 picks one.
        """
        self._machine = machine
        self._seam = seam

    @property
    def machine(self) -> SessionMachine:
        """The underlying state machine, for callers that need the query surface."""
        return self._machine

    async def open_session(self, session_id: int) -> OpenedSession:
        """Open a session and ask the seam what to deliver for it.

        The state is written *before* the seam is consulted, so a crash inside the seam (an
        LLM call that hangs, say) leaves a visibly open, undelivered session rather than a
        silently skipped anchor. The caller sends ``delivery`` and then calls
        :meth:`confirm_delivered`.

        Args:
            session_id: A scheduled (or already open, on a retry) session.

        Returns:
            The opened session and what to send.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the session is already closed.
        """
        session = self._machine.open(session_id)
        delivery = await self._seam.on_open(session)
        return OpenedSession(session=session, delivery=delivery)

    def confirm_delivered(self, session_id: int) -> Session:
        """Record that the opening message reached Telegram. Idempotent.

        Synchronous because it is one guarded UPDATE; call it immediately after the send.
        """
        return self._machine.mark_delivered(session_id)

    async def handle_reply(self, session_id: int, text: str) -> HandledReply:
        """Count a reply, let the seam react, and close the session if the seam says so.

        Args:
            session_id: The open session the reply belongs to.
            text: Raw reply text, passed to the seam uninterpreted.

        Returns:
            The session (possibly now completed) and the seam's outcome.

        Raises:
            UnknownSessionError: if there is no such row.
            IllegalTransitionError: if the session is not open — a reply to a session that
                already timed out reaches the bot layer as an error to answer, not a
                silent write.
        """
        session = self._machine.record_reply(session_id)
        outcome = await self._seam.on_reply(session, text)
        if outcome.close:
            reason: Optional[str] = outcome.close_reason
            session = (
                self._machine.complete(session_id, reason)
                if reason
                else self._machine.complete(session_id)
            )
        return HandledReply(session=session, outcome=outcome)
