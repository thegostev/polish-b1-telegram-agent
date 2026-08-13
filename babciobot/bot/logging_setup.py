"""File logging for a service nobody is watching.

Under launchd (FYR-184) stdout goes to a file the OS owns and rotates never; a bot that
runs for 90 days needs its own rotating file plus a machine-greppable line format. Console
output is kept as well so ``scripts/run_bot.py`` in a terminal still shows something.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from babciobot.config import Config

LOG_FILENAME = "babciobot.log"
_FORMAT = "%(asctime)s %(levelname)-8s %(name)s %(message)s"
_HANDLER_TAG = "babciobot-file"


def configure_logging(config: Config, *, console: bool = True) -> Path:
    """Attach a rotating file handler (and optionally a console one) to the root logger.

    Idempotent: calling it twice does not double every log line.

    Args:
        config: Loaded config; ``[logs]`` supplies the directory, level, and rotation.
        console: Also log to stderr (useful when run by hand, harmless under launchd).

    Returns:
        The path of the log file being written.

    Raises:
        OSError: if the log directory cannot be created.
    """
    config.logs.dir.mkdir(parents=True, exist_ok=True)
    log_path = config.logs.dir / LOG_FILENAME

    root = logging.getLogger()
    root.setLevel(getattr(logging, config.logs.level, logging.INFO))

    if not any(getattr(h, "name", None) == _HANDLER_TAG for h in root.handlers):
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=config.logs.max_bytes,
            backupCount=config.logs.backup_count,
            encoding="utf-8",
        )
        file_handler.name = _HANDLER_TAG
        file_handler.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(file_handler)

    if console and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root.handlers
    ):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(stream_handler)

    # httpx logs every getUpdates poll at INFO — one line per second is not signal.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return log_path


__all__ = ["LOG_FILENAME", "configure_logging"]
