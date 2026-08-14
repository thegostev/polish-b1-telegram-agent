"""Telegram handlers — thin async callbacks over pure decision functions.

Two things shape everything here.

**Privacy mode is ON** (`can_read_all_group_messages: false`, decided in T-03). In the
shared group Telegram only delivers commands, replies to the bot's own messages, and
messages that @-mention it; ordinary chatter between Alex and Olga never reaches the bot.
That is deliberate — drills happen in DMs, the group is for commands and announcements. The
echo handler re-checks "was this addressed to me?" in code anyway instead of trusting the
platform setting: if privacy mode is ever switched off by accident, the bot must not start
echoing every group message. Silence in the group is the correct default, not a bug.

**Chat ids are unset until T-03/FYR-180 captures them.** With no ids configured the bot
runs in bootstrap mode and answers anywhere, so Alex can read the chat id off ``/status``
and paste it into ``config.toml``. As soon as one id is configured the allowlist is live
and unknown chats are ignored silently (logged, never answered — an unknown chat is either
a stranger or a mistake, and replying to it teaches a stranger the bot exists).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from babciobot.bot.status import collect_status
from babciobot.config import Config

log = logging.getLogger(__name__)

# Keys under ``Application.bot_data`` — the handlers' only shared state.
CONFIG_KEY = "config"
STARTED_AT_KEY = "started_at"

# The group is not where drills happen; every group reply says so once.
_GROUP_NUDGE = "Ćwiczenia robimy na priv — napisz do mnie w DM."


def is_bootstrap_mode(config: Config) -> bool:
    """Return True when no chat id is configured yet, so the bot answers anywhere."""
    return not config.chats.allowed_ids()


def chat_allowed(config: Config, chat_id: int) -> bool:
    """Return True if this chat may be served.

    Args:
        config: Loaded config holding the ``[chats]`` allowlist.
        chat_id: The Telegram chat id the update came from.
    """
    allowed = config.chats.allowed_ids()
    if not allowed:
        return True  # bootstrap: no ids known yet, see module docstring
    return chat_id in allowed


@lru_cache(maxsize=8)
def _mention_pattern(bot_username: str) -> re.Pattern[str]:
    """Compile a word-boundary matcher for ``@bot_username``.

    A plain substring test says ``@babciobot2`` and ``@babciobotics`` are addressing
    ``@babciobot``, which in the shared group means the bot answers messages meant for a
    different bot. Telegram usernames are ``[A-Za-z0-9_]``, so the mention ends where a
    character outside that class does; the lookbehind stops ``@@babciobot`` and
    ``@not_babciobot`` from counting too.

    Args:
        bot_username: Bot username without the leading ``@``.
    """
    return re.compile(rf"(?<![\w@])@{re.escape(bot_username)}(?!\w)", re.IGNORECASE)


def strip_bot_mention(text: str, bot_username: str) -> str:
    """Remove ``@bot_username`` mentions from a message body, collapsing whitespace.

    Args:
        text: Raw message text.
        bot_username: Bot username without the leading ``@``.
    """
    mention = f"@{bot_username}".lower()
    kept = [word for word in text.split() if word.lower().strip(",:") != mention]
    return " ".join(kept).strip()


def is_addressed_to_bot(
    text: str,
    bot_username: str,
    *,
    reply_to_bot: bool = False,
) -> bool:
    """Return True if a group message was addressed to the bot.

    Under privacy mode Telegram only delivers such messages anyway; checking again in code
    keeps the behaviour correct if privacy mode is ever turned off.

    Args:
        text: Raw message text.
        bot_username: Bot username without the leading ``@``.
        reply_to_bot: True if the message is a reply to one of the bot's own messages.
    """
    if reply_to_bot:
        return True
    return _mention_pattern(bot_username).search(text) is not None


def compose_echo(
    text: str,
    *,
    chat_type: str,
    bot_username: str,
    reply_to_bot: bool = False,
) -> str | None:
    """Build the echo reply for a text message, or None to stay silent.

    Echo is the FYR-183 placeholder for the drill loop (T-07 replaces the body, not the
    routing). In a DM everything is echoed; in the group only messages addressed to the bot
    are, and the reply points back to the DM.

    Args:
        text: Raw message text.
        chat_type: Telegram chat type (``private``, ``group``, ``supergroup``, ``channel``).
        bot_username: Bot username without the leading ``@``.
        reply_to_bot: True if the message replies to one of the bot's own messages.

    Returns:
        The reply text, or None when the bot should not answer at all.
    """
    body = text.strip()
    if chat_type == ChatType.PRIVATE:
        if not body:
            return None
        return f"Echo: {body}"

    if not is_addressed_to_bot(body, bot_username, reply_to_bot=reply_to_bot):
        return None  # group chatter the bot was not addressed in — stay quiet
    stripped = strip_bot_mention(body, bot_username)
    if not stripped:
        return f"Jestem tutaj. {_GROUP_NUDGE}"
    return f"Echo: {stripped}\n({_GROUP_NUDGE})"


def _config_of(context: ContextTypes.DEFAULT_TYPE) -> Config:
    """Return the Config stashed in ``bot_data`` when the application was built."""
    return context.application.bot_data[CONFIG_KEY]


def _started_at(context: ContextTypes.DEFAULT_TYPE) -> datetime:
    """Return the process start time stashed in ``bot_data``."""
    return context.application.bot_data.get(
        STARTED_AT_KEY, datetime.now(tz=timezone.utc)
    )


def _gate(update: Update, config: Config) -> tuple[int, str] | None:
    """Return ``(chat_id, chat_type)`` if this update may be served, else None.

    Unknown chats are logged at warning level and dropped without a reply.
    """
    chat = update.effective_chat
    if chat is None:  # e.g. a poll answer — nothing to reply to
        return None
    if not chat_allowed(config, chat.id):
        log.warning(
            "ignoring update from unconfigured chat id=%s type=%s title=%r",
            chat.id,
            chat.type,
            getattr(chat, "title", None),
        )
        return None
    return chat.id, str(chat.type)


def _reply_to_bot(update: Update, bot_username: str) -> bool:
    """Return True if the message replies to one of this bot's own messages."""
    message = update.effective_message
    replied: Any = getattr(message, "reply_to_message", None)
    if replied is None:
        return False
    sender = getattr(replied, "from_user", None)
    if sender is None:
        return False
    return bool(getattr(sender, "is_bot", False)) and (
        (getattr(sender, "username", "") or "").lower() == bot_username.lower()
    )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer ``/status`` with the health report (T-06's "is it alive" probe)."""
    config = _config_of(context)
    gated = _gate(update, config)
    if gated is None:
        return
    chat_id, _ = gated
    # collect_status opens the SQLite file and stats it; with a locked database that
    # blocks for up to check_database's two-second timeout, and blocking here stalls
    # long polling for every chat. Off the event loop it goes.
    report = await asyncio.to_thread(collect_status, config, started_at=_started_at(context))
    log.info("status requested chat_id=%s db_ok=%s", chat_id, report.db_ok)
    await update.effective_message.reply_text(report.as_text(current_chat_id=chat_id))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer ``/start`` — the DM handshake T-03 needs, and it prints the chat id.

    Telegram only lets a bot DM a user who started it, so this is the step that makes the
    group + private-DMs topology work; printing the chat id is what FYR-180 captures.
    """
    config = _config_of(context)
    gated = _gate(update, config)
    if gated is None:
        return
    chat_id, _ = gated
    learner = config.learner_for_chat(chat_id)
    who = learner.display_name if learner else "nieznany rozmówca"
    log.info("start received chat_id=%s learner=%s", chat_id, who)
    await update.effective_message.reply_text(
        "Cześć! Tu Babcia (@{username}).\n"
        "Chat id: {chat_id}\n"
        "Na razie tylko echo i /status — sesje przyjdą wkrótce (T-07).".format(
            username=config.telegram.bot_username, chat_id=chat_id
        )
    )


async def echo_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Echo a text message: everything in a DM, only addressed messages in the group."""
    config = _config_of(context)
    gated = _gate(update, config)
    if gated is None:
        return
    chat_id, chat_type = gated
    message = update.effective_message
    text = (getattr(message, "text", None) or "").strip()
    reply = compose_echo(
        text,
        chat_type=chat_type,
        bot_username=config.telegram.bot_username,
        reply_to_bot=_reply_to_bot(update, config.telegram.bot_username),
    )
    if reply is None:
        log.debug("no reply for chat_id=%s type=%s (not addressed)", chat_id, chat_type)
        return
    log.info("echo chat_id=%s type=%s chars=%d", chat_id, chat_type, len(text))
    await message.reply_text(reply)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log any unhandled handler exception instead of letting it die silently."""
    log.exception("unhandled error while processing update: %s", context.error)


__all__ = [
    "CONFIG_KEY",
    "STARTED_AT_KEY",
    "chat_allowed",
    "compose_echo",
    "echo_message",
    "is_addressed_to_bot",
    "is_bootstrap_mode",
    "on_error",
    "start_command",
    "status_command",
    "strip_bot_mention",
]
