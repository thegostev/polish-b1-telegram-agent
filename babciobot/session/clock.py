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


class InstantFormatError(ValueError):
    """Raised when a caller hands in a timestamp string that is not an instant."""


def normalise_instant(moment: str | datetime) -> str:
    """Coerce a caller-supplied instant to the schema's one storage format.

    ``sessions`` compares instants as *strings* — the ``UNIQUE (learner_id,
    scheduled_for)`` constraint and every ``scheduled_for < ?`` window are lexical. That
    only works if one instant has exactly one spelling. Passing a string straight through
    breaks both: ``2026-08-14T05:15:00+00:00``, ``2026-08-14T05:15:00Z`` and
    ``2026-08-14 05:15:00`` are the same moment but three distinct keys, so the UNIQUE
    constraint never fires and boot catch-up double-schedules the learner; and ``'Z' >
    '+'``, so a Z-spelled row exactly at a cutoff sorts *after* it and the missed-anchor
    sweep misses it for an hour.

    So every instant entering the repository goes through here first.

    Args:
        moment: A ``datetime`` (naive is read as UTC) or an ISO8601 string. ``Z``, a space
            separator and a non-UTC offset are all accepted spellings; a naive string is
            read as UTC.

    Returns:
        ISO8601 with a ``+00:00`` offset — the same output :func:`to_iso` produces.

    Raises:
        InstantFormatError: If a string cannot be parsed as an instant. Storing it
            unparsed is what caused the duplicate-row bug; refusing it is the fix.
    """
    if isinstance(moment, datetime):
        return to_iso(moment)
    text = str(moment).strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InstantFormatError(
            f"{moment!r} is not a parseable instant. Sessions store ISO8601 UTC "
            "(e.g. '2026-08-14T05:15:00+00:00'); pass a datetime or an ISO8601 string."
        ) from exc
    return to_iso(parsed)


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
