"""SQLite ``llm_calls`` log — makes cost and slowness visible after the fact.

Every call attempt (success and failure) is recorded with model, token counts, latency,
and status, so retries and slow models show up later. The schema is intentionally narrow
and pedagogy-agnostic. T-06 folded the table into the bot's core schema, so the DDL now
lives in :mod:`babciobot.db.schema` and is imported here — two ``CREATE TABLE IF NOT
EXISTS`` statements for one table would diverge silently rather than fail loudly. See
``docs/core-schema.md`` for the canonical DDL.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from babciobot.db.schema import CREATE_LLM_CALLS_SQL, connect

PREVIEW_LEN = 200

# Kept as a module-private alias so existing call sites and tests keep working; the
# canonical text lives in babciobot.db.schema.
_CREATE_SQL = CREATE_LLM_CALLS_SQL


class LlmCallsLog:
    """Append-only log of LLM call attempts in SQLite."""

    def __init__(self, db_path: Path) -> None:
        # Through db.schema.connect, not sqlite3.connect: babciobot.db promises "one set
        # of connection pragmas (foreign keys ON, WAL)", and this class is the one path
        # that can *create* the database file. Opening it raw left foreign_keys at 0 on
        # this connection and left a file created here in `delete` journal mode until
        # some later init_db happened to flip it.
        self.db_path = Path(db_path).expanduser()
        self._conn = connect(self.db_path)
        self._conn.execute(_CREATE_SQL)
        self._conn.commit()

    def log_call(
        self,
        *,
        job: str,
        model: str,
        attempt: int,
        status: str,
        prompt_tokens: Optional[int],
        completion_tokens: Optional[int],
        total_tokens: Optional[int],
        latency_ms: Optional[int],
        error: Optional[str] = None,
        response_preview: Optional[str] = None,
    ) -> int:
        """Insert one attempt row. Returns the row id."""
        if response_preview is not None:
            response_preview = response_preview[:PREVIEW_LEN]
        created_at = datetime.now(timezone.utc).isoformat()
        cur = self._conn.execute(
            """
            INSERT INTO llm_calls
                (created_at, job, model, attempt, status,
                 prompt_tokens, completion_tokens, total_tokens,
                 latency_ms, error, response_preview)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_at, job, model, attempt, status,
                prompt_tokens, completion_tokens, total_tokens,
                latency_ms, error, response_preview,
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def recent(self, limit: int = 10) -> list[sqlite3.Row]:
        """Return the most recent rows (newest first) for inspection."""
        cur = self._conn.execute(
            "SELECT * FROM llm_calls ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return cur.fetchall()

    def count(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) FROM llm_calls")
        return int(cur.fetchone()[0])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "LlmCallsLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()