"""Application wiring: build the python-telegram-bot app and run it on long-polling.

Long-polling (``getUpdates``) is the whole transport story — the Mac has no public IP, so a
webhook would mean a tunnel and an inbound port for no gain. Everything else here is
deliberately dull: build, register handlers, stash config in ``bot_data``, run. Keeping the
wiring free of logic is what lets ``tests/unit/test_bot.py`` cover behaviour without a
network or an event loop.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from telegram import Update
from telegram.ext import Application, ApplicationBuilder, CommandHandler, MessageHandler, filters

from babciobot.bot import handlers
from babciobot.bot.logging_setup import configure_logging
from babciobot.config import Config, get_bot_token, load_config

log = logging.getLogger(__name__)


def build_application(
    config: Config,
    token: str,
    *,
    started_at: datetime | None = None,
) -> Application:
    """Build the Telegram application with handlers registered and config attached.

    Args:
        config: Loaded config (chats, learners, polling knobs).
        token: The BotFather token — resolved by the caller, never read from here.
        started_at: Process start time reported by ``/status``; defaults to now (UTC).

    Returns:
        A ready-to-run ``Application``; the caller starts polling.
    """
    app = (
        ApplicationBuilder()
        .token(token)
        .get_updates_read_timeout(float(config.telegram.poll_timeout_seconds))
        .build()
    )
    app.bot_data[handlers.CONFIG_KEY] = config
    app.bot_data[handlers.STARTED_AT_KEY] = started_at or datetime.now(tz=timezone.utc)

    app.add_handler(CommandHandler("start", handlers.start_command))
    app.add_handler(CommandHandler("status", handlers.status_command))
    # Commands are excluded so an unknown /command is not echoed back as chatter.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.echo_message))
    app.add_error_handler(handlers.on_error)
    return app


def log_startup_state(config: Config) -> None:
    """Log what the bot knows at boot — especially the not-configured-yet chat ids.

    Missing chat ids are a warning, never a crash: the bot has to be running before the
    ids can be captured at all (T-03 / FYR-180).
    """
    log.info(
        "starting @%s — long-polling, interval=%ss timeout=%ss drop_pending=%s",
        config.telegram.bot_username,
        config.telegram.poll_interval_seconds,
        config.telegram.poll_timeout_seconds,
        config.telegram.drop_pending_updates,
    )
    for key, learner in sorted(config.learners.items()):
        log.info(
            "learner %s: anchor %s %s, DM id %s",
            key,
            learner.anchor_time.strftime("%H:%M"),
            learner.timezone,
            config.chats.dms.get(key) or "NOT CONFIGURED",
        )
    missing = config.chats.unconfigured()
    if handlers.is_bootstrap_mode(config):
        log.warning(
            "no chat ids configured (%s) — running in bootstrap mode: the bot answers in "
            "ANY chat so you can read the ids off /status. Put them in config.toml "
            "[chats] and restart to lock it down.",
            ", ".join(missing),
        )
    elif missing:
        log.warning(
            "chat ids still unconfigured: %s — those chats will be ignored until set.",
            ", ".join(missing),
        )
    else:
        log.info("chat allowlist active: %s", sorted(config.chats.allowed_ids()))


def run(config_path: str | Path = "config.toml", *, console_logs: bool = True) -> int:
    """Load config, resolve the token, and run the bot until interrupted.

    Args:
        config_path: Path to ``config.toml``.
        console_logs: Also log to stderr (on by default; harmless under launchd).

    Returns:
        A process exit code — 0 on a clean shutdown.

    Raises:
        ConfigError: if the config is unusable or the bot token cannot be resolved.
    """
    config = load_config(config_path)
    log_path = configure_logging(config, console=console_logs)
    log.info("logging to %s", log_path)
    token = get_bot_token(config)

    log_startup_state(config)
    app = build_application(config, token)
    app.run_polling(
        poll_interval=config.telegram.poll_interval_seconds,
        timeout=config.telegram.poll_timeout_seconds,
        drop_pending_updates=config.telegram.drop_pending_updates,
        allowed_updates=Update.ALL_TYPES,
    )
    log.info("stopped cleanly")
    return 0


__all__ = ["build_application", "log_startup_state", "run"]
