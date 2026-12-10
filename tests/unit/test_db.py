"""Tests for babciobot.db (the pedagogy-agnostic core schema).

The interesting risks are not "does CREATE TABLE work" but: does a second call to
``init_db`` stay harmless, do the foreign keys actually bite, and do ``init_db`` and
``LlmCallsLog`` still agree about ``llm_calls`` no matter which one creates the file
first — the failure ``CREATE TABLE IF NOT EXISTS`` hides by design.
"""

from __future__ import annotations

import sqlite3

import pytest

from babciobot.db import SCHEMA_VERSION, TABLES, SchemaError, connect, init_db, schema_version
from babciobot.db.schema import CREATE_LLM_CALLS_SQL, utc_now_iso
from babciobot.llm.logging import LlmCallsLog

CORE_TABLES = {"learners", "sessions", "messages", "llm_calls", "config"}
PEDAGOGY_TABLES = {"cards", "card_reviews", "decks", "reviews", "leitner_boxes"}


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row["name"] for row in rows}


def _new_learner(conn: sqlite3.Connection, slug: str = "alex") -> int:
    now = utc_now_iso()
    cur = conn.execute(
        "INSERT INTO learners (slug, display_name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (slug, slug.title(), now, now),
    )
    return int(cur.lastrowid)


# --- creation ---------------------------------------------------------------------


def test_init_db_creates_core_tables(tmp_path):
    db = tmp_path / "bot.db"
    assert init_db(db) == db
    assert db.exists()
    with connect(db) as conn:
        assert _table_names(conn) == CORE_TABLES


def test_init_db_creates_parent_directories(tmp_path):
    db = tmp_path / "nested" / "deeper" / "bot.db"
    init_db(db)
    assert db.exists()


def test_no_pedagogy_tables(tmp_path):
    """T-09 owns cards/Leitner. Their absence here is the point of the ticket."""
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        assert _table_names(conn) & PEDAGOGY_TABLES == set()


def test_indexes_created(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    expected = {
        name.split(" ON ")[0].split()[-1]
        for table in TABLES
        for name in (sql.replace("IF NOT EXISTS ", "") for sql in table.indexes)
    }
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    assert expected <= {row["name"] for row in rows}


# --- idempotency and versioning ---------------------------------------------------


def test_init_db_is_idempotent(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        conn.commit()

    init_db(db)  # second run must neither raise nor wipe anything

    with connect(db) as conn:
        assert _table_names(conn) == CORE_TABLES
        rows = conn.execute("SELECT id FROM learners").fetchall()
    assert [row["id"] for row in rows] == [learner_id]


def test_schema_version_stamped(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        assert schema_version(conn) == SCHEMA_VERSION


def test_refuses_older_schema_version(tmp_path):
    """CREATE TABLE IF NOT EXISTS ignores a changed definition — say so instead of hiding it."""
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1};")
        conn.commit()
    with pytest.raises(SchemaError, match="no migration runner"):
        init_db(db)


def test_sessions_separates_opening_from_delivery(tmp_path):
    """FYR-190's column: "we opened it" and "the learner saw it" are different facts."""
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions);")}
    assert {"opened_at", "delivered_at"} <= columns


def test_refuses_newer_schema_version(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1};")
        conn.commit()
    with pytest.raises(SchemaError, match="newer database"):
        init_db(db)


# --- foreign keys -----------------------------------------------------------------


def test_connect_enables_foreign_keys(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1


def test_session_requires_existing_learner(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sessions (learner_id, scheduled_for, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (999, now, now, now),
        )


def test_deleting_learner_cascades_to_sessions(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        conn.execute(
            "INSERT INTO sessions (learner_id, scheduled_for, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (learner_id, now, now, now),
        )
        conn.execute("DELETE FROM learners WHERE id = ?", (learner_id,))
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_message_session_link_is_set_null_on_delete(tmp_path):
    """The event log outlives the session it belonged to — history is not deleted."""
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        cur = conn.execute(
            "INSERT INTO sessions (learner_id, scheduled_for, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (learner_id, now, now, now),
        )
        session_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO messages (created_at, learner_id, session_id, chat_id, direction, text) "
            "VALUES (?, ?, ?, ?, 'in', 'czesc')",
            (now, learner_id, session_id, 4242),
        )
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        conn.commit()
        row = conn.execute("SELECT session_id, text FROM messages").fetchone()
    assert row["session_id"] is None
    assert row["text"] == "czesc"


# --- constraints that encode decisions --------------------------------------------


def test_learner_slug_is_unique(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        _new_learner(conn, "olga")
        with pytest.raises(sqlite3.IntegrityError):
            _new_learner(conn, "olga")


def test_chat_ids_may_be_unknown(tmp_path):
    """Real chat ids are blocked on FYR-180; both learners must insert without them."""
    db = tmp_path / "bot.db"
    init_db(db)
    with connect(db) as conn:
        _new_learner(conn, "alex")
        _new_learner(conn, "olga")
        conn.commit()
        rows = conn.execute("SELECT dm_chat_id FROM learners").fetchall()
    assert [row["dm_chat_id"] for row in rows] == [None, None]


def test_one_session_per_learner_per_anchor(tmp_path):
    """Restart catch-up re-inserts the day's session; the UNIQUE key makes that safe."""
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        conn.execute(
            "INSERT INTO sessions (learner_id, scheduled_for, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (learner_id, "2026-08-13T05:15:00+00:00", now, now),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO sessions (learner_id, scheduled_for, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (learner_id, "2026-08-13T05:15:00+00:00", now, now),
            )


def test_session_state_is_constrained(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO sessions (learner_id, scheduled_for, state, created_at, updated_at) "
                "VALUES (?, ?, 'graduated', ?, ?)",
                (learner_id, now, now, now),
            )


def test_half_open_sessions_are_findable(tmp_path):
    """T-07's restart catch-up query: anything still open after a crash."""
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        learner_id = _new_learner(conn)
        conn.executemany(
            "INSERT INTO sessions (learner_id, scheduled_for, state, opened_at, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (learner_id, "2026-08-12T05:15:00+00:00", "completed", now, now, now),
                (learner_id, "2026-08-13T05:15:00+00:00", "open", now, now, now),
            ],
        )
        conn.commit()
        rows = conn.execute(
            "SELECT scheduled_for FROM sessions WHERE state = 'open' ORDER BY scheduled_for"
        ).fetchall()
    assert [row["scheduled_for"] for row in rows] == ["2026-08-13T05:15:00+00:00"]


def test_telegram_message_ids_deduplicate(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        conn.execute(
            "INSERT INTO messages (created_at, chat_id, telegram_message_id, direction) "
            "VALUES (?, 7, 100, 'in')",
            (now,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO messages (created_at, chat_id, telegram_message_id, direction) "
                "VALUES (?, 7, 100, 'in')",
                (now,),
            )
        # ...but rows without a Telegram id (bot-internal events) are not deduplicated.
        conn.execute(
            "INSERT INTO messages (created_at, chat_id, direction, kind) "
            "VALUES (?, 7, 'out', 'system')",
            (now,),
        )
        conn.execute(
            "INSERT INTO messages (created_at, chat_id, direction, kind) "
            "VALUES (?, 7, 'out', 'system')",
            (now,),
        )


def test_config_is_key_value_state(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    now = utc_now_iso()
    with connect(db) as conn:
        conn.execute(
            "INSERT INTO config (key, value, updated_at) VALUES ('last_update_id', '42', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO config (key, value, updated_at) VALUES ('last_update_id', '43', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (now,),
        )
        conn.commit()
        row = conn.execute("SELECT value FROM config WHERE key = 'last_update_id'").fetchone()
    assert row["value"] == "43"


# --- the llm_calls fold-in --------------------------------------------------------


def test_llm_calls_ddl_is_shared_not_copied(tmp_path):
    from babciobot.llm import logging as llm_logging

    assert llm_logging._CREATE_SQL is CREATE_LLM_CALLS_SQL


def test_llm_calls_log_works_against_init_db_database(tmp_path):
    db = tmp_path / "bot.db"
    init_db(db)
    with LlmCallsLog(db) as log:
        log.log_call(
            job="correction", model="m", attempt=1, status="ok",
            prompt_tokens=10, completion_tokens=5, total_tokens=15,
            latency_ms=42, error=None, response_preview="ok",
        )
        assert log.count() == 1


def test_init_db_works_against_llm_calls_log_database(tmp_path):
    """Reverse order: the LLM client may create the file before the bot boots."""
    db = tmp_path / "bot.db"
    with LlmCallsLog(db) as log:
        log.log_call(
            job="grading", model="m", attempt=1, status="ok",
            prompt_tokens=None, completion_tokens=None, total_tokens=None,
            latency_ms=1, error=None, response_preview=None,
        )

    init_db(db)

    with connect(db) as conn:
        assert _table_names(conn) == CORE_TABLES
        assert conn.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] == 1


def test_llm_calls_log_uses_the_projects_connection_pragmas(tmp_path):
    """babciobot.db promises one set of pragmas; LlmCallsLog used to open the file raw,
    so foreign keys were off on that connection and a file it created stayed in `delete`
    journal mode until some later init_db happened to flip it."""
    db = tmp_path / "log_first.db"
    with LlmCallsLog(db) as log:
        assert log._conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert log._conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"

    with connect(db) as conn:  # and the file itself is in WAL before init_db ever runs
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"


def test_llm_calls_log_creates_parent_directories(tmp_path):
    """connect() must keep the mkdir LlmCallsLog used to do itself."""
    db = tmp_path / "nested" / "deeper" / "bot.db"
    LlmCallsLog(db).close()
    assert db.exists()


def test_schema_and_version_stamp_land_in_one_transaction(tmp_path, monkeypatch):
    """A kill between the DDL and the stamp used to leave a complete but v0 database —
    exactly the shape the guard in init_db reads as "unstamped, safe to complete"."""
    from babciobot.db import schema as schema_module

    db = tmp_path / "bot.db"

    class KilledAtTheStamp:
        """A connection that dies on the version stamp and nowhere else."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            if "user_version =" in sql:
                raise KeyboardInterrupt("SIGKILL between the DDL and the stamp")
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    real_connect = schema_module.connect
    monkeypatch.setattr(
        schema_module, "connect", lambda path: KilledAtTheStamp(real_connect(path))
    )
    with pytest.raises(KeyboardInterrupt):
        init_db(db)
    monkeypatch.undo()

    with connect(db) as conn:
        # Neither half landed: no half-built database claiming to be version 0.
        assert schema_version(conn) == 0
        assert _table_names(conn) == set()

    init_db(db)  # and a retry after the crash completes normally
    with connect(db) as conn:
        assert schema_version(conn) == SCHEMA_VERSION
        assert _table_names(conn) == CORE_TABLES


def test_llm_calls_columns_match_after_either_creation_order(tmp_path):
    def columns(path) -> list[tuple[str, str, int]]:
        with connect(path) as conn:
            rows = conn.execute("PRAGMA table_info(llm_calls);").fetchall()
        return [(row["name"], row["type"], row["notnull"]) for row in rows]

    core_first = tmp_path / "core_first.db"
    init_db(core_first)
    LlmCallsLog(core_first).close()

    log_first = tmp_path / "log_first.db"
    LlmCallsLog(log_first).close()
    init_db(log_first)

    assert columns(core_first) == columns(log_first)
