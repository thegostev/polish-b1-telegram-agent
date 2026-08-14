"""An injectable clock, so timeout logic is testable without waiting for wall time.

Every timestamp this package writes comes from a :class:`Clock`, never from
``datetime.now`` at the call site. Two reasons, in order of importance: a test for "this
session went quiet for 45 minutes" must not take 45 minutes (or call ``time.sleep`` at
all), and the bot's notion of "now" should be one substitutable thing when a future ticket
wants to replay a day.

The wire format is the one :func:`babciobot.db.schema.utc_now_iso` established — ISO8601
with a UTC offset — because ``sessions`` compares instants as strings.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


def to_iso(moment: datetime) -> str:
    """Render an instant in the schema's storage format.

    Args:
        moment: An instant. Naive values are assumed to already be UTC, aware values are
            converted, so a caller cannot accidentally store a local wall-clock string.

    Returns:
        ISO8601 with a ``+00:00`` offset.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


class Clock(Protocol):
    """Anything that can say what time it is in UTC."""

    def now(self) -> datetime:
        """Return the current instant as a timezone-aware UTC datetime."""


class SystemClock:
    """The real clock. The only implementation the running bot should use."""

    def now(self) -> datetime:
        """Return the current instant from the operating system, in UTC."""
        return datetime.now(timezone.utc)


class ManualClock:
    """A clock that only moves when a test tells it to.

    Lives in the package rather than in the test file because FYR-191's restart catch-up
    will need exactly the same thing, and two copies would drift.
    """

    def __init__(self, start: datetime) -> None:
        """Args:
        start: The instant the clock reads initially. Naive values are treated as UTC.
        """
        self._now = start if start.tzinfo else start.replace(tzinfo=timezone.utc)

    def now(self) -> datetime:
        """Return the instant this clock is currently parked on."""
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        """Move the clock forward and return the new instant.

        Args:
            delta: How far forward to move. Negative values are allowed; a test for
                clock skew is a legitimate use.
        """
        self._now = self._now + delta
        return self._now

    def set(self, moment: datetime) -> datetime:
        """Park the clock on an absolute instant and return it."""
        self._now = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return self._now
