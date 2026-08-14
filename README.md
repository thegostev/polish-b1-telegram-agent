# babciobot

Telegram bot coaching Alex and Olga toward a Polish B1 certificate (TELC Język polski
B1-B2 Dual, 17-18 October 2026). Built ticket by ticket; this snapshot has the LLM client
layer (FYR-187), the repo/config skeleton (FYR-181), the long-polling Telegram app with
echo + `/status` (FYR-183), the pedagogy-agnostic SQLite core schema (FYR-182), the
per-learner session state machine and its card-loop seam (FYR-190), the verified golden
set (FYR-193) and the model benchmark harness (FYR-194).

Repo home is `~/Projects/babciobot/` — outside the iCloud-synced vault, because the `.env`
next to it holds the bot token.

## Repo layout

```
babciobot/
├── config.toml            # EVERY changeable number lives here — see the knob table below
├── .env.example           # names of the secrets; the real .env lives outside the repo
├── babciobot/
│   ├── config.py          # TOML -> typed frozen dataclasses; secret resolution
│   ├── bot/               # Telegram layer (FYR-183)
│   │   ├── app.py         # build the Application, run long-polling
│   │   ├── handlers.py    # /start, /status, echo — thin async callbacks over pure logic
│   │   ├── status.py      # the /status report, built as data so it is testable offline
│   │   └── logging_setup.py  # rotating log files for an unattended service
│   ├── db/                # the SQLite core schema, pedagogy-agnostic (FYR-182)
│   ├── session/           # per-learner session lifecycle + the card-loop seam (FYR-190)
│   └── llm/               # LLM client, llm_calls log, per-job schemas (FYR-187)
├── scripts/
│   ├── run_bot.py         # run the bot (one command; launchd calls this — FYR-184)
│   ├── correct.py         # Polish correction smoke test (FYR-187)
│   └── benchmark/         # model benchmark: correction + telc grading (FYR-194)
│       └── data/          # committed telc rubric, prompts, model list, provenance
├── data/
│   └── golden/            # the verified golden set (FYR-193) — committed source data
├── logs/                  # rotating bot logs (gitignored)
├── docs/                  # core-schema.md, session-state-machine.md
└── tests/unit/            # offline tests: no network, no token, Telegram mocked
```

## Setup

```bash
# Homebrew python@3.13 is currently broken; use 3.12.
/opt/homebrew/bin/python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# secrets stay outside the repo/vault (chmod 600). See .env.example.
cp .env.example ~/Projects/babciobot/.env   # then edit in OLLAMA_API_KEY + TELEGRAM_BOT_TOKEN
chmod 600 ~/Projects/babciobot/.env
```

## Run the bot

```bash
.venv/bin/python scripts/run_bot.py --check   # validate config + token, print /status, exit
.venv/bin/python scripts/run_bot.py           # long-polling, until Ctrl-C
```

Then, in Telegram: `/status` in any chat the bot can see, or any text in a DM (it echoes).

**Transport:** long-polling (`getUpdates`). No public IP, no webhook, no inbound port on
the Mac — that is a deliberate choice, not a stopgap.

### Capturing the three chat ids (blocked on FYR-180 / T-03)

`config.toml` ships `[chats]` with `0` placeholders, not invented numbers. While every id
is `0` the bot runs in **bootstrap mode**: it answers in any chat, and both `/start` and
`/status` print the id of the chat they were called in. So:

1. Start the bot, add it to the group, and have both learners `/start` it in a DM.
2. Run `/status` in the group, in Alex's DM, and in Olga's DM.
3. Paste the three ids into `config.toml` under `[chats]` (group ids are negative).
4. Restart. The allowlist is now live — any other chat is logged and ignored, never answered.

Asking for a chat id in code before it is set raises a `ConfigError` that says exactly this,
rather than sending a message to chat `0`.

### Privacy mode is ON — and that shapes the behaviour

The bot was created with `can_read_all_group_messages: false` (T-03). In the shared group
Telegram delivers only commands, @mentions of the bot, and replies to the bot's own
messages; ordinary chatter between Alex and Olga never reaches it. That is the intended
topology: **drills happen in DMs, the group is for commands and announcements.**

Consequences you should not be surprised by:

- In a DM the bot echoes everything.
- In the group the bot answers only when addressed (`@babciobot ...`, or a reply to it) and
  the reply points back to the DM. Silence in the group is correct, not a bug.
- The "was I addressed?" check is re-done in code, so if privacy mode is ever switched off
  in BotFather the bot still does not turn into a group parrot.

## `/status` — the "is it alive" probe

Reports, in one message: uptime and start time; every configured chat id plus the id of the
chat you asked from (and a loud line if none are configured yet); each learner's anchor time
with its explicit timezone and the next firing; whether the SQLite database is reachable and
how many tables it has; the model ids currently in use; the log file path.

## How to update and restart (5 lines)

```bash
cd ~/Projects/babciobot                                   # 1. go to the repo
git pull && .venv/bin/pip install -e ".[dev]"             # 2. get the code (skip pip if no dep change)
$EDITOR config.toml && .venv/bin/python -m pytest tests/unit -q   # 3. edit knobs, prove nothing broke
launchctl kickstart -k gui/$(id -u)/com.babciobot.bot     # 4. restart the service  [PENDING FYR-184]
tail -f logs/babciobot.log                                # 5. watch it come back, then /status in Telegram
```

Line 4 needs the launchd plist from **FYR-184**; until it lands, restart by hand:
`Ctrl-C` the running process and `.venv/bin/python scripts/run_bot.py &`.

## Sessions — the state machine under the daily anchor (FYR-190)

A session is one anchor occurrence for one learner: it is *scheduled* when the day is
planned, *open* once the bot starts running it, and closes as *completed*, *timed_out*,
*missed* or *cancelled*. Every transition is a committed SQLite write, so a restart
rebuilds the picture with a SELECT rather than a replay, and `SessionMachine.sweep()` is
the single call boot catch-up (FYR-191) makes. The lifecycle is deliberately
pedagogy-agnostic — no cards, no boxes, no scoring — so that T-09's choice of learning
approach is not pre-empted; what a session *contains* arrives through
`babciobot.session.seam`. Diagram and reasoning: `docs/session-state-machine.md`; the
tables it writes: `docs/core-schema.md`.

## Benchmark — picking the correction and grading models (FYR-194)

`scripts/benchmark/` runs every shortlisted model over both jobs: correcting the
`data/golden/` sentences (FYR-193, including the controls that must be left untouched)
and grading writing scripts against the telc rubric. The rubric text, the writing
prompts, the criterion I lookup and the model list are committed under
`scripts/benchmark/data/` with `PROVENANCE.md` — grounding the grader in the published
rubric rather than model memory is the whole point, so those files are source, not
runtime, and the `.gitignore` is anchored to the repo root to keep them tracked. Usage:
`scripts/benchmark/README.md`.

## Test

```bash
.venv/bin/python -m pytest tests/unit -q          # offline: no API key, no token, Telegram mocked
.venv/bin/python -m pytest tests -m live -v       # live: needs OLLAMA_API_KEY + network
```

## Config knobs (changeable in ~30s, all in `config.toml`)

| Knob | Section | What it does |
| --- | --- | --- |
| `base_url` | `[llm]` | The OpenAI-compatible endpoint (escape hatch). |
| `timeout_seconds` | `[llm]` | Per-call timeout. |
| `max_retries` | `[llm]` | Retries for transport + JSON-validation failures. |
| `retry_backoff_seconds` | `[llm]` | Sleep between retries. |
| `env_path` | `[secrets]` | Where `OLLAMA_API_KEY` and `TELEGRAM_BOT_TOKEN` are loaded from. |
| `db_path` | `[storage]` | The SQLite database location. |
| `correction` / `grading` | `[models]` | Per-job model choice. |
| `token_env_var` | `[telegram]` | Name of the env/`.env` key holding the bot token. |
| `bot_username` | `[telegram]` | Used to detect @mentions in the group. |
| `poll_interval_seconds` / `poll_timeout_seconds` | `[telegram]` | Long-polling cadence. |
| `drop_pending_updates` | `[telegram]` | Discard the backlog on restart (no replayed drills). |
| `group` / `alex` / `olga` | `[chats]` | The three chat ids. `0` = not captured yet. |
| `display_name` | `[learners.*]` | How the bot addresses each learner. |
| `anchor_time` | `[learners.*]` | Daily session time, wall-clock (Alex 07:15, Olga 21:00). |
| `timezone` | `[learners.*]` | IANA zone for that anchor — explicit, never the Mac's locale. |
| `dir` / `level` / `max_bytes` / `backup_count` | `[logs]` | Rotating log files. |

There are deliberately **no word-count knobs**: TELC publishes no word count for the
writing task (T-11), so the state exam's 30-35 / 165-175 numbers are gone rather than
carried over wrong.

## Repo + secrets layout

- **Code**: `~/Projects/babciobot/` (GitHub-linked, outside the iCloud vault).
- **Secrets**: `~/Projects/babciobot/.env` (chmod 600, gitignored, never in the vault).
- **Logs**: `logs/babciobot.log`, rotating (gitignored).

> Still to come: the scheduler and per-learner session state (T-07 / FYR-189, FYR-190),
> and the launchd service that starts the bot on boot and restarts it on crash (FYR-184).
