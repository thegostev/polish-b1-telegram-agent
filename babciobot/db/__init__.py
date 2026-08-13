"""Database layer for babciobot — one place that owns the SQLite file.

Everything that touches the bot's database goes through here, so there is exactly one
definition of each table and one set of connection pragmas (foreign keys ON, WAL). The
schema itself is pedagogy-agnostic by design; see :mod:`babciobot.db.schema`.
"""

from __future__ import annotations

from babciobot.db.schema import (
    SCHEMA_VERSION,
    TABLES,
    SchemaError,
    Table,
    connect,
    init_db,
    schema_version,
    utc_now_iso,
)

__all__ = [
    "SCHEMA_VERSION",
    "TABLES",
    "SchemaError",
    "Table",
    "connect",
    "init_db",
    "schema_version",
    "utc_now_iso",
]
