"""Telegram bot layer for babciobot (T-06 / FYR-183).

Long-polling only: the Mac has no public IP and no inbound port, so ``getUpdates`` is the
transport and a webhook is never needed. The package is deliberately split so the logic is
unit-testable without an event loop or a network: ``handlers`` keeps the async callbacks
thin and delegates every decision to pure functions, ``status`` builds the ``/status``
report as data, and ``app`` only wires things together.
"""

from babciobot.bot.app import build_application, run
from babciobot.bot.handlers import (
    chat_allowed,
    compose_echo,
    is_addressed_to_bot,
    is_bootstrap_mode,
    strip_bot_mention,
)
from babciobot.bot.status import StatusReport, collect_status, next_anchor

__all__ = [
    "build_application",
    "run",
    "chat_allowed",
    "compose_echo",
    "is_addressed_to_bot",
    "is_bootstrap_mode",
    "strip_bot_mention",
    "StatusReport",
    "collect_status",
    "next_anchor",
]
