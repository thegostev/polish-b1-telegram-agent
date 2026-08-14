"""Data access for the ``sessions`` table — every read and write in one place.

FYR-182 (the core schema) deliberately shipped DDL only and left the data-access layer to
this ticket, so that whoever needed the queries got to shape them. This is that layer: SQL
and nothing else. It knows which rows exist and how to change them; it does not know which
changes are *allowed* (:mod:`babciobot.session.state`) or *when* to make them
(:mod:`babciobot.session.machine`).

Two properties matter more than the SQL itself:

* **Guarded updates.** Every state-changing statement carries ``AND state = ?`` and the
  caller checks ``rowcount``. The state test and the write are therefore one atomic
  statement, so two processes (the bot and a maintenance script, or the bot and a stale
  launchd copy) cannot both believe they moved the same session.
* **Reconstruction is a query.** Nothing here caches. After a SIGKILL the bot's picture of
  the world is rebuilt by selecting rows, never by replaying events into memory.
"""

from __future__ import annotations

import sqlite3
from typing import Optional, Sequence

from babciobot.session.state import Session, SessionState

_COLUMNS = (
    "id, learner_id, scheduled_for, state, opened_at, delivered_at, last_activity_at, "
    "closed_at, close_reason, reply_count, created_at, updated_at"
)


class SessionRepository:
    """CRUD over ``sessions``, returning immutable :class:`Session` snapshots.

    The connection is supplied rather than opened here so the bot keeps one connection
    (with the pragmas :func:`babciobot.db.schema.connect` sets) for its whole life, and so
    tests can hand in a temp-file database.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Args:
        conn: An open connection from :func:`babciobot.db.schema.connect`. Its
            ``row_factory`` must be :class:`sqlite3.Row`.
        """
        self._conn = conn
        self._conn.row_factory = sqlite3.Row

    # --- reads --------------------------------------------------------------------

    def get(self, session_id: int) -> Optional[Session]:
        """Return one session by id, or ``None`` if there is no such row."""
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return Session.from_row(row) if row is not None else None

    def find(self, learner_id: int, scheduled_for: str) -> Optional[Session]:
        """Return the session for one learner's anchor occurrence, or ``None``.

        Args:
            learner_id: ``learners.id``.
            scheduled_for: The occurrence instant, ISO8601 UTC.
        """
        row = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE learner_id = ? AND scheduled_for = ?",
            (learner_id, scheduled_for),
        ).fetchone()
        return Session.from_row(row) if row is not None else None

    def in_state(
        self, state: SessionState, *, learner_id: Optional[int] = None
    ) -> list[Session]:
        """Return every session in one state, oldest occurrence first.

        Args:
            state: The state to filter on.
            learner_id: Restrict to one learner; ``None`` means all learners.
        """
        sql = f"SELECT {_COLUMNS} FROM sessions WHERE state = ?"
        params: list[object] = [state.value]
        if learner_id is not None:
            sql += " AND learner_id = ?"
            params.append(learner_id)
        sql += " ORDER BY scheduled_for"
        return [Session.from_row(row) for row in self._conn.execute(sql, params).fetchall()]

    def scheduled_before(self, cutoff_iso: str) -> list[Session]:
        """Return ``scheduled`` sessions whose occurrence is at or before ``cutoff_iso``.

        These are occurrences that should have been delivered and were not — the silent
        07:15 failure mode. Uses ``ix_sessions_state_scheduled``.

        Args:
            cutoff_iso: ISO8601 UTC instant; comparison is a plain string compare, which
                is why ``scheduled_for`` is stored as an instant and not a wall-clock time.
        """
        rows = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions "
            "WHERE state = 'scheduled' AND scheduled_for <= ? ORDER BY scheduled_for",
            (cutoff_iso,),
        ).fetchall()
        return [Session.from_row(row) for row in rows]

    def open_quiet_since(self, cutoff_iso: str) -> list[Session]:
        """Return ``open`` sessions with no activity at or after ``cutoff_iso``.

        Activity is the last reply, else the delivery, else the open — the same
        ``COALESCE`` order as :meth:`Session.activity_since`.

        Args:
            cutoff_iso: ISO8601 UTC instant, typically ``now - reply_timeout``.
        """
        rows = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE state = 'open' "
            "AND COALESCE(last_activity_at, delivered_at, opened_at) <= ? "
            "ORDER BY scheduled_for",
            (cutoff_iso,),
        ).fetchall()
        return [Session.from_row(row) for row in rows]

    def open_undelivered(self) -> list[Session]:
        """Return ``open`` sessions that never reached Telegram.

        A crash between flipping the row to ``open`` and the send leaves exactly this. The
        occurrence should be re-delivered, not counted as ignored by the learner.
        """
        rows = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions "
            "WHERE state = 'open' AND delivered_at IS NULL ORDER BY scheduled_for",
        ).fetchall()
        return [Session.from_row(row) for row in rows]

    def recent_for_learner(self, learner_id: int, limit: int = 10) -> list[Session]:
        """Return a learner's most recent sessions, newest occurrence first."""
        rows = self._conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE learner_id = ? "
            "ORDER BY scheduled_for DESC LIMIT ?",
            (learner_id, limit),
        ).fetchall()
        return [Session.from_row(row) for row in rows]

    def count_in_states(self, states: Sequence[SessionState], since_iso: str) -> int:
        """Count sessions in any of ``states`` scheduled at or after ``since_iso``.

        The shape FYR-192's weekly heartbeat needs ("how many sessions were delivered this
        week"), exposed here so it does not have to write its own SQL.
        """
        if not states:
            return 0
        placeholders = ", ".join("?" for _ in states)
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM sessions WHERE scheduled_for >= ? "
            f"AND state IN ({placeholders})",
            (since_iso, *[state.value for state in states]),
        ).fetchone()
        return int(row[0])

    # --- writes -------------------------------------------------------------------

    def insert_scheduled(self, learner_id: int, scheduled_for: str, now_iso: str) -> Session:
        """Create the row for an anchor occurrence, or return the existing one.

        Idempotent by way of ``UNIQUE (learner_id, scheduled_for)`` and
        ``ON CONFLICT DO NOTHING``: boot-time catch-up can re-insert today's occurrence
        unconditionally without duplicating it or clobbering a session already in flight.

        Args:
            learner_id: ``learners.id``.
            scheduled_for: The occurrence instant, ISO8601 UTC.
            now_iso: Value for ``created_at``/``updated_at``.

        Returns:
            The stored session, freshly read back.

        Raises:
            sqlite3.IntegrityError: if ``learner_id`` does not exist.
        """
        with self._conn:
            self._conn.execute(
                "INSERT INTO sessions (learner_id, scheduled_for, state, created_at, updated_at) "
                "VALUES (?, ?, 'scheduled', ?, ?) "
                "ON CONFLICT (learner_id, scheduled_for) DO NOTHING",
                (learner_id, scheduled_for, now_iso, now_iso),
            )
        stored = self.find(learner_id, scheduled_for)
        assert stored is not None  # the insert either wrote it or found it already there
        return stored

    def set_state(
        self,
        session_id: int,
        *,
        expected: SessionState,
        target: SessionState,
        now_iso: str,
        close_reason: Optional[str] = None,
    ) -> bool:
        """Move a session between states, but only if it is still in ``expected``.

        Sets the timestamps that belong to the target state: ``opened_at`` on the way into
        ``open``, ``closed_at`` and ``close_reason`` on the way into any terminal state.

        Args:
            session_id: Row to move.
            expected: The state the caller believes the row is in.
            target: The state to move it to.
            now_iso: Timestamp for the transition.
            close_reason: Free text stored when ``target`` is terminal.

        Returns:
            ``True`` if the row moved, ``False`` if it was not in ``expected`` (or does not
            exist) — which the caller must interpret, since "already there" and "somewhere
            else entirely" mean very different things.
        """
        sets = ["state = ?", "updated_at = ?"]
        params: list[object] = [target.value, now_iso]
        if target is SessionState.OPEN:
            sets.append("opened_at = COALESCE(opened_at, ?)")
            params.append(now_iso)
        else:
            sets.append("closed_at = ?")
            params.append(now_iso)
            sets.append("close_reason = ?")
            params.append(close_reason)
        params.extend([session_id, expected.value])
        with self._conn:
            cur = self._conn.execute(
                f"UPDATE sessions SET {', '.join(sets)} WHERE id = ? AND state = ?",
                params,
            )
        return cur.rowcount == 1

    def mark_delivered(self, session_id: int, now_iso: str) -> bool:
        """Stamp ``delivered_at`` on an open session that has not been stamped yet.

        Returns:
            ``True`` if this call did the stamping, ``False`` if the session was not open
            or was already marked delivered (a retry after a crash).
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET delivered_at = ?, updated_at = ? "
                "WHERE id = ? AND state = 'open' AND delivered_at IS NULL",
                (now_iso, now_iso, session_id),
            )
        return cur.rowcount == 1

    def record_reply(self, session_id: int, now_iso: str) -> bool:
        """Increment ``reply_count`` and bump ``last_activity_at`` on an open session.

        Not idempotent, on purpose: two replies are two replies. Deduplicating a redelivered
        Telegram update is the job of the unique index on ``messages(chat_id,
        telegram_message_id)``, upstream of here.

        Returns:
            ``True`` if the session was open and the counter moved, ``False`` otherwise.
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET reply_count = reply_count + 1, "
                "last_activity_at = ?, updated_at = ? WHERE id = ? AND state = 'open'",
                (now_iso, now_iso, session_id),
            )
        return cur.rowcount == 1
