"""Config loading for babciobot.

Everything changeable lives in ``config.toml`` (TOML, read with stdlib ``tomllib``) and the
``.env`` secrets file — nothing model-, endpoint-, chat- or time-related is hardcoded.
``load_config()`` returns a typed ``Config``; ``get_secret()`` resolves any secret from the
environment, loading the ``.env`` file first if needed (``get_api_key`` and
``get_bot_token`` are the two named wrappers).

Two things the rest of the codebase depends on and that are easy to get wrong:

* **Chat ids are unset until T-03/FYR-180 captures them.** They ship as the ``0`` sentinel
  rather than fake numbers, and asking for one before it is set raises a ``ConfigError``
  that spells out the fix. Nothing crashes merely because they are unset — the bot boots
  in bootstrap mode so Alex can read the ids off ``/status``.
* **Anchor times are Europe/Warsaw wall-clock, and the timezone is explicit per learner.**
  Never inherit it from the Mac's locale: a laptop that travels would silently move the
  07:15 session.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from datetime import time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Chat ids are Telegram integers (negative for groups); 0 is never valid, so it is the
# "not captured yet" sentinel. Written out so grep finds every place that assumes it.
UNSET_CHAT_ID = 0


class ConfigError(Exception):
    """Raised when config is missing, malformed, or incomplete."""


@dataclass(frozen=True)
class LlmConfig:
    """LLM transport settings — the one retry/timeout policy."""

    base_url: str
    timeout_seconds: float
    max_retries: int  # retry count for transport + JSON-validation failures
    retry_backoff_seconds: float


@dataclass(frozen=True)
class SecretsConfig:
    """Path to the ``.env`` file holding ``OLLAMA_API_KEY`` (outside the repo/vault)."""

    env_path: Path


@dataclass(frozen=True)
class StorageConfig:
    """Where the SQLite ``llm_calls`` log lives."""

    db_path: Path  # absolute, resolved against the repo root


@dataclass(frozen=True)
class TelegramConfig:
    """Long-polling transport settings for the bot (no public IP, so no webhook)."""

    token_env_var: str  # name of the env var / .env key holding the BotFather token
    bot_username: str  # without the leading @; used to detect group mentions
    poll_interval_seconds: float
    poll_timeout_seconds: int  # long-poll hold time on getUpdates
    drop_pending_updates: bool  # discard the backlog on start (avoid replaying old drills)


@dataclass(frozen=True)
class LogConfig:
    """Where the bot writes its rotating log files (launchd reads them — FYR-184)."""

    dir: Path  # absolute, resolved against the repo root
    level: str
    max_bytes: int
    backup_count: int


@dataclass(frozen=True)
class ChatsConfig:
    """The three Telegram chat ids: the shared group and one DM per learner.

    All of them are ``UNSET_CHAT_ID`` until T-03/FYR-180 captures them from a real
    conversation. Unset is a normal, expected state — see ``require``.
    """

    group: int
    dms: dict[str, int] = field(default_factory=dict)  # learner key -> DM chat id

    def is_configured(self, name: str) -> bool:
        """Return True if the named chat (``group`` or a learner key) has a real id."""
        if name == "group":
            return self.group != UNSET_CHAT_ID
        return self.dms.get(name, UNSET_CHAT_ID) != UNSET_CHAT_ID

    def unconfigured(self) -> list[str]:
        """Return the names of the chats still holding the unset sentinel, sorted."""
        names = [n for n in self.dms if not self.is_configured(n)]
        if not self.is_configured("group"):
            names.append("group")
        return sorted(names)

    def allowed_ids(self) -> set[int]:
        """Return every configured chat id — the bot's allowlist. May be empty."""
        ids = {cid for cid in self.dms.values() if cid != UNSET_CHAT_ID}
        if self.group != UNSET_CHAT_ID:
            ids.add(self.group)
        return ids

    def require(self, name: str) -> int:
        """Return a configured chat id.

        Args:
            name: ``"group"`` or a learner key such as ``"alex"``.

        Raises:
            ConfigError: if the chat is unknown or still unset, with the exact fix.
        """
        if name != "group" and name not in self.dms:
            known = ", ".join(sorted(["group", *self.dms])) or "(none)"
            raise ConfigError(f"Unknown chat {name!r}. Known chats: {known}.")
        if not self.is_configured(name):
            raise ConfigError(
                f"Chat id for {name!r} is not configured yet (still {UNSET_CHAT_ID}). "
                f"Fix: start the bot, send it a message from that chat, run /status there "
                f"— it prints the chat id — then put that number in config.toml under "
                f"[chats] as {name} = <id> and restart. Group ids are negative."
            )
        return self.group if name == "group" else self.dms[name]


@dataclass(frozen=True)
class LearnerConfig:
    """One learner: who they are and when their daily session fires (T-07)."""

    key: str  # stable id used in [chats] and, later, as the DB foreign key
    display_name: str
    anchor_time: dt_time  # wall-clock in ``timezone``, not UTC
    timezone: str  # IANA name, e.g. "Europe/Warsaw" — explicit, never the host locale

    @property
    def tzinfo(self) -> ZoneInfo:
        """Return the learner's timezone as a ``ZoneInfo`` (validated at load time)."""
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class Config:
    """Resolved config — all knobs from ``config.toml`` plus the repo root."""

    repo_root: Path
    llm: LlmConfig
    secrets: SecretsConfig
    storage: StorageConfig
    telegram: TelegramConfig
    logs: LogConfig
    chats: ChatsConfig
    models: dict[str, str] = field(default_factory=dict)
    learners: dict[str, LearnerConfig] = field(default_factory=dict)

    def learner_for_chat(self, chat_id: int) -> LearnerConfig | None:
        """Return the learner whose DM this chat id is, or None (group/unknown)."""
        for key, cid in self.chats.dms.items():
            if cid != UNSET_CHAT_ID and cid == chat_id:
                return self.learners.get(key)
        return None

    def model_for(self, job: str) -> str:
        """Return the configured model id for a job.

        Falls back to the ``default`` entry in ``[models]`` when the job has no
        explicit model, so a new job works before it is named in config. Raises
        ``ConfigError`` when neither the job nor a default is configured.
        """
        model = self.models.get(job) or self.models.get("default")
        if model:
            return model
        known = ", ".join(sorted(k for k in self.models if k != "default")) or "(none configured)"
        raise ConfigError(
            f"No model configured for job {job!r} and no [models] default set. "
            f"Add a [models] line in config.toml. Known jobs: {known}."
        )


def _load_dotenv(path: Path, *, overwrite: bool = False) -> None:
    """Parse a minimal KEY=VALUE .env file into os.environ.

    Skips blank lines and ``#`` comments. Existing env vars are preserved unless
    ``overwrite`` is set. Values may be bare or single/double-quoted.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if overwrite or key not in os.environ:
            os.environ[key] = value


def get_secret(config: Config, env_var: str, *, hint: str = "") -> str:
    """Resolve a secret from the environment, loading the .env file if needed.

    One resolution order for every secret in the project: process environment first, then
    the ``[secrets] env_path`` file, then a clear error naming both places.

    Args:
        config: Loaded config (its ``secrets.env_path`` is the fallback file).
        env_var: Name of the environment variable / ``.env`` key.
        hint: Extra sentence appended to the error, e.g. where to get the value.

    Raises:
        ConfigError: if the secret is absent after loading the .env file.
    """
    if env_var not in os.environ:
        _load_dotenv(config.secrets.env_path)
    value = os.environ.get(env_var)
    if not value:
        message = (
            f"{env_var} not set. Either export it or add it to "
            f"{config.secrets.env_path} (see .env.example)."
        )
        if hint:
            message = f"{message} {hint}"
        raise ConfigError(message)
    return value


def get_api_key(config: Config, *, env_var: str = "OLLAMA_API_KEY") -> str:
    """Resolve the LLM API key. Thin wrapper over ``get_secret``.

    Raises:
        ConfigError: if the key is absent after loading the .env file.
    """
    return get_secret(config, env_var)


def get_bot_token(config: Config) -> str:
    """Resolve the Telegram bot token named by ``[telegram] token_env_var``.

    Raises:
        ConfigError: if the token is absent after loading the .env file.
    """
    return get_secret(
        config,
        config.telegram.token_env_var,
        hint="The token comes from BotFather; keep the .env file chmod 600 and never commit it.",
    )


def _parse_telegram(raw: dict[str, object]) -> TelegramConfig:
    """Build TelegramConfig from the ``[telegram]`` table, defaults for anything absent.

    Raises:
        ConfigError: if a value is present but not coercible.
    """
    try:
        return TelegramConfig(
            token_env_var=str(raw.get("token_env_var", "TELEGRAM_BOT_TOKEN")),
            bot_username=str(raw.get("bot_username", "babciobot")).lstrip("@"),
            poll_interval_seconds=float(raw.get("poll_interval_seconds", 1.0)),
            poll_timeout_seconds=int(raw.get("poll_timeout_seconds", 30)),
            drop_pending_updates=bool(raw.get("drop_pending_updates", True)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Bad [telegram] value: {exc}") from exc


def _parse_logs(raw: dict[str, object], repo_root: Path) -> LogConfig:
    """Build LogConfig from the ``[logs]`` table; relative dirs resolve against the repo.

    Raises:
        ConfigError: if a value is present but not coercible.
    """
    log_dir = Path(str(raw.get("dir", "logs"))).expanduser()
    if not log_dir.is_absolute():
        log_dir = repo_root / log_dir
    try:
        return LogConfig(
            dir=log_dir,
            level=str(raw.get("level", "INFO")).upper(),
            max_bytes=int(raw.get("max_bytes", 1_000_000)),
            backup_count=int(raw.get("backup_count", 5)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Bad [logs] value: {exc}") from exc


def _parse_anchor_time(value: object, learner_key: str) -> dt_time:
    """Parse an ``"HH:MM"`` anchor time.

    Raises:
        ConfigError: if the value is not a 24-hour ``HH:MM`` string.
    """
    text = str(value)
    try:
        return dt_time.fromisoformat(text)
    except ValueError as exc:
        raise ConfigError(
            f"Bad anchor_time {text!r} for learner {learner_key!r}: "
            f"use 24-hour HH:MM wall-clock, e.g. \"07:15\"."
        ) from exc


def _parse_learners(raw: dict[str, object]) -> dict[str, LearnerConfig]:
    """Build the learner table from ``[learners.<key>]`` sub-tables.

    Raises:
        ConfigError: on a missing key, a bad anchor time, or an unknown timezone.
    """
    learners: dict[str, LearnerConfig] = {}
    for key, body in raw.items():
        if not isinstance(body, dict):
            raise ConfigError(
                f"[learners.{key}] must be a table with display_name, anchor_time, timezone."
            )
        try:
            display_name = str(body["display_name"])
            anchor_time = _parse_anchor_time(body["anchor_time"], str(key))
            timezone = str(body["timezone"])
        except KeyError as exc:
            raise ConfigError(f"Missing [learners.{key}] key: {exc}") from exc
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(
                f"Unknown timezone {timezone!r} for learner {key!r}: use an IANA name "
                f"such as \"Europe/Warsaw\"."
            ) from exc
        learners[str(key)] = LearnerConfig(
            key=str(key),
            display_name=display_name,
            anchor_time=anchor_time,
            timezone=timezone,
        )
    return learners


def _parse_chats(
    raw: dict[str, object],
    learners: dict[str, LearnerConfig],
) -> ChatsConfig:
    """Build ChatsConfig from ``[chats]``; every learner gets a slot, unset by default.

    Raises:
        ConfigError: on a non-integer id or a key that matches no learner (a typo would
            otherwise silently leave a DM unconfigured).
    """
    def _as_id(name: str, value: object) -> int:
        try:
            return int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"Bad chat id for {name!r}: {value!r} is not an integer. Chat ids are "
                f"plain numbers (negative for groups), or {UNSET_CHAT_ID} when not yet known."
            ) from exc

    unknown = sorted(set(raw) - {"group"} - set(learners))
    if unknown:
        known = ", ".join(sorted(["group", *learners]))
        raise ConfigError(
            f"[chats] has entries with no matching learner: {', '.join(unknown)}. "
            f"Known chats: {known}. Add a [learners.<key>] table or fix the typo."
        )

    group = _as_id("group", raw.get("group", UNSET_CHAT_ID))
    dms = {key: _as_id(key, raw.get(key, UNSET_CHAT_ID)) for key in learners}
    return ChatsConfig(group=group, dms=dms)


def load_config(
    path: str | Path = "config.toml",
    *,
    load_secrets: bool = True,
) -> Config:
    """Load and validate config.toml into a Config.

    Args:
        path: Path to the config file. Relative paths resolve against CWD.
        load_secrets: If True (default), load the .env file so OLLAMA_API_KEY is
            available to ``get_api_key``. Tests may pass False to isolate env state.

    Raises:
        ConfigError: if the file is missing, unparseable, or missing required keys.
    """
    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        raise ConfigError(f"Config file not found: {config_path}")
    try:
        with config_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    repo_root = config_path.parent

    try:
        llm_raw = raw["llm"]
        llm = LlmConfig(
            base_url=str(llm_raw["base_url"]),
            timeout_seconds=float(llm_raw["timeout_seconds"]),
            max_retries=int(llm_raw["max_retries"]),
            retry_backoff_seconds=float(llm_raw["retry_backoff_seconds"]),
        )
    except KeyError as exc:
        raise ConfigError(f"Missing [llm] key: {exc}") from exc
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"Bad [llm] value: {exc}") from exc

    secrets_raw = raw.get("secrets", {})
    secrets = SecretsConfig(env_path=Path(str(secrets_raw.get("env_path", ""))).expanduser())

    storage_raw = raw.get("storage", {})
    db_path = Path(str(storage_raw.get("db_path", "data/babciobot.db")))
    if not db_path.is_absolute():
        db_path = repo_root / db_path
    storage = StorageConfig(db_path=db_path)

    models = {str(k): str(v) for k, v in raw.get("models", {}).items()}

    telegram = _parse_telegram(raw.get("telegram", {}))
    logs = _parse_logs(raw.get("logs", {}), repo_root)
    learners = _parse_learners(raw.get("learners", {}))
    chats = _parse_chats(raw.get("chats", {}), learners)

    if load_secrets:
        _load_dotenv(secrets.env_path)

    return Config(
        repo_root=repo_root,
        llm=llm,
        secrets=secrets,
        storage=storage,
        telegram=telegram,
        logs=logs,
        chats=chats,
        models=models,
        learners=learners,
    )