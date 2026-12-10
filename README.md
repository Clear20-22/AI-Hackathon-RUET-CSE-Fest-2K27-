# Night Watch — RUET CSE Fest 2K27 AI Hackathon (Mission 01)

A real-time bank fraud rule engine. It exposes `GET /health` and `POST /decide`, keeps each night's
state in memory, puts out-of-order and duplicate events back in order, and applies fraud rules that
arrive as spoken English.

The full design is in [docs/PLAN.md](docs/PLAN.md).

## How it works

```
POST /decide → validate (400s) → session + account checks → sequencer (409s, gap wait)
            → one drain task per night, strictly in seq order
                 ├─ SESSION_START / RULES_UPDATE → compile English rules with Claude → install atomically (or 422)
                 ├─ ANALYST_VERDICT → release or capture holds, mark fraud payees
                 └─ money events → PS §10.2 pipeline: money in → frozen → funds → rules → hold capacity → freeze → apply
```

- **AI is used for one job only:** turning each English rule into the JSON rule AST. No model call happens
  while a money event is being decided.
- Everything else is deterministic Python: validation, sequencing, ledger, holds, verdicts, feature engine.
- The keyword table lives in one registry (`app/rules/registry.py`) that drives both the feature engine and the
  compiler prompt.

## Layout

| Path | Contents |
|---|---|
| `app/main.py` | FastAPI app, HTTP layer |
| `app/validation.py` | request validation |
| `app/session.py` | per-night state and sequencer |
| `app/pipeline.py` | money pipeline, verdicts, compute-then-commit |
| `app/rules/` | registry, features, evaluator, outcome extractor, prompt, compiler |
| `tools/replay.py` | replays a night file against a URL and diffs every graded field |
| `tests/` | unit tests and the Night 0 replay |

## Setup and run

Requires Python 3.10+ (3.12 on the host).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # then put the real key in .env (never commit it)
export $(grep -v '^#' .env | xargs)
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Run **exactly one worker**: all state is in memory, in one process.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `NW_PROVIDER` | `anthropic` | rule compiler backend: `anthropic` (Claude) or `groq` |
| `ANTHROPIC_API_KEY` | – | Claude API key (when `NW_PROVIDER=anthropic`) |
| `GROQ_API_KEY` | – | Groq API key (when `NW_PROVIDER=groq`) |
| `NW_GROQ_MODEL` | `openai/gpt-oss-120b` | model used on Groq |
| `NW_MODEL` | `claude-opus-5-5` | model used by the rule compiler |
| `NW_EFFORT` | `low` | effort level for the compiler call |
| `NW_REQUEST_BUDGET` | `7.5` | seconds each request may take end to end |
| `NW_MAX_SESSIONS` / `NW_MAX_PENDING` | `5000` / `1000` | operational caps |
| `NW_MAX_BODY` | `262144` | request body limit in bytes |

## Tests

```bash
.venv/bin/python -m pytest -q tests                         # offline; uses a stub in place of Claude
.venv/bin/python -m tools.replay problem_set/Night_Watch_Night_0.json --url http://127.0.0.1:8000
```

The offline Night 0 test replaces the Claude call with the ASTs published in Rule Language §1.7, so it checks
the pipeline, features and sequencer. The replay tool against a running server exercises the real compiler.

## Tech stack

Python, FastAPI, uvicorn, asyncio, the Anthropic Python SDK, the Groq API (over HTTPX). State is in memory.

## AI tools used

- **Claude API (Anthropic)** or **Groq API** (selected with `NW_PROVIDER`) — at runtime, to compile each English
  rule text into the rule AST.
- **Claude Code** — AI coding assistant used by the team for planning, writing code and tests during the event.

## Credits

| Library | Use | License |
|---|---|---|
| [FastAPI](https://fastapi.tiangolo.com/) | HTTP framework | MIT |
| [Uvicorn](https://www.uvicorn.org/) | ASGI server | BSD-3-Clause |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) | Claude API client | MIT |
| [HTTPX](https://www.python-httpx.org/) | replay tool and tests | BSD-3-Clause |
| [pytest](https://pytest.org/) | tests | MIT |

Problem statement, rule language and Night 0 data: RUET CSE Fest 2K27 organizers (`problem_set/`).
