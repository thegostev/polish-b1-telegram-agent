# Per-learner session state machine (T-07 item 2 / FYR-190)

A session opens at anchor time, tracks replies, and closes on completion or timeout. That
is the whole model. It lives in `babciobot/session/` and is the **seam the card loop plugs
into later** — which is why it contains no pedagogy at all.

## What this deliberately does not know

No cards, no Leitner boxes, no notion of a correct answer, no score, no difficulty, no
topic, no level. Plan C sequences the foundations *before* the learning approach precisely
so this layer cannot pre-empt the choice T-09 has to make. A session here is a container
with a lifecycle and a reply count; the payload stays the placeholder string
`"session start"` until the learning layer defines a real one.

If a future change to this package finds itself modelling *what* is being taught, it
belongs behind [the seam](#the-seam) or in the learning layer's own tables, not here.

## States

| State | Meaning |
| --- | --- |
| `scheduled` | The occurrence exists on the calendar; nothing delivered yet. Created at *scheduling* time, which is what makes a silent miss detectable. |
| `open` | The bot is running this occurrence and accepting replies. |
| `completed` | Closed because the work finished. |
| `timed_out` | Closed after going quiet longer than the injected reply timeout. |
| `missed` | Never opened at all: the anchor passed and nothing was delivered. |
| `cancelled` | Closed by explicit decision (learner paused, bad schedule, wrong learner). |

`completed`, `timed_out`, `missed` and `cancelled` are terminal. Nothing reopens them.

```
                    ┌──────────────────────────────► cancelled ◄────────────┐
                    │            cancel(reason)                  cancel(reason)
                    │                                                       │
  schedule()        │                                                       │
 ───────────► scheduled ──── open() ────► open ──── complete() ────► completed
                    │                      │
                    │                      └────── time_out() ────► timed_out
                    │
                    └──── mark_missed() ──► missed

  self-loops on `open`: mark_delivered()  (stamp delivered_at, once)
                        record_reply()    (reply_count += 1, last_activity_at = now)
```

## Transitions, and what triggers each

Enumerated in `LEGAL_TRANSITIONS` (`babciobot/session/state.py`). Anything not listed
raises `IllegalTransitionError` — it never silently no-ops, because a silent no-op is how
a session ends up in a state nobody chose and nobody notices for days.

| Transition | Method | Trigger |
| --- | --- | --- |
| — → `scheduled` | `schedule()` | The anchor job planner (FYR-189) or boot catch-up (FYR-191) registers an occurrence. Idempotent via `UNIQUE (learner_id, scheduled_for)`. |
| `scheduled` → `open` | `open()` | The anchor time arrived and the bot is about to deliver. |
| `scheduled` → `missed` | `mark_missed()` | `scheduled_for + missed_after` has passed and nothing was delivered. Usually via `sweep()`. |
| `scheduled` → `cancelled` | `cancel(reason)` | Explicit decision before anything went out. |
| `open` → `open` | `mark_delivered()` | The opening message reached Telegram. Stamps `delivered_at` once. |
| `open` → `open` | `record_reply()` | A learner reply arrived. Increments `reply_count`, bumps `last_activity_at`. |
| `open` → `completed` | `complete(reason)` | The seam said this reply finished the session, or an operator ended it cleanly. |
| `open` → `timed_out` | `time_out()` | Silence since `COALESCE(last_activity_at, delivered_at, opened_at)` exceeded `reply_timeout`. Usually via `sweep()`. |
| `open` → `cancelled` | `cancel(reason)` | Explicit decision mid-session. |

Absent on purpose: `timed_out → open` and `missed → open`. A learner who answers an hour
late does not resurrect yesterday's session — the next anchor occurrence is a new row.
Reopening would make `reply_count` and `closed_at` ambiguous for no gain.

### Idempotency

Re-applying a transition a session has already made returns the current row unchanged:
opening an open session, completing a completed one, marking a delivered session
delivered. A restart *will* retry, and a crash between the state write and the Telegram
send is normal rather than exceptional, so retries have to be cheap.

`record_reply()` is the exception and is **not** idempotent — two replies are two replies.
Deduplicating a Telegram update that long polling redelivered happens upstream, on the
unique index over `messages(chat_id, telegram_message_id)`.

Applying a *different* transition from a terminal state always raises. So does
`record_reply()` on a session that is not open: a reply arriving after a timeout is a real
situation the bot layer should answer, not swallow.

## Crash safety

The bot runs unattended under launchd on a Mac and will be killed mid-session. Every
transition is a committed SQLite write; there is no in-memory session object to lose. The
picture after a restart is rebuilt by **querying**, never by replaying events.

Each state-changing statement carries `AND state = ?` and the caller checks `rowcount`, so
the state test and the write are one atomic statement — two processes (the bot and a
maintenance script, or the bot and a stale launchd copy) cannot both believe they moved
the same session.

The ordering that makes a crash recoverable is: **write the state, send the message,
confirm the send.** Hence `delivered_at` separate from `opened_at` — see
[`core-schema.md`](core-schema.md#sessions).

## The clock and the timeouts are injected

`SessionMachine` takes a `Clock` and a `TimeoutPolicy`; it never calls `datetime.now()` at a
call site and never reads `config.toml`. Two reasons: the numbers are the human's to tune
in one file (T-06's "changeable in 30 seconds" rule), and injection is what lets "this
session went quiet for 45 minutes" be a test that runs in a millisecond with
`ManualClock`, with no `time.sleep` anywhere.

```python
policy = TimeoutPolicy(reply_timeout=timedelta(minutes=45), missed_after=timedelta(minutes=30))
machine = SessionMachine(SessionRepository(conn), clock=SystemClock(), policy=policy)
```

`reply_timeout` is silence allowed on an open session. `missed_after` is grace after the
anchor before a still-`scheduled` row is written off — a boot a few minutes late should not
cry wolf.

## The query surface restart catch-up reads

FYR-191 needs to answer "what is missed or half-open right now?" and act on it:

| Method | Answers |
| --- | --- |
| `half_open()` | Every session still `open` — what a crash leaves behind. |
| `undelivered()` | Open sessions whose opening message never reached Telegram. |
| `overdue_scheduled()` | `scheduled` sessions whose anchor has passed, no grace. |
| `missed_due()` | `scheduled` sessions past anchor + `missed_after`. |
| `timed_out_due()` | *Delivered* open sessions silent longer than `reply_timeout`. |
| `recent_for_learner()` / `count_in_states()` | History; the second is the shape FYR-192's weekly heartbeat wants. |
| `sweep()` | Applies every time-driven transition that is due, and reports what it did. |

`sweep()` returns a `SweepResult(missed, timed_out, to_redeliver)`. It writes off anchors
that never fired and closes sessions that went quiet, but **never closes an open session
that was never delivered** — those come back in `to_redeliver` for FYR-191 to re-send or
cancel. Closing them silently would file a bot failure as a learner failure, which is
exactly the silent-07:15 death T-07 exists to prevent. `sweep()` is safe to call
repeatedly; a second call immediately after finds nothing.

## The seam

The two questions a learning approach actually answers are pulled into one protocol,
`SessionSeam` (`babciobot/session/seam.py`):

```python
class SessionSeam(Protocol):
    async def on_open(self, session: Session) -> Delivery: ...
    async def on_reply(self, session: Session, text: str) -> ReplyOutcome: ...
```

`Delivery(text, payload)` is what to send when a session opens. `ReplyOutcome(text, close,
close_reason, payload)` is what to say back and whether this reply finished the session.
`payload` is opaque — this package never reads it.

`PlaceholderSeam` is the trivial implementation standing in until T-09: it delivers
`"session start"` and treats every reply as "noted, carry on". `SessionRunner` joins seam
to machine and is the entire loop:

```python
runner = SessionRunner(machine, PlaceholderSeam())
opened = await runner.open_session(session_id)   # state written, then seam consulted
await send(chat_id, opened.delivery.text)         # the bot layer sends; this package does not
runner.confirm_delivered(session_id)              # stamps delivered_at

handled = await runner.handle_reply(session_id, "cześć")  # counts the reply, asks the seam,
                                                          # completes the session if it says so
```

**How the card loop plugs in later:** write a class with those two methods, pass it to
`SessionRunner` instead of `PlaceholderSeam`, store whatever it needs in its own tables
keyed by `session_id`. Nothing in `babciobot/session/` changes. This is deliberately *not*
a plugin framework — no registry, no entry points, no discovery, just one constructor
argument. Seam implementations must not `UPDATE sessions` themselves; the lifecycle has one
owner, and two would be a bug factory.

The methods are `async` because a real implementation will call an LLM. The lifecycle
itself is synchronous — it is SQLite, and pretending otherwise would buy nothing.

## How the neighbouring tickets use this

**FYR-189 (JobQueue anchor jobs)** — in the daily job for a learner:

```python
session = machine.schedule(learner_id, anchor_instant_utc)
opened = await runner.open_session(session.id)
await context.bot.send_message(dm_chat_id, opened.delivery.text)
runner.confirm_delivered(session.id)
```

and in the reply handler: `await runner.handle_reply(session_id, update.message.text)`,
catching `IllegalTransitionError` to tell the learner their session already closed.

**FYR-191 (restart catch-up)** — on boot, after `init_db`:

```python
for learner_id, anchor in todays_anchors:
    machine.schedule(learner_id, anchor)      # idempotent; no duplicates on restart
result = machine.sweep()
for session in result.to_redeliver:           # opened but never sent — re-send these
    ...
for session in result.missed:                 # anchors that silently never fired — tell someone
    ...
```

**FYR-192 (weekly heartbeat)** — `machine.count_in_states([SessionState.COMPLETED,
SessionState.TIMED_OUT], since=week_ago)` for the "sessions delivered" number.
