# Tempo Agent

Lightweight AI agent framework for time-based repetitive tasks. Designed to run on low-memory machines (~60-80MB RAM idle).

## Features

- **Profiles** — groups/categories of activities you can enable/disable together (e.g. "Work", "Personal", "Experiments"). Active 24/7 by default.
- **Optional time window** — restrict a profile to specific hours/days if you want (e.g. "Work" only runs 9-18h Mon-Fri). Omit for always-on.
- **Activities** — LLM-powered automations with configurable triggers (cron, interval, manual, event)
- **CRUD** — manage profiles/activities via CLI or REST API
- **Multi-provider LLM** — OpenAI-compatible (OpenRouter, Groq, DeepInfra, Together, Ollama, …) or Anthropic native, configurable endpoint + API key
- **Tool system** — extensible registry, lazy-loaded to save memory
- **Hot reload** — changes to activities picked up without restart
- **Lightweight** — stdlib SQLite, no Redis/Celery, in-process scheduler

## Quickstart

```bash
# 1. Clone and install
git clone <repo-url> tempo-agent
cd tempo-agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. Configure
cp .env.example .env
# Edit .env with your LLM provider endpoint + API key

# 3. Initialize DB
python -m cli.main init

# 4. Create a profile (24/7 by default) and an activity
python -m cli.main profile add "Work"                            # 24/7
# Or with a time window:
#   python -m cli.main profile add "Work" --start 09:00 --end 18:00 --days 1,2,3,4,5

python -m cli.main activity add 1 "Tom tat email" \
    --prompt "Doc inbox va tom tat email quan trong" \
    --cron "0 7 * * 1-5" \
    --tools "read_file,write_file"

# Later, add a time window or remove it:
# python -m cli.main profile set-window 1 --start 09:00 --end 18:00
# python -m cli.main profile set-window 1 --clear

# 5. Run server (API + scheduler)
python main.py
```

Web UI & API served at `http://127.0.0.1:8000`. OpenAPI docs: `/api/docs`.

## Supported LLM providers

Set in `.env`:

| Provider    | `LLM_PROVIDER` | `LLM_API_BASE`                       |
|-------------|----------------|--------------------------------------|
| OpenAI      | `openai`       | `https://api.openai.com/v1`          |
| OpenRouter  | `openai`       | `https://openrouter.ai/api/v1`       |
| Groq        | `openai`       | `https://api.groq.com/openai/v1`     |
| Together    | `openai`       | `https://api.together.xyz/v1`        |
| DeepInfra   | `openai`       | `https://api.deepinfra.com/v1/openai`|
| Ollama      | `openai`       | `http://localhost:11434/v1`          |
| Anthropic   | `anthropic`    | `https://api.anthropic.com`          |

## Project structure

```
tempo-agent/
├── core/        # Config, SQLite DB layer, schema
├── agent/       # LLM client, tool registry, runner loop
├── scheduler/   # APScheduler engine + profile resolver
├── tools/       # Built-in tools (file, http, notify)
├── api/         # FastAPI routes + pydantic schemas
├── cli/         # Typer CLI
├── tests/       # pytest tests
├── main.py      # Entry point (API + scheduler)
└── Dockerfile   # Production container
```

## CLI cheatsheet

```bash
# Profiles
python -m cli.main profile list
python -m cli.main profile add NAME                                 # always-on
python -m cli.main profile add NAME --start 06:00 --end 09:00       # with time window
python -m cli.main profile set-window 1 --start 09:00 --end 18:00   # change window
python -m cli.main profile set-window 1 --clear                     # remove window (→ 24/7)
python -m cli.main profile toggle 1
python -m cli.main profile delete 1

# Activities
python -m cli.main activity list [--profile 1]
python -m cli.main activity add PROFILE_ID NAME --prompt "..." --cron "0 9 * * *" --tools "read_file,write_file"
python -m cli.main activity run 1          # manual run
python -m cli.main activity toggle 1
python -m cli.main activity delete 1

# Executions
python -m cli.main exec list [--activity 1] [--limit 20]
python -m cli.main exec show 1

# Tools
python -m cli.main tool list
```

## REST API

- `GET  /api/profiles` / `POST /api/profiles` / `PATCH /api/profiles/{id}` / `DELETE /api/profiles/{id}`
- `GET  /api/activities` / `POST /api/activities` / `PATCH /api/activities/{id}` / `DELETE /api/activities/{id}`
- `POST /api/activities/{id}/run` — run immediately (bypasses time window)
- `GET  /api/executions`
- `GET  /api/tools`

## Writing custom tools

```python
# tools/my_tool.py
from agent.tools import tool

@tool(
    name="my_tool",
    description="What this tool does",
    parameters={
        "type": "object",
        "properties": {"arg": {"type": "string"}},
        "required": ["arg"],
    },
)
def my_tool(arg: str) -> dict:
    return {"ok": True, "result": arg.upper()}
```

Then add the import in `agent/tools.py::load_builtin_tools()`.

## Memory footprint

Idle: ~60-80 MB RAM
- Python 3.11 base: ~15 MB
- FastAPI + uvicorn: ~30 MB
- APScheduler + httpx: ~15 MB
- SQLite stdlib: negligible

Agent execution: +100-200 MB per concurrent LLM request.

## Deploy

```bash
docker compose up -d
```

Memory limit set to 256 MB by default (see `docker-compose.yml`).

## License

MIT
