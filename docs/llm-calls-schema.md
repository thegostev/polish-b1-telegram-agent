# `llm_calls` SQLite schema

The `llm_calls` table is intentionally narrow and pedagogy-agnostic. It records every LLM
call attempt made by `babciobot/llm/logging.py`.

**T-06 (FYR-182) folded this table into the bot's core schema** (`learners`, `sessions`,
`messages`, `llm_calls`, `config`). The canonical DDL now lives in
`babciobot/db/schema.py` as `CREATE_LLM_CALLS_SQL`; `babciobot/llm/logging.py` imports
that constant rather than keeping its own copy, so the two definitions cannot drift. The
table shape is unchanged from FYR-187 — only its home moved. `init_db()` additionally
creates two indexes on it (`ix_llm_calls_created`, `ix_llm_calls_job_status`); `LlmCallsLog`
does not, so a database created by the logger alone has the table but not the indexes.
Either creation order produces the same columns. See
[`core-schema.md`](core-schema.md) for the full picture and this page for the reasoning
behind the columns.

## DDL

```sql
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,          -- ISO8601 UTC
    job TEXT NOT NULL,                 -- "correction", "grading", ...
    model TEXT NOT NULL,
    attempt INTEGER NOT NULL,          -- 1-based; >1 means a retry fired
    status TEXT NOT NULL,              -- "ok" | "error"
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    latency_ms INTEGER,
    error TEXT,                        -- NULL on ok
    response_preview TEXT              -- first ~200 chars, for eyeballing
);
```

## Why every attempt is logged

Cost and slowness are the two things you can't see after the fact unless you recorded them.
A failed first attempt that succeeded on retry still cost tokens and latency, so each
attempt is a row — `attempt > 1` surfaces retries, `latency_ms` surfaces slow models, and the
token columns surface cost against the Ollama Cloud subscription caps (5-hour session /
7-day weekly limits per T-04).