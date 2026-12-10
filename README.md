# Night Watch — RUET CSE Fest 2K27 AI Hackathon (Mission 01)

A real-time bank fraud rule engine. It exposes `GET /health` and `POST /decide`, keeps each night's
state in memory, puts out-of-order and duplicate events back in order, and applies fraud rules that
arrive as spoken English.

The full design is in [docs/PLAN.md](docs/PLAN.md).

## How it works

```
POST /decide → validate (400s) → session + account checks → sequencer (409s, gap wait)
            → one drain task per night, strictly in seq order
                 ├─ SESSION_START / RULES_UPDATE → compile English rules via LLM chain (`NW_CHAIN`) → install atomically (or 422)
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
| `tools/compiler_eval.py` | compiler accuracy eval runner against `tests/compiler_eval/` |
| `tests/` | unit tests (core, features, traps, failover, Night 0 replay, edge cases) |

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
| `NW_CHAIN` | Gemini → Groq ×3 → OpenRouter → DeepSeek → Claude | providers tried in order (`provider:model`, comma-separated); a rate-limited or out-of-credit one is skipped and the next is used |
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`, `CEREBRAS_API_KEY`, `DEEPSEEK_API_KEY`, `ANTHROPIC_API_KEY` | – | keys for the providers in the chain; a missing key just skips that provider |
| `NW_PROVIDER` | `groq` | set to `anthropic` to move Claude to the front of `NW_CHAIN` |
| `NW_REASONING` | `low` | reasoning effort sent to Gemini (and `gpt-oss` models) |
| `NW_BATCH_SIZE` | `5` | max rules per parallel batch compile call |
| `NW_ATTEMPT_TIMEOUT` | `6.0` | seconds one provider attempt may take before trying the next |
| `NW_COOLDOWN_S` | `20` | how long a rate-limited provider is skipped when it sends no `Retry-After` |
| `NW_REQUEST_BUDGET` | `7.5` | seconds each request may take end to end |
| `NW_MAX_SESSIONS` / `NW_MAX_PENDING` | `5000` / `1000` | operational caps |
| `NW_MAX_BODY` | `262144` | request body limit in bytes |

## Tests

```bash
.venv/bin/python -m pytest -q tests                         # offline; uses a stub in place of the LLM
.venv/bin/python -m tools.replay problem_set/Night_Watch_Night_0.json --url http://127.0.0.1:8000
```

The offline Night 0 test replaces the LLM call with the ASTs published in Rule Language §1.7, so it checks
the pipeline, features and sequencer. The replay tool against a running server exercises the real compiler.

## Tech stack

Python, FastAPI, uvicorn, asyncio, Gemini, Groq, OpenRouter, DeepSeek (OpenAI-compatible APIs over HTTPX), and the Anthropic Python SDK. State is in memory.

## AI tools used

- **Gemini, Groq, OpenRouter, DeepSeek and Claude APIs** (a failover chain, `NW_CHAIN`) — at runtime, to compile each
  English rule text into the rule AST.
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
