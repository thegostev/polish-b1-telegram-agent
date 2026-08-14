"""Tests for babciobot.session — the per-learner lifecycle (T-07 item 2 / FYR-190).

The risks worth testing are not "does an UPDATE work". They are: does an illegal move
raise instead of quietly doing nothing, is a retry after a crash harmless, does the timeout
fire on the clock the caller injected rather than on wall time, and — the one that matters
on a Mac under launchd — can the whole picture be rebuilt from the database after the
process is killed mid-session.

No test sleeps. Every timeout is exercised by moving a :class:`ManualClock`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from babciobot.db import connect, init_db
from babciobot.session import (
    LEGAL_TRANSITIONS,
    TERMINAL_STATES,
    Delivery,
    IllegalTransitionError,
    InstantFormatError,
    ManualClock,
    PLACEHOLDER_TEXT,
    PlaceholderSeam,
    ReplyOutcome,
    Session,
    SessionMachine,
    SessionNotOpenError,
    SessionRepository,
    SessionRunner,
    SessionSeam,
    SessionState,
    TimeoutPolicy,
    UnknownSessionError,
    to_iso,
)

ANCHOR = datetime(2026, 8, 14, 5, 15, tzinfo=timezone.utc)  # Alex's 07:15 local, in UTC
POLICY = TimeoutPolicy(reply_timeout=timedelta(minutes=45), missed_after=timedelta(minutes=30))


@pytest.fixture
def conn(tmp_path):
    """A connection to a freshly initialised database with one learner (id 1)."""
    db = tmp_path / "bot.db"
    init_db(db)
    connection = connect(db)
    now = to_iso(ANCHOR)
    connection.execute(
        "INSERT INTO learners (slug, display_name, created_at, updated_at) "
        "VALUES ('alex', 'Alex', ?, ?)",
        (now, now),
    )
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def clock() -> ManualClock:
    """A clock parked on Alex's anchor instant."""
    return ManualClock(ANCHOR)


@pytest.fixture
def machine(conn, clock) -> SessionMachine:
    """A machine wired to the temp database, the fake clock, and explicit timeouts."""
    return SessionMachine(SessionRepository(conn), clock=clock, policy=POLICY)


def _scheduled(machine: SessionMachine, offset: timedelta = timedelta()) -> Session:
    """Schedule one occurrence for learner 1, optionally shifted from the anchor."""
    return machine.schedule(1, ANCHOR + offset)


def _opened(machine: SessionMachine, offset: timedelta = timedelta()) -> Session:
    """Schedule, open and mark delivered — a session in flight."""
    session = _scheduled(machine, offset)
    machine.open(session.id)
    return machine.mark_delivered(session.id)


# --- the transition table itself ---------------------------------------------------


def test_every_state_has_an_entry_in_the_transition_table():
    assert set(LEGAL_TRANSITIONS) == set(SessionState)


def test_terminal_states_have_no_outgoing_transitions():
    for state in TERMINAL_STATES:
        assert LEGAL_TRANSITIONS[state] == frozenset()


def test_closed_sessions_are_never_reopened():
    """A late reply does not resurrect yesterday; the next anchor is a new row."""
    for state in TERMINAL_STATES:
        assert SessionState.OPEN not in LEGAL_TRANSITIONS[state]


# --- scheduling --------------------------------------------------------------------


def test_schedule_creates_a_scheduled_session(machine):
    session = _scheduled(machine)
    assert session.state is SessionState.SCHEDULED
    assert session.scheduled_for == to_iso(ANCHOR)
    assert session.opened_at is None
    assert session.delivered_at is None
    assert session.reply_count == 0


def test_schedule_accepts_an_iso_string_as_well_as_a_datetime(machine):
    from_string = machine.schedule(1, to_iso(ANCHOR))
    assert from_string.id == _scheduled(machine).id


def test_schedule_normalises_a_naive_datetime_to_utc(machine):
    session = machine.schedule(1, ANCHOR.replace(tzinfo=None))
    assert session.scheduled_for == to_iso(ANCHOR)


def test_schedule_is_idempotent(machine):
    """Boot catch-up re-schedules the day unconditionally; that must not duplicate."""
    first = _scheduled(machine)
    second = _scheduled(machine)
    assert first == second


def test_rescheduling_does_not_clobber_a_session_in_flight(machine):
    """The restart path re-schedules before it sweeps; an open session must survive it."""
    opened = _opened(machine)
    again = _scheduled(machine)
    assert again.id == opened.id
    assert again.state is SessionState.OPEN
    assert again.delivered_at == opened.delivered_at


def test_schedule_rejects_an_unknown_learner(machine):
    with pytest.raises(sqlite3.IntegrityError):
        machine.schedule(999, ANCHOR)


# --- one instant, one row: the string-spelling trap ---------------------------------


SPELLINGS = [
    "2026-08-14T05:15:00+00:00",  # what to_iso emits
    "2026-08-14T05:15:00Z",  # what most other tools emit
    "2026-08-14 05:15:00",  # what SQLite's own datetime() emits
    "2026-08-14T07:15:00+02:00",  # Alex's local wall clock, same instant
]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_spelling_of_the_anchor_is_stored_canonically(machine, spelling):
    assert machine.schedule(1, spelling).scheduled_for == to_iso(ANCHOR)


def test_three_spellings_of_one_instant_collapse_to_one_row(machine, conn):
    """UNIQUE (learner_id, scheduled_for) is a *string* comparison: unless every caller
    spells the instant identically, ON CONFLICT never fires and boot catch-up schedules
    the learner two or three times over."""
    ids = {machine.schedule(1, spelling).id for spelling in SPELLINGS}
    assert len(ids) == 1
    rows = conn.execute("SELECT COUNT(*) FROM sessions WHERE learner_id = 1").fetchone()[0]
    assert rows == 1


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_find_locates_the_row_whatever_the_spelling(machine, spelling):
    created = machine.schedule(1, ANCHOR)
    assert machine.find(1, spelling) == created


def test_a_z_spelled_row_at_the_cutoff_is_still_found_by_the_sweep(machine, clock):
    """'Z' > '+' in a string compare, so a Z-spelled row exactly at the cutoff used to
    sort *after* it and stay invisible to scheduled_before for a whole hour."""
    session = machine.schedule(1, "2026-08-14T05:15:00Z")
    clock.set(ANCHOR + timedelta(minutes=30))  # cutoff == the anchor exactly
    assert [s.id for s in machine.missed_due()] == [session.id]
    assert machine.sweep().missed[0].id == session.id


@pytest.mark.parametrize("junk", ["", "tomorrow", "07:15", "2026-13-40T99:99:99+00:00"])
def test_an_unparseable_instant_is_refused_not_stored(machine, conn, junk):
    with pytest.raises(InstantFormatError, match="not a parseable instant"):
        machine.schedule(1, junk)
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


# --- legal transitions -------------------------------------------------------------


def test_scheduled_to_open(machine, clock):
    session = _scheduled(machine)
    clock.advance(timedelta(seconds=3))
    opened = machine.open(session.id)
    assert opened.state is SessionState.OPEN
    assert opened.opened_at == to_iso(ANCHOR + timedelta(seconds=3))
    assert opened.delivered_at is None  # not sent yet — that is a separate confirmation


def test_open_to_completed(machine):
    session = _opened(machine)
    closed = machine.complete(session.id, "learner finished")
    assert closed.state is SessionState.COMPLETED
    assert closed.close_reason == "learner finished"
    assert closed.closed_at is not None


def test_open_to_timed_out(machine):
    session = _opened(machine)
    closed = machine.time_out(session.id)
    assert closed.state is SessionState.TIMED_OUT
    assert closed.closed_at is not None


def test_scheduled_to_missed(machine):
    session = _scheduled(machine)
    closed = machine.mark_missed(session.id)
    assert closed.state is SessionState.MISSED
    assert closed.opened_at is None  # it never opened; that is the whole point


def test_scheduled_to_cancelled(machine):
    session = _scheduled(machine)
    assert machine.cancel(session.id, "learner away").state is SessionState.CANCELLED


def test_open_to_cancelled(machine):
    session = _opened(machine)
    closed = machine.cancel(session.id, "wrong learner")
    assert closed.state is SessionState.CANCELLED
    assert closed.close_reason == "wrong learner"


def test_delivery_is_stamped_separately_from_opening(machine, clock):
    session = _scheduled(machine)
    machine.open(session.id)
    clock.advance(timedelta(seconds=2))
    delivered = machine.mark_delivered(session.id)
    assert delivered.opened_at == to_iso(ANCHOR)
    assert delivered.delivered_at == to_iso(ANCHOR + timedelta(seconds=2))
    assert not delivered.is_undelivered


# --- illegal transitions all raise -------------------------------------------------


@pytest.mark.parametrize("closer", ["complete", "time_out"])
def test_cannot_complete_or_time_out_a_session_that_never_opened(machine, closer):
    """A scheduled session has no work to finish and no silence to punish."""
    session = _scheduled(machine)
    with pytest.raises(IllegalTransitionError) as exc:
        getattr(machine, closer)(session.id)
    assert exc.value.current is SessionState.SCHEDULED


def test_cannot_open_a_missed_session(machine):
    session = _scheduled(machine)
    machine.mark_missed(session.id)
    with pytest.raises(IllegalTransitionError) as exc:
        machine.open(session.id)
    assert exc.value.current is SessionState.MISSED
    assert exc.value.target is SessionState.OPEN


def test_cannot_open_a_timed_out_session(machine):
    session = _opened(machine)
    machine.time_out(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.open(session.id)


def test_cannot_miss_a_session_that_already_opened(machine):
    session = _opened(machine)
    with pytest.raises(IllegalTransitionError):
        machine.mark_missed(session.id)


def test_cannot_complete_a_timed_out_session(machine):
    session = _opened(machine)
    machine.time_out(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.complete(session.id)


def test_cannot_time_out_a_completed_session(machine):
    session = _opened(machine)
    machine.complete(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.time_out(session.id)


def test_cannot_cancel_a_closed_session(machine):
    session = _opened(machine)
    machine.complete(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.cancel(session.id, "too late")


def test_cannot_mark_a_scheduled_session_delivered(machine):
    session = _scheduled(machine)
    with pytest.raises(IllegalTransitionError):
        machine.mark_delivered(session.id)


def test_illegal_transition_message_names_both_ends(machine):
    session = _scheduled(machine)
    machine.mark_missed(session.id)
    with pytest.raises(IllegalTransitionError, match="missed -> open"):
        machine.open(session.id)


def test_unknown_session_raises_rather_than_returning_none(machine):
    for call in (
        lambda: machine.open(4242),
        lambda: machine.complete(4242),
        lambda: machine.record_reply(4242),
        lambda: machine.mark_delivered(4242),
        lambda: machine.cancel(4242, "x"),
    ):
        with pytest.raises(UnknownSessionError):
            call()


def test_illegal_transitions_change_nothing(machine):
    """A rejected move must not half-write the row."""
    session = _opened(machine)
    machine.complete(session.id, "done")
    before = machine.get(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.time_out(session.id)
    assert machine.get(session.id) == before


# --- idempotency under retry -------------------------------------------------------


def test_opening_an_open_session_is_a_no_op(machine, clock):
    """The anchor job may fire twice after a restart."""
    session = _scheduled(machine)
    first = machine.open(session.id)
    clock.advance(timedelta(minutes=5))
    second = machine.open(session.id)
    assert second == first  # including opened_at: the first open is the real one


def test_marking_delivered_twice_is_a_no_op(machine, clock):
    session = _opened(machine)
    clock.advance(timedelta(minutes=5))
    assert machine.mark_delivered(session.id) == session


def test_closing_a_closed_session_is_a_no_op(machine, clock):
    closers = (
        (lambda sid: machine.complete(sid), SessionState.COMPLETED),
        (lambda sid: machine.time_out(sid), SessionState.TIMED_OUT),
        (lambda sid: machine.cancel(sid, "stop"), SessionState.CANCELLED),
    )
    for day, (close, state) in enumerate(closers, start=1):
        session = _opened(machine, offset=timedelta(days=day))
        first = close(session.id)
        clock.advance(timedelta(minutes=1))
        assert close(session.id) == first
        assert first.state is state


def test_missing_a_missed_session_is_a_no_op(machine, clock):
    session = _scheduled(machine)
    first = machine.mark_missed(session.id)
    clock.advance(timedelta(hours=1))
    assert machine.mark_missed(session.id) == first


def test_sweep_is_idempotent(machine, clock):
    """Boot catch-up may run twice — a wedged launchd job, a manual restart."""
    _scheduled(machine)
    _opened(machine, offset=timedelta(days=-1))
    clock.advance(timedelta(hours=3))
    first = machine.sweep()
    assert not first.is_empty
    assert machine.sweep().is_empty


# --- reply tracking ----------------------------------------------------------------


def test_replies_are_counted_and_refresh_the_activity_clock(machine, clock):
    session = _opened(machine)
    clock.advance(timedelta(minutes=2))
    first = machine.record_reply(session.id)
    assert first.reply_count == 1
    assert first.last_activity_at == to_iso(ANCHOR + timedelta(minutes=2))

    clock.advance(timedelta(minutes=3))
    second = machine.record_reply(session.id)
    assert second.reply_count == 2
    assert second.last_activity_at == to_iso(ANCHOR + timedelta(minutes=5))
    assert second.state is SessionState.OPEN  # replying does not close anything


def test_replies_are_not_deduplicated_here(machine):
    """Deduplication of redelivered Telegram updates belongs to the messages table."""
    session = _opened(machine)
    machine.record_reply(session.id)
    machine.record_reply(session.id)
    assert machine.get(session.id).reply_count == 2


def test_reply_to_a_closed_session_raises(machine):
    session = _opened(machine)
    machine.time_out(session.id)
    with pytest.raises(IllegalTransitionError):
        machine.record_reply(session.id)


def test_late_reply_error_describes_the_reply_not_a_transition(machine):
    """Nobody asked to move timed_out -> open; the log line must not claim they did."""
    session = _opened(machine)
    machine.time_out(session.id)
    with pytest.raises(SessionNotOpenError) as excinfo:
        machine.record_reply(session.id)
    message = str(excinfo.value)
    assert "cannot record a reply" in message
    assert "timed_out" in message
    assert "illegal transition" not in message
    assert "-> open" not in message
    assert excinfo.value.current is SessionState.TIMED_OUT


def test_reply_to_a_session_that_never_opened_raises(machine):
    session = _scheduled(machine)
    with pytest.raises(IllegalTransitionError):
        machine.record_reply(session.id)


def test_reply_count_survives_closing(machine):
    session = _opened(machine)
    machine.record_reply(session.id)
    machine.record_reply(session.id)
    assert machine.time_out(session.id).reply_count == 2


# --- timeouts, on a fake clock -----------------------------------------------------


def test_no_timeout_before_the_deadline(machine, clock):
    _opened(machine)
    clock.advance(POLICY.reply_timeout - timedelta(minutes=1))
    assert machine.timed_out_due() == []
    assert machine.sweep().timed_out == ()


def test_timeout_fires_at_the_deadline(machine, clock):
    session = _opened(machine)
    clock.advance(POLICY.reply_timeout)
    assert [s.id for s in machine.timed_out_due()] == [session.id]
    result = machine.sweep()
    assert [s.id for s in result.timed_out] == [session.id]
    assert machine.get(session.id).state is SessionState.TIMED_OUT


def test_a_reply_pushes_the_deadline_out(machine, clock):
    session = _opened(machine)
    clock.advance(POLICY.reply_timeout - timedelta(minutes=1))
    machine.record_reply(session.id)
    clock.advance(POLICY.reply_timeout - timedelta(minutes=1))
    assert machine.timed_out_due() == []  # measured from the reply, not the delivery
    clock.advance(timedelta(minutes=1))
    assert [s.id for s in machine.timed_out_due()] == [session.id]


def test_timeout_is_measured_from_delivery_not_from_opening(machine, clock):
    session = _scheduled(machine)
    machine.open(session.id)
    clock.advance(timedelta(minutes=10))  # a slow LLM, a Telegram outage
    machine.mark_delivered(session.id)
    clock.advance(POLICY.reply_timeout - timedelta(minutes=1))
    assert machine.timed_out_due() == []
    clock.advance(timedelta(minutes=1))
    assert [s.id for s in machine.timed_out_due()] == [session.id]


def test_an_undelivered_session_is_never_timed_out(machine, clock):
    """Silence the learner never had a chance to break is the bot's failure, not theirs."""
    session = _scheduled(machine)
    machine.open(session.id)
    clock.advance(POLICY.reply_timeout * 10)
    assert machine.timed_out_due() == []
    result = machine.sweep()
    assert result.timed_out == ()
    assert [s.id for s in result.to_redeliver] == [session.id]
    assert machine.get(session.id).state is SessionState.OPEN


def test_timeouts_come_from_the_injected_policy_not_a_constant(machine, conn, clock):
    """The human tunes this in config.toml; the machine must obey whatever it is handed."""
    session = _opened(machine)
    impatient = SessionMachine(
        SessionRepository(conn),
        clock=clock,
        policy=TimeoutPolicy(reply_timeout=timedelta(minutes=5)),
    )
    clock.advance(timedelta(minutes=6))
    assert [s.id for s in impatient.timed_out_due()] == [session.id]
    assert machine.timed_out_due() == []  # 45-minute policy: not yet


def test_missed_detection_waits_out_the_grace_period(machine, clock):
    session = _scheduled(machine)
    clock.advance(POLICY.missed_after - timedelta(minutes=1))
    assert machine.missed_due() == []
    clock.advance(timedelta(minutes=1))
    assert [s.id for s in machine.missed_due()] == [session.id]
    assert [s.id for s in machine.sweep().missed] == [session.id]
    assert machine.get(session.id).state is SessionState.MISSED


def test_overdue_scheduled_applies_no_grace(machine, clock):
    """"Should have gone out by now" is a different question from "write it off"."""
    session = _scheduled(machine)
    clock.advance(timedelta(seconds=1))
    assert [s.id for s in machine.overdue_scheduled()] == [session.id]
    assert machine.missed_due() == []


def test_a_future_occurrence_is_not_missed(machine):
    machine.schedule(1, ANCHOR + timedelta(days=1))
    assert machine.overdue_scheduled() == []
    assert machine.sweep().is_empty


# --- the query surface FYR-191 reads ------------------------------------------------


def test_half_open_finds_exactly_the_open_sessions(machine, clock):
    open_session = _opened(machine)
    machine.complete(_opened(machine, offset=timedelta(days=-1)).id)
    machine.mark_missed(_scheduled(machine, offset=timedelta(days=-2)).id)
    assert [s.id for s in machine.half_open()] == [open_session.id]


def test_undelivered_finds_the_crash_between_state_and_send(machine):
    delivered = _opened(machine)
    undelivered = _scheduled(machine, offset=timedelta(days=1))
    machine.open(undelivered.id)
    assert [s.id for s in machine.undelivered()] == [undelivered.id]
    assert machine.get(delivered.id).is_undelivered is False


def test_sweep_reports_everything_a_restart_needs_in_one_call(machine, clock):
    missed = _scheduled(machine, offset=timedelta(days=-1))
    quiet = _opened(machine, offset=timedelta(days=-2))
    stuck = _scheduled(machine, offset=timedelta(days=-3))
    machine.open(stuck.id)  # opened, never delivered
    clock.advance(timedelta(hours=2))

    result = machine.sweep()

    assert [s.id for s in result.missed] == [missed.id]
    assert [s.id for s in result.timed_out] == [quiet.id]
    assert [s.id for s in result.to_redeliver] == [stuck.id]
    assert result.is_empty is False


def test_sweep_on_a_healthy_boot_finds_nothing(machine):
    _opened(machine)
    machine.schedule(1, ANCHOR + timedelta(days=1))
    assert machine.sweep().is_empty


def test_recent_for_learner_is_newest_first(machine):
    older = _scheduled(machine, offset=timedelta(days=-1))
    newer = _scheduled(machine)
    assert [s.id for s in machine.recent_for_learner(1)] == [newer.id, older.id]


def test_count_in_states_is_the_heartbeat_number(machine, clock):
    machine.complete(_opened(machine, offset=timedelta(days=-1)).id)
    machine.time_out(_opened(machine, offset=timedelta(days=-2)).id)
    machine.mark_missed(_scheduled(machine, offset=timedelta(days=-3)).id)
    delivered = machine.count_in_states(
        [SessionState.COMPLETED, SessionState.TIMED_OUT], since=ANCHOR - timedelta(days=7)
    )
    assert delivered == 2


def test_find_locates_an_occurrence_by_learner_and_time(machine):
    session = _scheduled(machine)
    assert machine.find(1, ANCHOR).id == session.id
    assert machine.find(1, ANCHOR + timedelta(days=5)) is None


# --- crash safety: the state is the database ---------------------------------------


def test_state_is_reconstructed_from_the_database_after_a_restart(tmp_path):
    """Kill the process mid-session: a new machine on the same file sees the truth."""
    db = tmp_path / "bot.db"
    init_db(db)
    clock = ManualClock(ANCHOR)

    first_boot = connect(db)
    now = to_iso(ANCHOR)
    first_boot.execute(
        "INSERT INTO learners (slug, display_name, created_at, updated_at) "
        "VALUES ('olga', 'Olga', ?, ?)",
        (now, now),
    )
    first_boot.commit()
    before_crash = SessionMachine(SessionRepository(first_boot), clock=clock, policy=POLICY)
    session = before_crash.schedule(1, ANCHOR)
    before_crash.open(session.id)
    before_crash.mark_delivered(session.id)
    before_crash.record_reply(session.id)
    first_boot.close()  # SIGKILL: nothing else was flushed, because nothing else was held

    clock.advance(timedelta(minutes=10))
    second_boot = connect(db)
    after_crash = SessionMachine(SessionRepository(second_boot), clock=clock, policy=POLICY)
    try:
        recovered = after_crash.get(session.id)
        assert recovered.state is SessionState.OPEN
        assert recovered.reply_count == 1
        assert recovered.delivered_at is not None
        assert [s.id for s in after_crash.half_open()] == [session.id]
        # ...and the session continues from where it was, not from scratch.
        assert after_crash.record_reply(session.id).reply_count == 2
    finally:
        second_boot.close()


def test_a_second_machine_sees_the_first_machines_transition(conn, clock):
    """Two machines, one file: the guarded UPDATE means neither can double-apply."""
    one = SessionMachine(SessionRepository(conn), clock=clock, policy=POLICY)
    two = SessionMachine(SessionRepository(conn), clock=clock, policy=POLICY)
    session = one.schedule(1, ANCHOR)
    one.open(session.id)
    one.complete(session.id, "done by the first")
    assert two.get(session.id).state is SessionState.COMPLETED
    with pytest.raises(IllegalTransitionError):
        two.time_out(session.id)


def test_nothing_is_cached_between_calls(machine):
    """Snapshots are immutable; the row is the state."""
    session = _opened(machine)
    machine.record_reply(session.id)
    assert session.reply_count == 0  # the old snapshot is stale, and visibly so
    assert machine.get(session.id).reply_count == 1
    with pytest.raises(Exception):
        session.reply_count = 5  # frozen dataclass


# --- the seam ----------------------------------------------------------------------


def test_placeholder_seam_satisfies_the_protocol():
    assert isinstance(PlaceholderSeam(), SessionSeam)


@pytest.mark.asyncio
async def test_placeholder_delivers_the_placeholder(machine):
    session = _scheduled(machine)
    runner = SessionRunner(machine, PlaceholderSeam())
    opened = await runner.open_session(session.id)
    assert opened.delivery.text == PLACEHOLDER_TEXT == "session start"
    assert opened.session.state is SessionState.OPEN


@pytest.mark.asyncio
async def test_placeholder_never_closes_a_session(machine):
    """It has no idea what "done" means, and must not pretend to."""
    session = _scheduled(machine)
    runner = SessionRunner(machine, PlaceholderSeam())
    await runner.open_session(session.id)
    runner.confirm_delivered(session.id)
    handled = await runner.handle_reply(session.id, "cześć")
    assert handled.session.state is SessionState.OPEN
    assert handled.session.reply_count == 1
    assert handled.outcome.close is False
    assert handled.outcome.text is None


@pytest.mark.asyncio
async def test_the_runner_writes_the_state_before_consulting_the_seam(machine):
    """A seam that hangs or crashes must leave a visible open session, not a silent skip."""

    class ExplodingSeam:
        async def on_open(self, session: Session) -> Delivery:
            raise RuntimeError("the LLM fell over")

        async def on_reply(self, session: Session, text: str) -> ReplyOutcome:
            raise AssertionError("not reached")

    session = _scheduled(machine)
    runner = SessionRunner(machine, ExplodingSeam())
    with pytest.raises(RuntimeError):
        await runner.open_session(session.id)
    recovered = machine.get(session.id)
    assert recovered.state is SessionState.OPEN
    assert recovered.is_undelivered  # so sweep() reports it as to_redeliver
    assert [s.id for s in machine.sweep().to_redeliver] == [session.id]


@pytest.mark.asyncio
async def test_a_seam_can_close_a_session_on_a_reply(machine):
    """The shape the card loop will use: "that was the last card, we are done"."""

    class TwoRepliesSeam:
        async def on_open(self, session: Session) -> Delivery:
            return Delivery(text="placeholder", payload={"opaque": True})

        async def on_reply(self, session: Session, text: str) -> ReplyOutcome:
            done = session.reply_count >= 2
            return ReplyOutcome(
                text="dobrze" if not done else "koniec",
                close=done,
                close_reason="two replies is a session",
            )

    session = _scheduled(machine)
    runner = SessionRunner(machine, TwoRepliesSeam())
    opened = await runner.open_session(session.id)
    assert opened.delivery.payload == {"opaque": True}  # never interpreted here
    runner.confirm_delivered(session.id)

    first = await runner.handle_reply(session.id, "tak")
    assert first.session.state is SessionState.OPEN
    assert first.outcome.text == "dobrze"

    second = await runner.handle_reply(session.id, "nie")
    assert second.session.state is SessionState.COMPLETED
    assert second.session.close_reason == "two replies is a session"
    assert second.session.reply_count == 2


@pytest.mark.asyncio
async def test_a_reply_after_the_timeout_reaches_the_caller_as_an_error(machine, clock):
    """The bot layer decides what to tell the learner; it is not swallowed down here."""
    session = _opened(machine)
    runner = SessionRunner(machine, PlaceholderSeam())
    clock.advance(POLICY.reply_timeout)
    machine.sweep()
    with pytest.raises(IllegalTransitionError):
        await runner.handle_reply(session.id, "late")


@pytest.mark.asyncio
async def test_the_seam_is_not_consulted_for_a_reply_it_cannot_have(machine, clock):
    """No half-application: if the lifecycle rejects the reply, the seam never runs."""

    class CountingSeam(PlaceholderSeam):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def on_reply(self, session: Session, text: str) -> ReplyOutcome:
            self.calls += 1
            return await super().on_reply(session, text)

    seam = CountingSeam()
    session = _opened(machine)
    machine.cancel(session.id, "stop")
    runner = SessionRunner(machine, seam)
    with pytest.raises(IllegalTransitionError):
        await runner.handle_reply(session.id, "hello")
    assert seam.calls == 0


@pytest.mark.asyncio
async def test_the_full_anchor_loop_the_bot_will_run(machine, clock):
    """FYR-189's job body, end to end, with nothing but the placeholder behind the seam."""
    runner = SessionRunner(machine, PlaceholderSeam())

    session = machine.schedule(1, ANCHOR)  # planned
    opened = await runner.open_session(session.id)  # anchor fires
    sent = opened.delivery.text  # the bot layer sends this
    runner.confirm_delivered(session.id)
    assert sent == "session start"

    clock.advance(timedelta(minutes=1))
    await runner.handle_reply(session.id, "dzień dobry")

    clock.advance(POLICY.reply_timeout)
    result = machine.sweep()
    assert [s.id for s in result.timed_out] == [session.id]
    final = machine.get(session.id)
    assert final.state is SessionState.TIMED_OUT
    assert final.reply_count == 1
    assert final.closed_at is not None


# --- no pedagogy smuggled in --------------------------------------------------------


def test_the_session_snapshot_carries_no_pedagogy(machine):
    """If a field here ever means "how well did they do", the sequencing has failed."""
    forbidden = {
        "score", "correct", "grade", "card", "cards", "card_id", "box", "leitner",
        "level", "difficulty", "topic", "deck", "streak", "answers",
    }
    assert forbidden & set(vars(_scheduled(machine))) == set()


def test_reply_text_is_never_stored_by_the_lifecycle(machine, conn):
    """What was said belongs to messages; what it meant belongs to the learning layer."""
    session = _opened(machine)
    machine.record_reply(session.id)
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session.id,)).fetchone()
    assert all("dzień dobry" != value for value in tuple(row))
