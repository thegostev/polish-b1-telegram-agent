"""The seam the card loop plugs into — and the placeholder standing in for it today.

T-07 says the payload of a session stays a placeholder ("session start") until the
learning layer defines it, and plan C only works if that stays true: FYR-190 must not
smuggle in a pedagogy choice. So the two questions a learning approach actually answers —

1. *what gets delivered when a session opens?*
2. *what happens when the learner replies?*

— are pulled out into one protocol, :class:`SessionSeam`, with a deliberately dumb
implementation, :class:`PlaceholderSeam`. The state machine drives the lifecycle and calls
the seam at those two points; it never inspects what the seam returned beyond "is there
text to send" and "should this session close now".

This is intentionally *not* a plugin framework. There is no registry, no entry points, no
discovery — the seam is one constructor argument to
:class:`babciobot.session.runner.SessionRunner`. When T-09 picks an approach, the card loop
is a class implementing these two methods, passed in at wiring time, and nothing in this
package changes.

The methods are ``async`` because the real implementation will call an LLM and Telegram;
making them sync now would force the card loop to either block the event loop or wrap
everything. The lifecycle itself stays synchronous — it is SQLite, and pretending
otherwise would buy nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from babciobot.session.state import Session

PLACEHOLDER_TEXT = "session start"
"""The literal payload T-07 specifies until the learning layer defines a real one."""


@dataclass(frozen=True)
class Delivery:
    """What the seam wants sent to the learner when a session opens.

    Attributes:
        text: The message body. Empty string means "send nothing" — a valid answer for a
            seam that delivers through some other channel.
        payload: Opaque structured extras for the caller doing the sending (keyboards,
            attachments, whatever a future approach needs). This package never reads it;
            it exists so the seam does not have to widen this dataclass to grow.
    """

    text: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReplyOutcome:
    """What the seam wants done after a learner reply.

    Attributes:
        text: Optional response to send back. ``None`` means stay quiet.
        close: Whether this reply finished the session. The runner turns ``True`` into the
            ``open -> completed`` transition; the seam never touches the database itself.
        close_reason: Free text stored in ``sessions.close_reason`` when ``close`` is set.
        payload: Opaque extras, as in :class:`Delivery`.
    """

    text: Optional[str] = None
    close: bool = False
    close_reason: Optional[str] = None
    payload: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class SessionSeam(Protocol):
    """The extension point a learning approach implements. Two methods, no state.

    Implementations must not write to ``sessions`` — the lifecycle belongs to
    :class:`babciobot.session.machine.SessionMachine`, and a seam that also moved states
    would give the same row two owners. Store whatever the approach needs in its own
    tables, keyed by ``session_id``.
    """

    async def on_open(self, session: Session) -> Delivery:
        """Produce what should be delivered for a freshly opened session.

        Args:
            session: A snapshot of the row, already in state ``open``.

        Returns:
            The message (and opaque extras) the caller should send.
        """
        ...

    async def on_reply(self, session: Session, text: str) -> ReplyOutcome:
        """React to one learner reply.

        Args:
            session: A snapshot taken *after* the reply was counted, so ``reply_count``
                includes this one.
            text: The raw reply text. Uninterpreted — grading, if it ever exists, is the
                implementation's business, not this package's.

        Returns:
            What to say back, and whether the session is finished.
        """
        ...


class PlaceholderSeam:
    """The seam T-07 asks for until the learning layer exists.

    Delivers the fixed string ``"session start"`` and treats every reply as "noted, carry
    on". It closes nothing, scores nothing, and remembers nothing — a session under this
    seam ends by timing out, being completed explicitly, or being cancelled. That is the
    correct behaviour for a foundation whose whole point is to hold the shape without
    choosing what fills it.
    """

    def __init__(self, text: str = PLACEHOLDER_TEXT) -> None:
        """Args:
        text: Override for the delivered string, so a smoke test can tell two
            placeholder seams apart.
        """
        self.text = text

    async def on_open(self, session: Session) -> Delivery:
        """Return the placeholder payload, ignoring everything about the session."""
        return Delivery(text=self.text)

    async def on_reply(self, session: Session, text: str) -> ReplyOutcome:
        """Acknowledge the reply without interpreting it and keep the session open."""
        return ReplyOutcome(text=None, close=False)
