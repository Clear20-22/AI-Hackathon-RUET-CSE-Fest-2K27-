"""Rule compiler: English rule text -> validated AST, via Claude.

* Only the rule text is ever sent to the model (PLAN §9.4).
* The deterministic outcome extractor is authoritative for then/stop when it is sure.
* A structural validator is the hard gate; unknown names and number mismatches only trigger a retry.
* A ruleset is installed atomically by the caller; any failure raises CompileFailed.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable, Optional

from app.rules import outcome as outcome_mod
from app.rules.evaluator import CompiledRule, CompiledRuleset, collect_facts
from app.rules.prompt import SYSTEM_PROMPT
from app.rules.registry import is_acceptable_unknown, is_emitted, is_known

log = logging.getLogger("nightwatch.compiler")

COMPILER_VERSION = "cv1"
MODEL = os.environ.get("NW_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
MAX_TOKENS = int(os.environ.get("NW_MAX_TOKENS", "6000"))
LLM_CONCURRENCY = int(os.environ.get("NW_LLM_CONCURRENCY", "16"))
MAX_RULES = int(os.environ.get("NW_MAX_RULES", "100"))
MAX_TEXT = int(os.environ.get("NW_MAX_TEXT", "4000"))
MAX_UNCACHED_PER_HOUR = int(os.environ.get("NW_MAX_UNCACHED_PER_HOUR", "2000"))
RETRY_MIN_SECONDS = 2.5  # only retry when at least this much budget is left

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
MAX_DEPTH = 8


class CompileFailed(Exception):
    pass


# --------------------------------------------------------------------------- validation
def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _scalar(v: Any) -> bool:
    return v is None or isinstance(v, (str, bool, int, float))


def validate_cond(c: Any, depth: int = 1) -> Optional[str]:
    """Structural check only. Returns an error string or None."""
    if depth > MAX_DEPTH:
        return "too deep"
    if not isinstance(c, dict):
        return "condition is not an object"
    keys = set(c)
    if keys in ({"all"}, {"any"}):
        kids = c[next(iter(keys))]
        if not isinstance(kids, list):
            return "group is not a list"
        for k in kids:
            err = validate_cond(k, depth + 1)
            if err:
                return err
        return None
    if keys == {"not"}:
        return validate_cond(c["not"], depth + 1)
    if "fact" in keys and "op" in keys and keys <= {"fact", "op", "value"}:
        f, op = c["fact"], c["op"]
        if not isinstance(f, str) or not f:
            return "fact is not a string"
        if op not in OPS:
            return f"unknown op {op!r}"
        v = c.get("value")
        if op == "is_missing":
            return None
        if "value" not in c:
            return "missing value"
        if op in ("gt", "gte", "lt", "lte") and not _is_int(v):
            return f"{op} needs an integer"
        if op in ("in", "not_in") and not (isinstance(v, list) and all(_scalar(x) for x in v)):
            return f"{op} needs an array"
        if op == "contains_any" and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            return "contains_any needs an array of strings"
        if op in ("eq", "neq") and not _scalar(v):
            return f"{op} needs a scalar"
        return None
    return f"bad condition keys {sorted(keys)}"


def _unknown_names(when: Any) -> list[str]:
    names: list[str] = []
    collect_facts(when, names)
    return [n for n in names if not is_known(n) and not is_acceptable_unknown(n)]


_NUM = re.compile(r"(?<![\w.])-?\d+")
_QUOTED = re.compile(r'"[^"]*"|“[^”]*”')


def _numbers_in(c: Any, out: list[int]) -> None:
    if isinstance(c, dict):
        if "fact" in c:
            v = c.get("value")
            vals = v if isinstance(v, list) else [v]
            out.extend(x for x in vals if _is_int(x))
        else:
            for k in ("all", "any"):
                for x in c.get(k, []) or []:
                    _numbers_in(x, out)
            if "not" in c:
                _numbers_in(c["not"], out)


def _number_mismatch(text: str, when: Any) -> bool:
    """True if the AST uses an integer that does not appear in the text (retry trigger only)."""
    unquoted = _QUOTED.sub(" ", text)
    in_text = {int(m) for m in _NUM.findall(unquoted)}
    in_text |= {int(m) for m in _NUM.findall(text)}  # numbers inside quotes, e.g. "the string \"7000\""
    used: list[int] = []
    _numbers_in(when, used)
    return any(n not in in_text for n in used if n not in (0, 1, True, False))


# --------------------------------------------------------------------------- LLM
_client = None
_sem: Optional[asyncio.Semaphore] = None


def _get_client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.AsyncAnthropic(max_retries=0)
    return _client


def _get_sem() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(LLM_CONCURRENCY)
    return _sem


def _parse_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start : end + 1])
        raise


class _Unavailable(Exception):
    """Provider is rate-limited, out of credit, slow or down: try the next one in the chain."""

    def __init__(self, msg: str, cooldown: float | None = None):
        super().__init__(msg)
        self.cooldown = cooldown


def _cooldown_from(status: int, headers) -> float:
    """How long to skip a provider: honour Retry-After, else a default per status."""
    ra = headers.get("retry-after") if headers is not None else None
    try:
        if ra is not None:
            return min(max(float(ra), 1.0), 3600.0)
    except ValueError:
        pass
    if status in (401, 402, 403):  # no credit / bad key: won't fix itself soon
        return 600.0
    return COOLDOWN_S


OPENAI_COMPAT = {
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    "deepseek": ("https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1/chat/completions", "MISTRAL_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1/chat/completions", "CEREBRAS_API_KEY"),
}
DEFAULT_CHAIN = ("gemini:gemini-3.5-flash,groq:openai/gpt-oss-120b,groq:qwen/qwen3.8-27b,groq:openai/gpt-oss-20b,"
                 "openrouter:meta/muse-ember-1.1:free,deepseek:deepseek-flash,anthropic:claude-opus-5-5")
ATTEMPT_TIMEOUT = float(os.environ.get("NW_ATTEMPT_TIMEOUT", "6.0"))
BATCH_SIZE = int(os.environ.get("NW_BATCH_SIZE", "5"))  # rules per LLM call; chunks run in parallel  # cap per provider attempt
CHAIN = [tuple(x.strip().split(":", 1)) for x in os.environ.get("NW_CHAIN", DEFAULT_CHAIN).split(",") if ":" in x]
COOLDOWN_S = float(os.environ.get("NW_COOLDOWN_S", "20"))
REASONING = os.environ.get("NW_REASONING", "low")
_cooldown_until: dict[tuple, float] = {}
_http = None


async def _call_openai_compat(provider: str, model: str, system: str, user: str, timeout: float) -> str:
    import httpx

    global _http
    if _http is None:
        _http = httpx.AsyncClient()
    url, key_env = OPENAI_COMPAT[provider]
    key = os.environ.get(key_env)
    if not key:
        raise _Unavailable(f"{key_env} not set", cooldown=3600.0)
    payload: dict = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
    }
    if provider in ("groq", "gemini", "mistral"):
        payload["response_format"] = {"type": "json_object"}
    if provider == "gemini":
        payload["reasoning_effort"] = REASONING
        if model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = REASONING
    try:
        r = await _http.post(url, json=payload, timeout=timeout, headers={"Authorization": f"Bearer {key}"})
    except httpx.TimeoutException as e:
        raise _Unavailable("timeout", cooldown=5.0) from e
    except httpx.HTTPError as e:
        raise _Unavailable(type(e).__name__) from e
    if r.status_code in (401, 402, 403, 429) or r.status_code >= 500:
        raise _Unavailable(f"HTTP {r.status_code}", cooldown=_cooldown_from(r.status_code, r.headers))
    if r.status_code != 200:
        raise ValueError(f"HTTP {r.status_code}")
    choice = r.json()["choices"][0]
    if choice.get("finish_reason") == "length":
        raise ValueError("truncated")
    return choice["message"]["content"] or ""


async def _call_anthropic(model: str, system: str, user: str, timeout: float) -> str:
    import anthropic

    client = _get_client().with_options(timeout=timeout)
    try:
        resp = await client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config={"effort": EFFORT},
        )
    except anthropic.APITimeoutError as e:
        raise _Unavailable("timeout", cooldown=5.0) from e
    except anthropic.APIStatusError as e:  # billing, auth, rate limit, overload
        st = e.status_code
        cd = _cooldown_from(st, getattr(e.response, "headers", None))
        if st == 400 and "credit" in str(e).lower():
            cd = 600.0
        raise _Unavailable(f"HTTP {st}", cooldown=cd) from e
    except anthropic.APIError as e:
        raise _Unavailable(type(e).__name__) from e
    if resp.stop_reason in ("max_tokens", "refusal"):
        raise ValueError(f"stop_reason {resp.stop_reason}")
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


async def chain_call(system: str, user: str, deadline: float) -> Any:
    """Try each provider in NW_CHAIN; a rate-limited one is skipped for COOLDOWN_S."""
    sem = _get_sem()
    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        raise CompileFailed("no budget")
    await asyncio.wait_for(sem.acquire(), timeout=remaining)
    try:
        tried = 0
        now = time.monotonic()
        ready = [p for p in CHAIN if _cooldown_until.get(p, 0) <= now]
        # If everything is cooling down, still retry short (rate-limit) cooldowns, soonest first.
        short = sorted((p for p in CHAIN if now < _cooldown_until.get(p, 0) <= now + 60),
                       key=lambda p: _cooldown_until[p])
        for prov in ready + short:
            remaining = deadline - time.monotonic()
            if remaining <= 0.3:
                break
            tried += 1
            provider, model = prov
            attempt = min(remaining, ATTEMPT_TIMEOUT)
            try:
                if provider == "anthropic":
                    out = await _call_anthropic(model, system, user, attempt)
                else:
                    out = await _call_openai_compat(provider, model, system, user, attempt)
            except _Unavailable as e:
                cd = e.cooldown if e.cooldown is not None else COOLDOWN_S
                log.warning("provider %s:%s unavailable (%s); skip %.0fs, trying next", provider, model, e, cd)
                _cooldown_until[prov] = time.monotonic() + cd
                continue
            return _parse_json(out)
        raise CompileFailed(f"no provider available (tried {tried})")
    finally:
        sem.release()


def _user_single(text: str, hint: str) -> str:
    user = f"<rule_text>{text}</rule_text>"
    if hint:
        user += f"\n\nYour previous answer had a problem: {hint}. Fix it and output only the JSON object."
    return user


async def llm_translate(text: str, deadline: float, hint: str = "") -> dict:
    return await chain_call(SYSTEM_PROMPT, _user_single(text, hint), deadline)


BATCH_NOTE = (
    "\n\nBATCH MODE: you will get several rules, each in <rule_text id=\"N\">. Translate each one independently. "
    'Output exactly one JSON object: {"rules": [{"id": N, "when": ..., "then": {...}, "stop": ...}, ...]} '
    "with one entry per rule, same ids."
)


async def llm_translate_batch(texts: list[str], deadline: float) -> list[Any]:
    user = "\n".join(f'<rule_text id="{i}">{t}</rule_text>' for i, t in enumerate(texts))
    out = await chain_call(SYSTEM_PROMPT + BATCH_NOTE, user, deadline)
    items = out.get("rules") if isinstance(out, dict) else out
    res: list[Any] = [None] * len(texts)
    if isinstance(items, list):
        for pos, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            i = it.get("id", pos)
            if isinstance(i, str) and i.isdigit():
                i = int(i)
            if isinstance(i, int) and 0 <= i < len(texts) and res[i] is None:
                res[i] = it
    return res


PROVIDER = os.environ.get("NW_PROVIDER", "groq")
if PROVIDER == "anthropic":
    CHAIN = [("anthropic", MODEL)] + [c for c in CHAIN if c[0] != "anthropic"]
MODEL = "|".join(f"{p}:{m}" for p, m in CHAIN)  # part of the cache key

# Replaceable for tests: async (text, deadline, hint) -> {"when","then","stop"}
Translator = Callable[[str, float, str], Awaitable[dict]]
translator: Translator = llm_translate
# async (texts, deadline) -> list of raw answers (None where missing); None disables batching
batch_translator: Optional[Callable[[list, float], Awaitable[list]]] = llm_translate_batch

# --------------------------------------------------------------------------- per-text compile + cache
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}
_uncached_log: list[float] = []


def _cache_key(text: str) -> str:
    return hashlib.sha256(f"{COMPILER_VERSION}\0{MODEL}\0{text}".encode()).hexdigest()


def _merge(text: str, raw: Any) -> dict:
    """Validate an LLM answer and apply the deterministic outcome. Raises ValueError."""
    if not isinstance(raw, dict) or "when" not in raw:
        raise ValueError("answer has no 'when'")
    err = validate_cond(raw["when"])
    if err:
        raise ValueError(err)
    then = raw.get("then") if isinstance(raw.get("then"), dict) else {}
    ext = outcome_mod.extract(text)
    decision = ext.decision or then.get("decision")
    reason = ext.reason or then.get("reason")
    if ext.decision is not None:
        freeze = bool(ext.freeze)
    else:
        freeze = bool(then.get("freeze")) and decision == "DECLINE"
    stop = ext.stop if ext.stop is not None else raw.get("stop")
    if decision not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
        raise ValueError("bad outcome")
    if ext.decision is None or ext.reason is None or ext.stop is None:
        log.warning("outcome extractor unsure; used LLM outcome for part of: %.80s", text)
    return {"when": raw["when"], "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


async def _compile_text_uncached(text: str, deadline: float) -> dict:
    now = time.time()
    while _uncached_log and _uncached_log[0] < now - 3600:
        _uncached_log.pop(0)
    if len(_uncached_log) >= MAX_UNCACHED_PER_HOUR:
        raise CompileFailed("uncached compile cap reached")
    _uncached_log.append(now)

    hint = ""
    best: Optional[dict] = None
    for attempt in range(3):
        if attempt > 0 and deadline - time.monotonic() < RETRY_MIN_SECONDS:
            break
        try:
            raw = await translator(text, deadline, hint)
            merged = _merge(text, raw)
        except (CompileFailed, asyncio.TimeoutError):
            raise
        except Exception as e:  # bad JSON / structure: retry if budget allows
            log.warning("compile attempt %d failed: %s", attempt + 1, type(e).__name__)
            hint = f"invalid output ({e})"
            continue
        best = merged
        unknown = _unknown_names(merged["when"])
        if unknown:
            hint = f"these fact names are not keywords of the table: {unknown}. Use a table keyword, or undefined.<words> for something the table does not define"
            continue
        if _number_mismatch(text, merged["when"]):
            hint = "a number in your condition does not appear in the text; copy numbers exactly"
            continue
        return merged
    if best is None:
        raise CompileFailed("no valid translation")
    return best  # structurally valid; diagnostics are retry triggers only


async def compile_text(text: str, deadline: float) -> dict:
    key = _cache_key(text)
    hit = _cache.get(key)
    if hit is not None:
        return hit
    fut = _inflight.get(key)
    if fut is None:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())  # mark exceptions as retrieved
        _inflight[key] = fut

        async def run():
            try:
                res = await _compile_text_uncached(text, deadline)
                _cache[key] = res
                fut.set_result(res)
            except BaseException as e:  # noqa: BLE001 - propagate to every waiter
                if not fut.done():
                    fut.set_exception(e if isinstance(e, Exception) else CompileFailed("cancelled"))
            finally:
                _inflight.pop(key, None)

        asyncio.ensure_future(run())
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CompileFailed("no budget")
    return await asyncio.wait_for(asyncio.shield(fut), timeout=remaining)


# --------------------------------------------------------------------------- ruleset
def _shape_ok(ruleset: Any) -> bool:
    if not isinstance(ruleset, dict):
        return False
    d = ruleset.get("default")
    if not isinstance(d, dict) or d.get("decision") not in DECISIONS or d.get("reason") not in REASONS:
        return False
    rules = ruleset.get("rules")
    if not isinstance(rules, list):
        return False
    for r in rules:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str) or not _is_int(r.get("priority")):
            return False
        if not isinstance(r.get("enabled"), bool) or not isinstance(r.get("text"), str):
            return False
    return True


def default_only(ruleset: Any) -> CompiledRuleset:
    """The ruleset's default with no rules (after a failed SESSION_START, RL §1.8)."""
    d = ruleset.get("default") if isinstance(ruleset, dict) else None
    if isinstance(d, dict) and d.get("decision") in DECISIONS and d.get("reason") in REASONS:
        return CompiledRuleset(ruleset.get("version"), d["decision"], d["reason"])
    return CompiledRuleset(None, "APPROVE", "NONE")


async def _prefill_batch(texts: list[str], deadline: float) -> None:
    """Translate all uncached texts in ONE call and cache the clean answers.
    Anything missing or doubtful is left to the per-rule path (which retries)."""
    todo = []
    for t in dict.fromkeys(texts):
        k = _cache_key(t)
        if k not in _cache and k not in _inflight:
            todo.append(t)
    if len(todo) < 2 or batch_translator is None:
        return
    chunks = [todo[i:i + BATCH_SIZE] for i in range(0, len(todo), BATCH_SIZE)]

    async def one(chunk):
        try:
            return await batch_translator(chunk, deadline)
        except Exception as e:  # fall back to per-rule calls
            log.warning("batch compile failed: %s", type(e).__name__)
            return [None] * len(chunk)

    answers = [a for res in await asyncio.gather(*(one(c) for c in chunks)) for a in res]
    for t, raw in zip(todo, answers):
        if raw is None:
            continue
        try:
            merged = _merge(t, raw)
        except Exception:
            continue
        if _unknown_names(merged["when"]) or _number_mismatch(t, merged["when"]):
            continue
        _cache[_cache_key(t)] = merged


async def compile_ruleset(ruleset: Any, deadline: float) -> CompiledRuleset:
    if not _shape_ok(ruleset):
        raise CompileFailed("ruleset shape")
    enabled = [r for r in ruleset["rules"] if r["enabled"]]
    if len(enabled) > MAX_RULES or any(len(r["text"]) > MAX_TEXT for r in enabled):
        raise CompileFailed("ruleset too large")
    enabled.sort(key=lambda r: (r["priority"], r["id"]))
    await _prefill_batch([r["text"] for r in enabled], deadline)
    try:
        results = await asyncio.gather(*(compile_text(r["text"], deadline) for r in enabled))
    except CompileFailed:
        raise
    except Exception as e:
        raise CompileFailed(f"{type(e).__name__}") from e
    rules = []
    facts: list[str] = []
    for r, c in zip(enabled, results):
        rules.append(CompiledRule(r["id"], r["priority"], c["when"], c["decision"], c["reason"], c["freeze"], c["stop"]))
        collect_facts(c["when"], facts)
    d = ruleset["default"]
    emitted = [f for f in facts if is_emitted(f)]
    return CompiledRuleset(ruleset.get("version"), d["decision"], d["reason"], rules, emitted)
