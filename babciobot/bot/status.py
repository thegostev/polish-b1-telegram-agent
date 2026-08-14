"""The ``/status`` report — the "is it alive" probe from T-06's done-when.

Built as data first (``StatusReport``) and rendered second, so the whole thing is testable
without Telegram, an event loop, or a network. What it reports is chosen for a service
running unattended on a Mac under launchd: the five questions Alex would otherwise have to
ssh in and answer by hand — is it up and for how long, does it know where to send the daily
sessions, are the chat ids configured yet, is the database reachable, which models are in
use. It also prints the id of the chat it was called from, which is how the T-03/FYR-180
chat ids get captured in the first place.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from babciobot.config import Config, LearnerConfig


@dataclass(frozen=True)
class ChatStatus:
    """One configured chat slot and whether its id is known yet."""

    name: str  # "group" or a learner key
    label: str  # human name, e.g. "Alex DM"
    chat_id: int  # 0 while unset
    configured: bool


@dataclass(frozen=True)
class LearnerStatus:
    """One learner's anchor schedule, resolved in their own timezone."""

    key: str
    display_name: str
    anchor_time: str  # "HH:MM"
    timezone: str
    next_anchor_local: str  # ISO-ish local wall-clock of the next firing
    dm_configured: bool


@dataclass(frozen=True)
class StatusReport:
    """Everything ``/status`` answers, as data. Render with ``as_text``."""

    generated_at: datetime
    uptime: timedelta
    bot_username: str
    bootstrap_mode: bool  # no chat ids configured yet — bot answers anywhere
    chats: tuple[ChatStatus, ...]
    learners: tuple[LearnerStatus, ...]
    db_path: Path
    db_ok: bool
    db_detail: str
    models: dict[str, str]
    log_path: Path

    def as_text(self, current_chat_id: int | None = None) -> str:
        """Render the report as the plain-text message the bot sends.

        **Bootstrap mode redacts the deployment detail.** With no chat ids configured the
        allowlist cannot be enforced, so anyone who finds ``@babciobot`` gets an answer —
        that is the price of the id-capture workflow FYR-180 needs. It is not a reason to
        hand a stranger the absolute SQLite path, the absolute log path and the model ids;
        those say where the bot runs, what it stores and what it costs, and none of them
        are needed to copy a chat id out of the reply. So while the allowlist is empty the
        paths and model ids are replaced by a "configured / not configured" summary. Once
        the ids are in ``config.toml`` the reply is the full report again.

        Args:
            current_chat_id: Id of the chat ``/status`` was called from. Included so Alex
                can read the chat id straight off the reply while filling in [chats].
        """
        redact = self.bootstrap_mode
        lines = [
            f"babciobot @{self.bot_username} — alive",
            f"uptime: {_format_uptime(self.uptime)} "
            f"(since {(self.generated_at - self.uptime):%Y-%m-%d %H:%M:%S %Z})",
        ]

        lines.append("chats:")
        for chat in self.chats:
            value = str(chat.chat_id) if chat.configured else "NOT CONFIGURED (0)"
            lines.append(f"  {chat.label}: {value}")
        if current_chat_id is not None:
            known = next((c.label for c in self.chats if c.chat_id == current_chat_id), None)
            suffix = f" ({known})" if known else " (not in config)"
            lines.append(f"  this chat: {current_chat_id}{suffix}")
        if self.bootstrap_mode:
            lines.append(
                "  ! no chat ids configured — answering everywhere (bootstrap). "
                "Put the ids above into config.toml [chats] and restart."
            )

        lines.append("anchors:")
        for learner in self.learners:
            dm = "DM ok" if learner.dm_configured else "DM id missing"
            lines.append(
                f"  {learner.display_name}: {learner.anchor_time} {learner.timezone} "
                f"— next {learner.next_anchor_local} ({dm})"
            )

        lines.append(f"database: {'ok' if self.db_ok else 'PROBLEM'} — {self.db_detail}")
        if not redact:
            lines.append(f"  path: {self.db_path}")

        if redact:
            lines.append(f"models: {len(self.models)} configured (hidden until [chats] is set)")
            lines.append("logs: (hidden until [chats] is set)")
        else:
            models = ", ".join(f"{job}={model}" for job, model in sorted(self.models.items()))
            lines.append(f"models: {models or '(none configured)'}")
            lines.append(f"logs: {self.log_path}")
        return "\n".join(lines)


def _format_uptime(delta: timedelta) -> str:
    """Format a timedelta as ``1d 02:03:04`` (days dropped when zero)."""
    total = int(max(delta.total_seconds(), 0))
    days, rest = divmod(total, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def next_anchor(learner: LearnerConfig, now: datetime) -> datetime:
    """Return the learner's next anchor firing, in their own timezone.

    T-07 owns the actual JobQueue; this is only the human-readable "when next" that makes
    ``/status`` useful, and it is deliberately timezone-explicit — the wall-clock time is
    interpreted in the learner's configured zone, never the host's.

    Args:
        learner: The learner whose anchor time and timezone to use.
        now: Reference instant (aware or naive; naive is read as the learner's local time).
    """
    tz = learner.tzinfo
    local_now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=tz)
    candidate = datetime.combine(local_now.date(), learner.anchor_time, tzinfo=tz)
    if candidate <= local_now:
        candidate = datetime.combine(
            local_now.date() + timedelta(days=1), learner.anchor_time, tzinfo=tz
        )
    return candidate


def _read_only_uri(db_path: Path) -> str:
    """Build a ``file:...?mode=ro`` URI for a path, escaped.

    An f-string is wrong here: SQLite parses everything after the first ``?`` as query
    parameters and treats ``#`` as a fragment, so a perfectly legal directory name like
    ``~/Dropbox/babcio (v2)?draft`` produces a URI that either fails to open or opens
    something else. ``quote`` escapes both, and leaves ``/`` alone.

    Args:
        db_path: Path to the SQLite database.

    Returns:
        The URI to hand to ``sqlite3.connect(..., uri=True)``.
    """
    return f"file:{quote(str(db_path))}?mode=ro"


def check_database(db_path: Path) -> tuple[bool, str]:
    """Probe the SQLite file read-only, without creating it.

    A missing file is reported, not created: the bot must never mask the case where the
    schema (Lane 1 / FYR-182) has not been applied yet.

    Blocking: it opens a file, waits up to two seconds on a lock, and stats the file.
    Callers on the event loop must run it (or :func:`collect_status`, which calls it) in a
    thread — see :func:`babciobot.bot.handlers.status_command`.

    Args:
        db_path: Path to the SQLite database.

    Returns:
        ``(ok, detail)`` — detail is a short human phrase for the status message.
    """
    if not db_path.exists():
        return False, "file missing (schema not applied yet?)"
    try:
        conn = sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=2.0)
    except sqlite3.Error as exc:  # pragma: no cover - platform-specific failure
        return False, f"cannot open: {exc}"
    try:
        rows = conn.execute(
            "select count(*) from sqlite_master where type = 'table'"
        ).fetchone()
        size_kb = db_path.stat().st_size / 1024
        return True, f"{rows[0]} tables, {size_kb:.0f} KB"
    except sqlite3.Error as exc:
        return False, f"query failed: {exc}"
    finally:
        conn.close()


def collect_status(
    config: Config,
    *,
    started_at: datetime,
    now: datetime | None = None,
) -> StatusReport:
    """Gather the current status of the bot into a ``StatusReport``.

    Args:
        config: Loaded config — chats, learners, models, storage and log paths.
        started_at: When the process started (aware datetime).
        now: Reference instant; defaults to ``datetime.now`` in ``started_at``'s zone.
    """
    moment = now or datetime.now(tz=started_at.tzinfo)

    chats = [
        ChatStatus(
            name="group",
            label="group",
            chat_id=config.chats.group,
            configured=config.chats.is_configured("group"),
        )
    ]
    for key, learner in sorted(config.learners.items()):
        chats.append(
            ChatStatus(
                name=key,
                label=f"{learner.display_name} DM",
                chat_id=config.chats.dms.get(key, 0),
                configured=config.chats.is_configured(key),
            )
        )

    learners = tuple(
        LearnerStatus(
            key=key,
            display_name=learner.display_name,
            anchor_time=learner.anchor_time.strftime("%H:%M"),
            timezone=learner.timezone,
            next_anchor_local=next_anchor(learner, moment).strftime("%Y-%m-%d %H:%M"),
            dm_configured=config.chats.is_configured(key),
        )
        for key, learner in sorted(config.learners.items())
    )

    db_ok, db_detail = check_database(config.storage.db_path)

    return StatusReport(
        generated_at=moment,
        uptime=moment - started_at,
        bot_username=config.telegram.bot_username,
        bootstrap_mode=not config.chats.allowed_ids(),
        chats=tuple(chats),
        learners=learners,
        db_path=config.storage.db_path,
        db_ok=db_ok,
        db_detail=db_detail,
        models=dict(config.models),
        log_path=config.logs.dir / "babciobot.log",
    )


__all__ = [
    "ChatStatus",
    "LearnerStatus",
    "StatusReport",
    "check_database",
    "collect_status",
    "next_anchor",
]
