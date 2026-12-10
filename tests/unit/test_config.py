"""Tests for babciobot.config."""

from __future__ import annotations

import dataclasses
import os
from datetime import time as dt_time
from pathlib import Path

import pytest

from babciobot.config import (
    UNSET_CHAT_ID,
    ConfigError,
    _load_dotenv,
    get_api_key,
    get_bot_token,
    get_secret,
    load_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_CONFIG = REPO_ROOT / "config.toml"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_real_config_toml():
    """The shipped config.toml must be valid and carry the two configured jobs."""
    cfg = load_config(REPO_CONFIG, load_secrets=False)
    assert cfg.llm.base_url == "https://ollama.com/v1"
    assert cfg.llm.max_retries >= 1
    # Both jobs configured with non-empty model ids (exact ids verified live in step 0,
    # not asserted here to keep the unit test offline and non-brittle).
    assert cfg.models.get("correction")
    assert cfg.models.get("grading")
    # db_path resolves to an absolute path under the repo root.
    assert cfg.storage.db_path.is_absolute()
    assert cfg.storage.db_path.name == "babciobot.db"


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml", load_secrets=False)


def test_bad_toml_raises(tmp_path):
    path = _write(tmp_path / "bad.toml", "this is = = not toml")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(path, load_secrets=False)


def test_missing_llm_key_raises(tmp_path):
    path = _write(tmp_path / "c.toml", "[storage]\ndb_path = \"x.db\"\n")
    with pytest.raises(ConfigError, match="llm"):
        load_config(path, load_secrets=False)


def test_model_for_returns_value(tmp_config):
    assert tmp_config.model_for("correction") == "fake-model"
    assert tmp_config.model_for("grading") == "fake-grader"


def test_model_for_unknown_job_raises(tmp_config):
    with pytest.raises(ConfigError, match="No model configured"):
        tmp_config.model_for("essay-grading")


def test_relative_db_path_resolves_against_repo_root(tmp_path):
    path = _write(
        tmp_path / "c.toml",
        "[llm]\nbase_url='x'\ntimeout_seconds=1\nmax_retries=0\nretry_backoff_seconds=0.0\n"
        "[storage]\ndb_path='logs/calls.db'\n",
    )
    cfg = load_config(path, load_secrets=False)
    assert cfg.storage.db_path == path.parent / "logs" / "calls.db"


def test_load_dotenv_sets_missing_var_and_respects_existing(tmp_path, monkeypatch):
    env_file = _write(tmp_path / ".env", "# a comment\nOLLAMA_API_KEY='sk-test-123'\nOTHER=val\n")
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("OTHER", raising=False)

    _load_dotenv(env_file)
    assert os.environ["OLLAMA_API_KEY"] == "sk-test-123"
    assert os.environ["OTHER"] == "val"

    # Existing env vars are not overwritten.
    monkeypatch.setenv("OTHER", "already-set")
    _load_dotenv(env_file)
    assert os.environ["OTHER"] == "already-set"


def test_get_api_key_from_env(tmp_config, monkeypatch):
    monkeypatch.setenv("OLLAMA_API_KEY", "sk-from-env")
    assert get_api_key(tmp_config) == "sk-from-env"


def test_get_api_key_missing_raises(tmp_config, monkeypatch):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    # The fixture's env_path (tmp_path / ".env") does not exist, so nothing loads.
    with pytest.raises(ConfigError, match="not set"):
        get_api_key(tmp_config)

# ---------------------------------------------------------- telegram / chats / learners

MINIMAL_LLM = (
    "[llm]\nbase_url='x'\ntimeout_seconds=1\nmax_retries=0\nretry_backoff_seconds=0.0\n"
)


def test_real_config_has_telegram_chats_and_learners():
    """The shipped config.toml carries the T-06/T-07 knobs, with chat ids still unset."""
    cfg = load_config(REPO_CONFIG, load_secrets=False)
    assert cfg.telegram.token_env_var == "TELEGRAM_BOT_TOKEN"
    assert cfg.telegram.bot_username == "babciobot"
    # Chat ids ship as the unset sentinel — never fake numbers (FYR-180 fills them in).
    assert cfg.chats.group == UNSET_CHAT_ID
    assert sorted(cfg.chats.unconfigured()) == ["alex", "group", "olga"]
    assert cfg.chats.allowed_ids() == set()
    # Anchor times from T-07, with an explicit timezone (never the host locale).
    assert cfg.learners["alex"].anchor_time == dt_time(7, 15)
    assert cfg.learners["olga"].anchor_time == dt_time(21, 0)
    assert {learner.timezone for learner in cfg.learners.values()} == {"Europe/Warsaw"}
    assert cfg.logs.dir.is_absolute()


def test_unset_chat_id_raises_with_actionable_message(tmp_config):
    with pytest.raises(ConfigError) as excinfo:
        tmp_config.chats.require("alex")
    message = str(excinfo.value)
    assert "not configured yet" in message
    assert "/status" in message and "config.toml" in message


def test_configured_chat_id_is_returned(configured_config):
    assert configured_config.chats.require("group") == -1001234567890
    assert configured_config.chats.require("alex") == 111111
    assert configured_config.chats.allowed_ids() == {-1001234567890, 111111, 222222}
    assert configured_config.chats.unconfigured() == []


def test_require_unknown_chat_raises(configured_config):
    with pytest.raises(ConfigError, match="Unknown chat"):
        configured_config.chats.require("babcia")


def test_learner_for_chat(configured_config):
    assert configured_config.learner_for_chat(222222).display_name == "Olga"
    assert configured_config.learner_for_chat(-1001234567890) is None
    assert configured_config.learner_for_chat(999) is None


def test_chats_entry_without_a_learner_raises(tmp_path):
    path = _write(
        tmp_path / "c.toml",
        MINIMAL_LLM + "[chats]\ngroup = 0\nolgaa = 5\n"
        "[learners.olga]\ndisplay_name='Olga'\nanchor_time='21:00'\ntimezone='Europe/Warsaw'\n",
    )
    with pytest.raises(ConfigError, match="no matching learner"):
        load_config(path, load_secrets=False)


def test_non_integer_chat_id_raises(tmp_path):
    path = _write(tmp_path / "c.toml", MINIMAL_LLM + "[chats]\ngroup = 'minus-one'\n")
    with pytest.raises(ConfigError, match="not an integer"):
        load_config(path, load_secrets=False)


def test_bad_anchor_time_raises(tmp_path):
    path = _write(
        tmp_path / "c.toml",
        MINIMAL_LLM
        + "[learners.alex]\ndisplay_name='Alex'\nanchor_time='7am'\ntimezone='Europe/Warsaw'\n",
    )
    with pytest.raises(ConfigError, match="anchor_time"):
        load_config(path, load_secrets=False)


def test_unknown_timezone_raises(tmp_path):
    path = _write(
        tmp_path / "c.toml",
        MINIMAL_LLM
        + "[learners.alex]\ndisplay_name='Alex'\nanchor_time='07:15'\ntimezone='Mars/Olympus'\n",
    )
    with pytest.raises(ConfigError, match="Unknown timezone"):
        load_config(path, load_secrets=False)


def test_missing_learner_key_raises(tmp_path):
    path = _write(
        tmp_path / "c.toml", MINIMAL_LLM + "[learners.alex]\ndisplay_name='Alex'\n"
    )
    with pytest.raises(ConfigError, match="Missing \\[learners.alex\\] key"):
        load_config(path, load_secrets=False)


def test_defaults_when_new_sections_absent(tmp_path):
    """A config predating T-06 still loads — the new sections are all optional."""
    path = _write(tmp_path / "c.toml", MINIMAL_LLM)
    cfg = load_config(path, load_secrets=False)
    assert cfg.telegram.token_env_var == "TELEGRAM_BOT_TOKEN"
    assert cfg.chats.allowed_ids() == set()
    assert cfg.learners == {}
    assert cfg.logs.dir == tmp_path / "logs"


def test_get_bot_token_from_env(tmp_config, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:from-env")
    assert get_bot_token(tmp_config) == "123456:from-env"


def test_get_bot_token_from_dotenv(tmp_config, monkeypatch):
    """Same env -> .env -> clear error path as the LLM key, one implementation."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    _write(tmp_config.secrets.env_path, "TELEGRAM_BOT_TOKEN=123456:from-dotenv\n")
    assert get_bot_token(tmp_config) == "123456:from-dotenv"


def test_get_bot_token_missing_raises_with_botfather_hint(tmp_config, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(ConfigError) as excinfo:
        get_bot_token(tmp_config)
    message = str(excinfo.value)
    assert "TELEGRAM_BOT_TOKEN not set" in message
    assert "BotFather" in message
    assert str(tmp_config.secrets.env_path) in message


def test_get_secret_honours_a_configured_env_var_name(tmp_config, monkeypatch):
    """The token env var name is itself a config knob."""
    monkeypatch.setenv("SOME_OTHER_NAME", "abc")
    assert get_secret(tmp_config, "SOME_OTHER_NAME") == "abc"


# ---------------------------------------------------------- models: default fallback

def test_model_for_falls_back_to_default(tmp_config):
    """An unnamed job uses the [models] default when one is configured."""
    cfg = dataclasses.replace(
        tmp_config, models={"default": "fallback-model", "correction": "fake-model"}
    )
    assert cfg.model_for("correction") == "fake-model"
    assert cfg.model_for("essay-grading") == "fallback-model"


def test_model_for_default_not_listed_as_job(tmp_config):
    """With no default set, the error lists real jobs and never the `default` key."""
    with pytest.raises(ConfigError) as exc:
        tmp_config.model_for("essay-grading")
    known = str(exc.value).split("Known jobs:")[1]
    assert "correction" in known and "default" not in known


def test_real_config_has_a_default(tmp_config):
    """config.toml ships a default so a new job never hard-fails on first use."""
    cfg = load_config(REPO_CONFIG, load_secrets=False)
    assert cfg.models.get("default")
