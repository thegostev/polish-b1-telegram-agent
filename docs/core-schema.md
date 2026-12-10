# Core SQLite schema (T-06 / FYR-182)

The bot's database is created by `babciobot/db/schema.py` via `init_db(path)`. It holds
five tables and nothing else:

| Table | What it is |
| --- | --- |
| `learners` | Who the bot coaches |
| `sessions` | One row per anchor occurrence per learner |
| `messages` | Append-only event log of Telegram traffic |
| `llm_calls` | Every LLM call attempt (folded in from FYR-187) |
| `config` | Runtime key/value state that outlives a restart |

**There are deliberately no card, deck, review, or Leitner tables.** Those encode a
pedagogy choice, and plan C's sequencing puts that choice in
T-09 (decide the learning approach), after the
foundations are standing. Adding them now would smuggle the decision into the layer that
is supposed to survive it. The learning layer will add its own tables *next to* these,
referencing `learners` and `sessions` by id; nothing here has to change when it does.

`init_db` is idempotent — every statement is `CREATE ... IF NOT EXISTS`, so it is safe to
call on every boot. `connect(path)` is the only sanctioned way to open the file: it turns
on foreign keys (SQLite defaults them **off**, per connection, so `REFERENCES` is
decoration without it) and puts the journal in WAL mode, which suits a long-running bot
that a maintenance script may poke from another process.

All `*_at` columns store ISO8601 UTC strings (`datetime.now(timezone.utc).isoformat()`),
the convention `babciobot/llm/logging.py` established. `scheduled_for` in `sessions` is
also a UTC instant, not a wall-clock time — see below.

## Schema versioning: `PRAGMA user_version`, no migration runner

The version is stamped in `PRAGMA user_version` (currently `2` — FYR-190 added
`sessions.delivered_at`) and `init_db` **refuses to open a database stamped with a
different version**: higher, because continuing would corrupt what newer code wrote; lower,
because `CREATE TABLE IF NOT EXISTS` ignores the changed definition rather than applying
it, so the file would silently keep its stale columns. An *unstamped* file (version `0`,
e.g. one `LlmCallsLog` created first) is not that case and is completed normally. The fix
for a stale file is to delete it — there is no production data behind it. That is the whole
mechanism, and it is deliberately less than a migration framework:

- For this runway the database has no production data worth preserving. Two learners, and
  the app is not yet deployed. A destructive schema change is answered by deleting the
  file, not by writing a migration.
- Plain `CREATE TABLE IF NOT EXISTS` silently *ignores* a changed definition rather than
  applying it. That is the actual hazard — a developer edits a column, the table already
  exists, nothing happens, and the mismatch surfaces days later as a confusing
  `IntegrityError`. `user_version` does not fix that on its own, but it gives a cheap
  tripwire: bump `SCHEMA_VERSION` when you change the DDL, and the mismatch becomes a
  question ("this file is version 1, code wants 2") instead of a silent divergence.
- The forward guard is the part that actually earns its keep today: a stale copy of the
  bot (an old launchd job that did not get restarted) will refuse to write to a database a
  newer version created, instead of half-writing it.

When there is real history worth keeping, add `babciobot/db/migrations.py` with an ordered
list of `(from_version, sql)` steps and have `init_db` apply the ones above the stamped
version. The `SCHEMA_VERSION` constant and the guard are already the hooks for that; no
restructuring needed. Doing it now would be ceremony with no data behind it.

## `learners`

```sql
CREATE TABLE IF NOT EXISTS learners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,          -- "alex" | "olga"; the join key to config.toml
    display_name TEXT NOT NULL,
    telegram_user_id INTEGER UNIQUE,    -- NULL until registration (FYR-180)
    dm_chat_id INTEGER UNIQUE,          -- NULL until registration (FYR-180)
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,           -- ISO8601 UTC
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_learners_active ON learners(active);
```

Two rows: Alex and Olga, each with a private DM chat. **What it deliberately does not
store: anchor times.** Alex's 07:15 and Olga's 21:00 are tunable knobs, and T-06 says every
such number must be changeable in 30 seconds in `config.toml`. Keeping them in both places
would create two sources of truth that drift; `slug` is how a config entry finds its
learner row. Also absent: level, streak, progress — all pedagogy.

Chat ids are nullable because they are discovered at runtime when each learner first
messages the bot (blocked on FYR-180); **no chat id is hardcoded anywhere in this repo.**
The shared group chat is not a learner and gets no row here — it is a singleton, stored in
`config` under the key `group_chat_id`.

## `sessions`

```sql
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    learner_id INTEGER NOT NULL REFERENCES learners(id) ON DELETE CASCADE,
    scheduled_for TEXT NOT NULL,        -- ISO8601 UTC instant of the anchor occurrence
    state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK (state IN ('scheduled', 'open', 'completed', 'timed_out', 'missed', 'cancelled')),
    opened_at TEXT,                     -- NULL while state = 'scheduled'; when the bot decided to run it
    delivered_at TEXT,                  -- when the opening message actually reached Telegram (FYR-190)
    last_activity_at TEXT,              -- last learner reply; drives timeout detection
    closed_at TEXT,
    close_reason TEXT,                  -- free text for the human reading the log
    reply_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (learner_id, scheduled_for)
);
CREATE INDEX IF NOT EXISTS ix_sessions_state_scheduled ON sessions(state, scheduled_for);
CREATE INDEX IF NOT EXISTS ix_sessions_learner_scheduled ON sessions(learner_id, scheduled_for DESC);
```

This is the seam T-07 (scheduling and per-learner state) plugs its
state machine into. The row is created when the occurrence is *scheduled*, not when it is
delivered, which is what makes a miss detectable: a row still in `scheduled` with a
`scheduled_for` in the past is the silent-07:15 failure mode T-07 calls out, and
`ix_sessions_state_scheduled` is the index for that query. A row in `open` after a restart
is a half-open session to resume or close; `last_activity_at` decides which.

`delivered_at` was added by FYR-190 (schema version 2) and is the one column that splits a
question `opened_at` alone answers ambiguously. The state is written *before* the Telegram
send, so a crash in between leaves a row in `open` — but "opened and the learner never saw
anything" needs re-delivering, while "opened, delivered, and ignored" is a timeout. With one
timestamp those two look identical, and the bot would either resend messages the learner
already has or silently write off sessions that never left the machine. The timeout clock is
measured from `COALESCE(last_activity_at, delivered_at, opened_at)`.

The lifecycle over these columns — states, legal transitions, timeouts, and the extension
point the learning layer plugs into — is [`session-state-machine.md`](session-state-machine.md),
implemented in `babciobot/session/`. Nothing outside that package should `UPDATE sessions`.

`UNIQUE (learner_id, scheduled_for)` makes restart catch-up idempotent — the boot path can
re-insert the day's session unconditionally (`INSERT ... ON CONFLICT DO NOTHING`) without
producing duplicates. `scheduled_for` is stored as a UTC instant rather than a local
wall-clock string so that ordering and "is it in the past" comparisons are plain string
comparisons; the local anchor time it came from lives in `config.toml`.

**What it deliberately does not store: anything about content.** No score, no card ids, no
difficulty, no topic. A session here is a container with a lifecycle and nothing inside it.
Whatever T-09 decides sessions *contain* becomes a separate table with a `session_id`.

## `messages`

```sql
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    learner_id INTEGER REFERENCES learners(id) ON DELETE SET NULL,
    session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
    chat_id INTEGER NOT NULL,           -- DM or the shared group
    telegram_message_id INTEGER,        -- NULL for bot-internal events
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    kind TEXT NOT NULL DEFAULT 'text',  -- 'text' | 'command' | 'system' | ...
    text TEXT,
    payload_json TEXT                   -- structured extras, kept out of columns
);
CREATE INDEX IF NOT EXISTS ix_messages_session ON messages(session_id, id);
CREATE INDEX IF NOT EXISTS ix_messages_learner_created ON messages(learner_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_telegram_id
    ON messages(chat_id, telegram_message_id) WHERE telegram_message_id IS NOT NULL;
```

An append-only event log, not a mailbox: every message that crossed the Telegram boundary
in either direction, so that "what actually happened at 07:15 on Tuesday" is answerable
after the fact. Group messages are logged too, hence `chat_id` rather than only
`learner_id`, and both learner and session links are nullable — a `/status` in the group
belongs to neither.

Both foreign keys are `ON DELETE SET NULL` rather than `CASCADE`: history should outlive
the session it belonged to. The partial unique index makes replayed Telegram updates
harmless — long polling can redeliver an update after a crash, and the second insert is a
detectable conflict rather than a duplicate row.

**What it deliberately does not store: interpretation.** No correctness flag, no grade, no
extracted vocabulary. `payload_json` is an escape hatch for transport-level detail, not a
place to smuggle pedagogy in as JSON.

## `llm_calls`

Folded in from FYR-187 unchanged. See [`llm-calls-schema.md`](llm-calls-schema.md) for why
every attempt is a row.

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
CREATE INDEX IF NOT EXISTS ix_llm_calls_created ON llm_calls(created_at);
CREATE INDEX IF NOT EXISTS ix_llm_calls_job_status ON llm_calls(job, status);
```

The DDL text now lives in `babciobot/db/schema.py` as `CREATE_LLM_CALLS_SQL`, and
`babciobot/llm/logging.py` imports it. This matters more than it looks: with
`CREATE TABLE IF NOT EXISTS`, two copies of the statement that drift apart do not raise —
whichever runs first wins and the other is silently ignored, so the running code and the
schema it thinks it has quietly disagree. One string, imported, makes that impossible.
Either creation order works, and `tests/unit/test_db.py` asserts the resulting columns are
identical both ways.

The table has no `session_id` on purpose. Linking a call to a session would be useful, but
it is the learning layer's business to know which calls belong to which session, and
adding the column now would guess at its shape.

## `config`

```sql
CREATE TABLE IF NOT EXISTS config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,               -- stringly typed on purpose; callers parse
    updated_at TEXT NOT NULL
);
```

Runtime state the bot writes to itself and needs back after a restart: the last-seen
Telegram update id, registration-watch state, the discovered `group_chat_id`, the last
weekly-heartbeat timestamp.

**This is not a replacement for `config.toml`, and the two must not be confused.**
`config.toml` is the human's file — model ids, anchor times, timeouts, word counts, every
number T-06 says must be changeable in 30 seconds. It is read-only to the bot and lives in
git. This table is the bot's file — values the *bot* discovers or advances at runtime, which
a human never edits and which would be meaningless in version control. If you find yourself
wanting to tune something by writing a row here, it belongs in `config.toml` instead.
