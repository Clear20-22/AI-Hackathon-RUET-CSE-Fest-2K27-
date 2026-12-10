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


async def llm_translate(text: str, deadline: float, hint: str = "") -> dict:
    """One Claude call. The timeout is the remaining request budget."""
    sem = _get_sem()
    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        raise CompileFailed("no budget")
    await asyncio.wait_for(sem.acquire(), timeout=remaining)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            raise CompileFailed("no budget")
        user = f"<rule_text>{text}</rule_text>"
        if hint:
            user += f"\n\nYour previous answer had a problem: {hint}. Fix it and output only the JSON object."
        import anthropic

        client = _get_client().with_options(timeout=remaining)
        try:
            resp = await client.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={"effort": EFFORT},
            )
        except anthropic.APIError as e:  # auth, billing, rate limit, timeout: retrying here does not help
            log.error("LLM call failed: %s", type(e).__name__)
            raise CompileFailed(type(e).__name__) from e
        if resp.stop_reason in ("max_tokens", "refusal"):
            raise ValueError(f"stop_reason {resp.stop_reason}")
        out = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return _parse_json(out)
    finally:
        sem.release()


GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("NW_GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_REASONING = os.environ.get("NW_GROQ_REASONING", "medium")
_groq_client = None


async def groq_translate(text: str, deadline: float, hint: str = "") -> dict:
    """One Groq call (OpenAI-compatible API). The timeout is the remaining request budget."""
    import httpx

    global _groq_client
    if _groq_client is None:
        _groq_client = httpx.AsyncClient()
    sem = _get_sem()
    remaining = deadline - time.monotonic()
    if remaining <= 0.2:
        raise CompileFailed("no budget")
    await asyncio.wait_for(sem.acquire(), timeout=remaining)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            raise CompileFailed("no budget")
        user = f"<rule_text>{text}</rule_text>"
        if hint:
            user += f"\n\nYour previous answer had a problem: {hint}. Fix it and output only the JSON object."
        payload: dict = {
            "model": GROQ_MODEL,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_completion_tokens": MAX_TOKENS,
            "response_format": {"type": "json_object"},
        }
        if GROQ_MODEL.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = GROQ_REASONING
        try:
            r = await _groq_client.post(
                GROQ_URL, json=payload, timeout=remaining,
                headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
            )
        except (httpx.HTTPError, KeyError) as e:
            log.error("Groq call failed: %s", type(e).__name__)
            raise CompileFailed(type(e).__name__) from e
        if r.status_code != 200:
            log.error("Groq HTTP %s", r.status_code)
            if r.status_code == 400:  # e.g. JSON mode validation failure: worth a retry
                raise ValueError("groq 400")
            raise CompileFailed(f"groq {r.status_code}")
        choice = r.json()["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ValueError("truncated")
        return _parse_json(choice["message"]["content"] or "")
    finally:
        sem.release()


PROVIDER = os.environ.get("NW_PROVIDER", "anthropic")
if PROVIDER == "groq":
    MODEL = GROQ_MODEL  # part of the cache key

# Replaceable for tests: async (text, deadline, hint) -> {"when","then","stop"}
Translator = Callable[[str, float, str], Awaitable[dict]]
translator: Translator = groq_translate if PROVIDER == "groq" else llm_translate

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


async def compile_ruleset(ruleset: Any, deadline: float) -> CompiledRuleset:
    if not _shape_ok(ruleset):
        raise CompileFailed("ruleset shape")
    enabled = [r for r in ruleset["rules"] if r["enabled"]]
    if len(enabled) > MAX_RULES or any(len(r["text"]) > MAX_TEXT for r in enabled):
        raise CompileFailed("ruleset too large")
    enabled.sort(key=lambda r: (r["priority"], r["id"]))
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
