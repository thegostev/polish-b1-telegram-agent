"""Canonical SQLite schema for babciobot — the pedagogy-agnostic core (T-06).

Plan C sequences the foundations before the learning approach, so this module holds
*only* the five tables that are true regardless of which approach T-09 picks:
``learners``, ``sessions``, ``messages``, ``llm_calls``, ``config``. There are
deliberately no card, deck, or Leitner tables here — adding them now would bake a
pedagogy choice into the foundation, which is exactly the mistake the sequencing exists
to prevent. The learning layer will add its own tables later, next to these, not inside
them.

The DDL lives here as data (``TABLES``) rather than as one blob of SQL so that
``init_db`` can apply tables and their indexes in dependency order, and so that
``docs/core-schema.md`` has a single source it can be checked against. ``llm_calls`` was
created first by :mod:`babciobot.llm.logging` (FYR-187); its definition now lives here and
that module imports it, because two ``CREATE TABLE IF NOT EXISTS`` statements for the same
table would silently diverge instead of failing loudly.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# Bumped only when the DDL below changes in a way an existing database cannot satisfy by
# re-running ``init_db``. Stamped into ``PRAGMA user_version``; see ``docs/core-schema.md``
# for why there is no migration runner yet.
SCHEMA_VERSION = 2


class SchemaError(Exception):
    """Raised when a database cannot be opened or initialised safely."""


@dataclass(frozen=True)
class Table:
    """One core table: its name, its ``CREATE TABLE`` statement, and its indexes.

    Order matters — ``TABLES`` is applied in sequence, so a table referenced by a foreign
    key must appear before the table that references it.
    """

    name: str
    ddl: str
    indexes: tuple[str, ...] = ()
    why: str = ""


# --- learners ---------------------------------------------------------------------
# Identity only. Anchor times (Alex 07:15, Olga 21:00) stay in config.toml per T-06's
# "changeable in 30 seconds" rule — duplicating them here would create two sources of
# truth. ``slug`` is the join key between the two. Chat ids are runtime-discovered
# (blocked on FYR-180) and therefore nullable; the shared group chat is not a learner and
# lives in the ``config`` table under ``group_chat_id``.
CREATE_LEARNERS_SQL = """
CREATE TABLE IF NOT EXISTS learners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    telegram_user_id INTEGER UNIQUE,
    dm_chat_id INTEGER UNIQUE,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# --- sessions ---------------------------------------------------------------------
# The seam T-07 builds its state machine on: one row per anchor occurrence per learner,
# created when the occurrence is scheduled and mutated as it opens and closes. Nothing
# about *content* is stored — no score, no cards, no level.
# FYR-190 added ``delivered_at`` (schema version 2): ``opened_at`` is when the bot decided
# to run the occurrence, ``delivered_at`` is when the message actually reached Telegram.
# A crash between the two is the difference between "re-send it" and "the learner ignored
# it", and one column cannot answer both.
CREATE_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    learner_id INTEGER NOT NULL REFERENCES learners(id) ON DELETE CASCADE,
    scheduled_for TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK (state IN ('scheduled', 'open', 'completed', 'timed_out', 'missed', 'cancelled')),
    opened_at TEXT,
    delivered_at TEXT,
    last_activity_at TEXT,
    closed_at TEXT,
    close_reason TEXT,
    reply_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (learner_id, scheduled_for)
);
"""

# --- messages ---------------------------------------------------------------------
# Append-only event log of everything that crossed the Telegram boundary, in or out.
CREATE_MESSAGES_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    learner_id INTEGER REFERENCES learners(id) ON DELETE SET NULL,
    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
    chat_id INTEGER NOT NULL,
    telegram_message_id INTEGER,
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    kind TEXT NOT NULL DEFAULT 'text',
    text TEXT,
    payload_json TEXT
);
"""

# --- llm_calls --------------------------------------------------------------------
# Byte-identical to the statement FYR-187 shipped in babciobot/llm/logging.py, which now
# imports this constant. Do not edit without updating docs/llm-calls-schema.md.
CREATE_LLM_CALLS_SQL = """
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    job TEXT NOT NULL,
    model TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    latency_ms INTEGER,
    error TEXT,
    response_preview TEXT
);
"""

# --- config -----------------------------------------------------------------------
# Runtime key/value state that must outlive a restart. NOT a replacement for config.toml.
CREATE_CONFIG_SQL = """
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


TABLES: tuple[Table, ...] = (
    Table(
        name="learners",
        ddl=CREATE_LEARNERS_SQL,
        indexes=(
            "CREATE INDEX IF NOT EXISTS ix_learners_active ON learners(active);",
        ),
        why=(
            "Who the bot coaches. Identity and Telegram addressing only; anchor times "
            "stay in config.toml, keyed by slug."
        ),
    ),
    Table(
        name="sessions",
        ddl=CREATE_SESSIONS_SQL,
        indexes=(
            "CREATE INDEX IF NOT EXISTS ix_sessions_state_scheduled "
            "ON sessions(state, scheduled_for);",
            "CREATE INDEX IF NOT EXISTS ix_sessions_learner_scheduled "
            "ON sessions(learner_id, scheduled_for DESC);",
        ),
        why=(
            "One row per anchor occurrence per learner. Open/close lifecycle, timeout "
            "detection, and restart catch-up (T-07) all read this table."
        ),
    ),
    Table(
        name="messages",
        ddl=CREATE_MESSAGES_SQL,
        indexes=(
            "CREATE INDEX IF NOT EXISTS ix_messages_session ON messages(session_id, id);",
            "CREATE INDEX IF NOT EXISTS ix_messages_learner_created "
            "ON messages(learner_id, created_at);",
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_telegram_id "
            "ON messages(chat_id, telegram_message_id) "
            "WHERE telegram_message_id IS NOT NULL;",
        ),
        why=(
            "Append-only event log of every Telegram message in or out. The unique index "
            "on (chat_id, telegram_message_id) makes replayed updates idempotent."
        ),
    ),
    Table(
        name="llm_calls",
        ddl=CREATE_LLM_CALLS_SQL,
        indexes=(
            "CREATE INDEX IF NOT EXISTS ix_llm_calls_created ON llm_calls(created_at);",
            "CREATE INDEX IF NOT EXISTS ix_llm_calls_job_status ON llm_calls(job, status);",
        ),
        why=(
            "Every LLM call attempt, success or failure, so cost and slowness stay "
            "visible after the fact. Owned by babciobot.llm.logging."
        ),
    ),
    Table(
        name="config",
        ddl=CREATE_CONFIG_SQL,
        indexes=(),
        why=(
            "Runtime key/value state that must survive a restart (last-seen update id, "
            "registration-watch state, group_chat_id). Not tunable knobs — those are "
            "config.toml."
        ),
    ),
)


def utc_now_iso() -> str:
    """Return the current instant as an ISO8601 UTC string.

    Every ``*_at`` column in this schema stores this format, matching the convention
    :mod:`babciobot.llm.logging` established for ``llm_calls``.
    """
    return datetime.now(timezone.utc).isoformat()


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection to the bot database with the project's pragmas applied.

    Foreign keys are OFF by default in SQLite and are per-connection, not per-database, so
    every connection must turn them on or the ``REFERENCES`` clauses above are decoration.
    WAL suits a long-running bot that occasionally gets poked by a script from another
    process.

    Args:
        path: Path to the SQLite file. ``~`` is expanded; parent directories are created.

    Returns:
        An open connection with ``row_factory`` set to :class:`sqlite3.Row`.

    Raises:
        SchemaError: if the file cannot be opened.
    """
    db_path = Path(path).expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.Error as exc:  # unreadable path, locked file, ...
        raise SchemaError(f"Cannot open database {db_path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """Return the schema version stamped in ``PRAGMA user_version`` (0 if never set)."""
    return int(conn.execute("PRAGMA user_version;").fetchone()[0])


def init_db(path: str | Path) -> Path:
    """Create the core schema if it is not already there, and stamp the version.

    Idempotent: safe to call on every boot, on an empty file, on a database this function
    already created, and on one that :class:`babciobot.llm.logging.LlmCallsLog` created
    first (``llm_calls`` is the same statement in both places).

    Args:
        path: Path to the SQLite file. Created, with parent directories, if absent.

    Returns:
        The resolved path to the database file.

    Raises:
        SchemaError: if the file cannot be opened, if it was written by a *newer* schema
            version than this code knows about (continuing would corrupt data written by
            the newer code), or if it was written by an *older* one (``CREATE TABLE IF NOT
            EXISTS`` silently ignores the changed definition, so the file would keep its
            stale columns while the code assumes the new ones).
    """
    db_path = Path(path).expanduser()
    conn = connect(db_path)
    try:
        found = schema_version(conn)
        if found > SCHEMA_VERSION:
            raise SchemaError(
                f"Database {db_path} is at schema version {found}, but this code knows "
                f"version {SCHEMA_VERSION}. Refusing to touch a newer database — update "
                f"the code instead."
            )
        # A stamped-but-older file is the hazard docs/core-schema.md names: the statements
        # below are all IF NOT EXISTS, so a changed column definition is ignored rather
        # than applied, and the mismatch surfaces days later as a baffling error. Version 0
        # is not this case — that is an unstamped file (e.g. one LlmCallsLog created first),
        # which the statements below complete correctly.
        if 0 < found < SCHEMA_VERSION:
            raise SchemaError(
                f"Database {db_path} is at schema version {found}, but this code needs "
                f"version {SCHEMA_VERSION}, and CREATE TABLE IF NOT EXISTS will not alter "
                f"the existing tables. There is no migration runner yet: delete the file "
                f"and let it be recreated, or add babciobot/db/migrations.py."
            )
        # One transaction covering the DDL *and* the version stamp, so a kill in between
        # cannot leave a fully-created database stamped version 0 — which the guard above
        # would then read as "unstamped, complete it", the one case it lets through.
        #
        # The BEGIN is explicit and deliberate. sqlite3's legacy isolation_level ('') only
        # opens an implicit transaction for DML, so a bare `with conn:` around CREATE TABLE
        # and PRAGMA opens no transaction at all and rolls nothing back — verified. Inside
        # an explicit transaction both DDL and `PRAGMA user_version` are transactional
        # (the version lives in the database header, which is written like any other page).
        # `PRAGMA journal_mode` is the one that genuinely cannot run here; connect() has
        # already set it.
        conn.execute("BEGIN IMMEDIATE;")
        try:
            for table in TABLES:
                conn.execute(table.ddl)
                for index_sql in table.indexes:
                    conn.execute(index_sql)
            # user_version cannot be parameterised; SCHEMA_VERSION is an int constant.
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.close()
    return db_path
