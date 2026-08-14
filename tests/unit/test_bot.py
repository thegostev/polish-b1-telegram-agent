"""Tests for babciobot.bot — handlers, /status, and chat gating.

Telegram is fully mocked: no token, no network, no event loop beyond the one
``pytest-asyncio`` provides for the handler coroutines. The fakes only carry the attributes
the handlers actually touch, which is the point of keeping the handlers thin.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from babciobot.bot import handlers
from babciobot.bot.app import build_application, log_startup_state
from babciobot.bot.logging_setup import configure_logging
from babciobot.bot.status import check_database, collect_status, next_anchor
from babciobot.config import LearnerConfig

from tests.unit.conftest import make_config

PRIVATE = "private"
SUPERGROUP = "supergroup"


class FakeMessage:
    """Stand-in for telegram.Message: records what the handler replied."""

    def __init__(self, text: str, *, reply_to_message: Any = None) -> None:
        self.text = text
        self.reply_to_message = reply_to_message
        self.replies: list[str] = []

    async def reply_text(self, text: str) -> None:
        self.replies.append(text)


def make_update(text: str, *, chat_id: int, chat_type: str, reply_to_bot: bool = False) -> Any:
    """Build a minimal fake Update carrying one text message."""
    replied = None
    if reply_to_bot:
        replied = SimpleNamespace(
            from_user=SimpleNamespace(is_bot=True, username="babciobot")
        )
    message = FakeMessage(text, reply_to_message=replied)
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type, title="grupa"),
        effective_message=message,
        effective_user=SimpleNamespace(id=42, is_bot=False, username="alex"),
    )


def make_context(config: Any, started_at: datetime | None = None) -> Any:
    """Build a fake CallbackContext exposing only ``application.bot_data``."""
    bot_data = {
        handlers.CONFIG_KEY: config,
        handlers.STARTED_AT_KEY: started_at or datetime.now(tz=timezone.utc),
    }
    return SimpleNamespace(application=SimpleNamespace(bot_data=bot_data), error=None)


# --------------------------------------------------------------------------- gating


def test_bootstrap_mode_when_no_ids_configured(tmp_config):
    assert handlers.is_bootstrap_mode(tmp_config)
    # Anything is served while the ids are unknown — that is how they get captured.
    assert handlers.chat_allowed(tmp_config, 999)


def test_allowlist_active_once_any_id_configured(configured_config):
    assert not handlers.is_bootstrap_mode(configured_config)
    assert handlers.chat_allowed(configured_config, 111111)
    assert handlers.chat_allowed(configured_config, -1001234567890)
    assert not handlers.chat_allowed(configured_config, 987654)


@pytest.mark.asyncio
async def test_unknown_chat_is_ignored_silently(configured_config):
    update = make_update("cześć", chat_id=987654, chat_type=PRIVATE)
    await handlers.echo_message(update, make_context(configured_config))
    assert update.effective_message.replies == []


@pytest.mark.asyncio
async def test_unknown_chat_gets_no_status_either(configured_config):
    update = make_update("/status", chat_id=987654, chat_type=SUPERGROUP)
    await handlers.status_command(update, make_context(configured_config))
    assert update.effective_message.replies == []


# ------------------------------------------------------------ echo under privacy mode


@pytest.mark.parametrize(
    "text,expected",
    [("Ja jest w domu", "Echo: Ja jest w domu"), ("  spacje  ", "Echo: spacje")],
)
def test_compose_echo_dm_echoes_everything(text, expected):
    assert compose(text, PRIVATE) == expected


def compose(text: str, chat_type: str, *, reply_to_bot: bool = False) -> str | None:
    """Shorthand for compose_echo with the shipped bot username."""
    return handlers.compose_echo(
        text, chat_type=chat_type, bot_username="babciobot", reply_to_bot=reply_to_bot
    )


def test_compose_echo_group_ignores_unaddressed_chatter():
    # Privacy mode means Telegram normally never delivers this; the code refuses anyway,
    # so flipping privacy mode off cannot turn the bot into a group parrot.
    assert compose("Olga, jak leci?", SUPERGROUP) is None


def test_compose_echo_group_answers_a_mention():
    reply = compose("@babciobot ile dni do egzaminu", SUPERGROUP)
    assert reply is not None
    assert reply.startswith("Echo: ile dni do egzaminu")
    assert "priv" in reply  # points drills back to the DM


def test_compose_echo_group_answers_a_reply_to_the_bot():
    reply = compose("a co z tym?", SUPERGROUP, reply_to_bot=True)
    assert reply is not None and reply.startswith("Echo: a co z tym?")


def test_compose_echo_group_bare_mention_still_answers():
    assert compose("@babciobot", SUPERGROUP) == (
        "Jestem tutaj. Ćwiczenia robimy na priv — napisz do mnie w DM."
    )


def test_compose_echo_empty_dm_message_is_silent():
    assert compose("   ", PRIVATE) is None


def test_strip_bot_mention_removes_only_the_mention():
    assert handlers.strip_bot_mention("@babciobot ile dni", "babciobot") == "ile dni"
    assert handlers.strip_bot_mention("@Babciobot, ile dni", "babciobot") == "ile dni"
    assert handlers.strip_bot_mention("ile dni", "babciobot") == "ile dni"


def test_is_addressed_to_bot():
    assert handlers.is_addressed_to_bot("hej @babciobot", "babciobot")
    assert handlers.is_addressed_to_bot("hej", "babciobot", reply_to_bot=True)
    assert not handlers.is_addressed_to_bot("hej", "babciobot")


@pytest.mark.parametrize(
    "text",
    [
        "@babciobot",
        "hej @babciobot jak leci",
        "@babciobot, cześć",
        "@BabcioBot pomóż",
        "(@babciobot)",
    ],
)
def test_a_real_mention_is_recognised(text):
    assert handlers.is_addressed_to_bot(text, "babciobot")


@pytest.mark.parametrize(
    "text",
    [
        "hej @babciobot2 jak leci",  # a different bot in the same group
        "@babciobotics ma nowy model",
        "@nie_babciobot",
        "napisz babciobot",  # no @ at all
    ],
)
def test_another_bots_mention_does_not_address_this_one(text):
    """A substring test made @babciobot answer messages meant for @babciobot2."""
    assert not handlers.is_addressed_to_bot(text, "babciobot")


def test_group_echo_ignores_a_message_addressed_to_another_bot():
    assert (
        handlers.compose_echo(
            "@babciobot2 przetłumacz to", chat_type=SUPERGROUP, bot_username="babciobot"
        )
        is None
    )


@pytest.mark.asyncio
async def test_echo_handler_replies_in_dm(configured_config):
    update = make_update("Ja jest w domu", chat_id=111111, chat_type=PRIVATE)
    await handlers.echo_message(update, make_context(configured_config))
    assert update.effective_message.replies == ["Echo: Ja jest w domu"]


@pytest.mark.asyncio
async def test_echo_handler_stays_quiet_in_group_when_not_addressed(configured_config):
    update = make_update("Olga, jak leci?", chat_id=-1001234567890, chat_type=SUPERGROUP)
    await handlers.echo_message(update, make_context(configured_config))
    assert update.effective_message.replies == []


@pytest.mark.asyncio
async def test_echo_handler_replies_in_group_when_mentioned(configured_config):
    update = make_update("@babciobot hej", chat_id=-1001234567890, chat_type=SUPERGROUP)
    await handlers.echo_message(update, make_context(configured_config))
    assert update.effective_message.replies and "Echo: hej" in update.effective_message.replies[0]


@pytest.mark.asyncio
async def test_start_reports_the_chat_id(tmp_config):
    """/start prints the chat id — this is how FYR-180 captures the three ids."""
    update = make_update("/start", chat_id=555, chat_type=PRIVATE)
    await handlers.start_command(update, make_context(tmp_config))
    assert "555" in update.effective_message.replies[0]


# --------------------------------------------------------------------------- /status


@pytest.mark.asyncio
async def test_status_without_chat_ids_says_so(tmp_config):
    update = make_update("/status", chat_id=777, chat_type=PRIVATE)
    await handlers.status_command(update, make_context(tmp_config))
    text = update.effective_message.replies[0]
    assert "NOT CONFIGURED" in text
    assert "bootstrap" in text
    assert "this chat: 777" in text  # so Alex can copy the id straight out
    assert "07:15 Europe/Warsaw" in text
    assert "21:00 Europe/Warsaw" in text


@pytest.mark.asyncio
async def test_status_with_chat_ids_reports_them(configured_config):
    update = make_update("/status", chat_id=111111, chat_type=PRIVATE)
    await handlers.status_command(update, make_context(configured_config))
    text = update.effective_message.replies[0]
    assert "NOT CONFIGURED" not in text
    assert "bootstrap" not in text
    assert "-1001234567890" in text
    assert "this chat: 111111 (Alex DM)" in text
    assert "correction=fake-model" in text and "grading=fake-grader" in text


def test_status_report_fields(configured_config):
    started = datetime(2026, 8, 13, 6, 0, tzinfo=timezone.utc)
    now = started + timedelta(days=1, hours=2, minutes=3, seconds=4)
    report = collect_status(configured_config, started_at=started, now=now)
    assert report.uptime == timedelta(days=1, hours=2, minutes=3, seconds=4)
    assert "1d 02:03:04" in report.as_text()
    assert not report.bootstrap_mode
    assert {c.name for c in report.chats} == {"group", "alex", "olga"}
    assert report.db_ok is False  # the temp db does not exist yet
    assert "missing" in report.db_detail
    assert report.log_path.name == "babciobot.log"


def test_status_reports_a_reachable_database(tmp_path):
    config = make_config(tmp_path, group=-100, alex=1, olga=2)
    config.storage.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.storage.db_path)
    conn.execute("create table learners (id integer primary key)")
    conn.commit()
    conn.close()

    ok, detail = check_database(config.storage.db_path)
    assert ok and "1 tables" in detail
    report = collect_status(config, started_at=datetime.now(tz=timezone.utc))
    assert report.db_ok
    assert "database: ok" in report.as_text()


@pytest.mark.asyncio
async def test_bootstrap_status_does_not_leak_paths_or_model_ids(tmp_config):
    """In bootstrap mode /status answers *anyone* — so it must not tell a stranger where
    the bot lives, what it stores or what it costs. The chat id, which is the whole point
    of bootstrap mode, stays."""
    update = make_update("/status", chat_id=777, chat_type=PRIVATE)
    await handlers.status_command(update, make_context(tmp_config))
    text = update.effective_message.replies[0]

    assert "this chat: 777" in text  # id capture still works — FYR-180 depends on it
    assert "bootstrap" in text
    assert str(tmp_config.storage.db_path) not in text
    assert str(tmp_config.logs.dir) not in text
    assert "fake-model" not in text and "fake-grader" not in text
    assert "2 configured" in text


def test_configured_status_still_shows_the_operational_detail(configured_config):
    """The redaction is bootstrap-only; once the allowlist is live the report is full."""
    text = collect_status(configured_config, started_at=datetime.now(tz=timezone.utc)).as_text()
    assert str(configured_config.storage.db_path) in text
    assert str(configured_config.logs.dir) in text
    assert "correction=fake-model" in text


def test_check_database_handles_a_path_with_uri_metacharacters(tmp_path):
    """`file:{path}?mode=ro` breaks on a directory named e.g. 'babcio (v2)?draft'."""
    awkward = tmp_path / "babcio (v2)?draft#1"
    awkward.mkdir()
    db = awkward / "bot.db"
    conn = sqlite3.connect(db)
    conn.execute("create table learners (id integer primary key)")
    conn.commit()
    conn.close()

    ok, detail = check_database(db)
    assert ok and "1 tables" in detail


def test_check_database_does_not_create_the_file(tmp_path):
    missing = tmp_path / "nope.db"
    ok, detail = check_database(missing)
    assert not ok and "missing" in detail
    assert not missing.exists()


# ---------------------------------------------------------------- anchors + timezone


@pytest.mark.parametrize(
    "now_utc,expected_local",
    [
        # 04:00 UTC on 13 Aug is 06:00 Warsaw — today's 07:15 is still ahead.
        (datetime(2026, 8, 13, 4, 0, tzinfo=timezone.utc), "2026-08-13 07:15"),
        # 09:00 UTC is 11:00 Warsaw — 07:15 has passed, so tomorrow.
        (datetime(2026, 8, 13, 9, 0, tzinfo=timezone.utc), "2026-08-14 07:15"),
    ],
)
def test_next_anchor_uses_the_learners_timezone(now_utc, expected_local):
    from datetime import time as dt_time

    alex = LearnerConfig(
        key="alex", display_name="Alex", anchor_time=dt_time(7, 15), timezone="Europe/Warsaw"
    )
    assert next_anchor(alex, now_utc).strftime("%Y-%m-%d %H:%M") == expected_local


# --------------------------------------------------------------- wiring and logging


def test_build_application_registers_handlers(configured_config):
    app = build_application(configured_config, "123456:fake-token-for-tests")
    registered = [type(h).__name__ for group in app.handlers.values() for h in group]
    assert registered.count("CommandHandler") == 2
    assert registered.count("MessageHandler") == 1
    assert app.bot_data[handlers.CONFIG_KEY] is configured_config
    assert app.error_handlers


def test_log_startup_state_warns_about_missing_ids(tmp_config, caplog):
    with caplog.at_level("WARNING"):
        log_startup_state(tmp_config)
    assert "bootstrap mode" in caplog.text
    assert "group" in caplog.text


def test_log_startup_state_is_quiet_when_configured(configured_config, caplog):
    with caplog.at_level("WARNING"):
        log_startup_state(configured_config)
    assert caplog.text == ""


def test_configure_logging_creates_a_rotating_file(tmp_config):
    path = configure_logging(tmp_config, console=False)
    assert path == tmp_config.logs.dir / "babciobot.log"
    assert path.parent.is_dir()
    # Idempotent: a second call must not double every log line.
    before = len(__import__("logging").getLogger().handlers)
    configure_logging(tmp_config, console=False)
    assert len(__import__("logging").getLogger().handlers) == before
