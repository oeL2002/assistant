# assistant

Leo's personal services: calendar, tasks, memories, activity log, reminders, gym
log. One SQLite file, one set of domain functions, several doors:

| Door | Module |
|---|---|
| Claude over Telegram | `brain.py`, `tools.py`, `__main__.py` (`assistant`) |
| HTTP API for any agent | `api/` (`personal-api`); contract in `docs/openapi.json` |
| Gym page and `plan.ics` | `publish.py` |

Domain functions live in `plan.py`, `gym.py`, `activity.py`, `files.py`, `db.py`.
A rule belongs there, never in a door. `api/` must not import anything from an AI
provider; a test checks that.

See [ROADMAP.md](ROADMAP.md) for the planned evolution toward an
agent-independent personal services and intelligence platform.

After changing the API: `python -m assistant.api openapi > docs/openapi.json`.

Deployed to EliteDesk1 by the `Nixconfig` repo, which consumes this flake as an
input. Operation, tokens, rollback: `docs/personal-api.md` there. The first design
is in `~/reports/assistant-scope.md`.

## Develop

```sh
nix develop            # python + httpx + claude-agent-sdk + pytest + ruff + claude CLI
python -m pytest
ruff check .

# run locally against a real bot:
export TELEGRAM_BOT_TOKEN=...          # from @BotFather
export TELEGRAM_ALLOWED_CHAT_ID=...    # your own chat id (others ignored)
export CLAUDE_CODE_OAUTH_TOKEN=...     # or be logged in via the claude CLI
export ASSISTANT_DB=./assistant.db
python -m assistant
```

Secrets are read from `<NAME>_FILE` (a path) before `<NAME>`, so the systemd
service hands them in via `LoadCredential` without putting them in the env dump.

## Runtime requirements

- The `claude` CLI on PATH (the Agent SDK shells out to it).
- `CLAUDE_CODE_OAUTH_TOKEN` (or an interactive `claude` login).

## Deploy

Via `Nixconfig`: `modules/programms/assistant/assistant.nix` runs
`inputs.assistant.packages.<system>.default`. Bump with
`nix flake update assistant` in Nixconfig, then `deploy .#EliteDesk1`. For tight
iteration, point the input at this working tree:
`deploy .#EliteDesk1 --override-input assistant path:$HOME/Repos/assistant`.
