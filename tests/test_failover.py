import asyncio
import time

import pytest

from app.rules import compiler


@pytest.fixture
def chain(monkeypatch):
    monkeypatch.setattr(compiler, "CHAIN", [("groq", "a"), ("groq", "b"), ("openrouter", "c"), ("anthropic", "d")])
    monkeypatch.setattr(compiler, "_cooldown_until", {})
    calls = []

    def install(behaviour):
        async def fake_oai(provider, model, system, user, timeout):
            calls.append(model)
            r = behaviour[model]
            if isinstance(r, Exception):
                raise r
            return r

        async def fake_anth(model, system, user, timeout):
            return await fake_oai("anthropic", model, system, user, timeout)

        monkeypatch.setattr(compiler, "_call_openai_compat", fake_oai)
        monkeypatch.setattr(compiler, "_call_anthropic", fake_anth)
    return install, calls


def run(coro):
    return asyncio.run(coro)


def test_falls_through_to_next_provider_and_cools_down(chain):
    install, calls = chain
    install({"a": compiler._Unavailable("429", cooldown=30), "b": compiler._Unavailable("402", cooldown=600),
             "c": '{"ok": 1}', "d": '{"ok": 2}'})
    assert run(compiler.chain_call("s", "u", time.monotonic() + 5)) == {"ok": 1}
    assert calls == ["a", "b", "c"]
    calls.clear()
    # a and b are cooling down: go straight to c
    assert run(compiler.chain_call("s", "u", time.monotonic() + 5)) == {"ok": 1}
    assert calls == ["c"]


def test_all_cooling_retries_short_cooldowns(chain):
    install, calls = chain
    install({"a": '{"ok": "a"}', "b": '{"ok": "b"}', "c": '{"ok": "c"}', "d": '{"ok": "d"}'})
    now = time.monotonic()
    compiler._cooldown_until.update({("groq", "a"): now + 600, ("groq", "b"): now + 10,
                                     ("openrouter", "c"): now + 5, ("anthropic", "d"): now + 900})
    assert run(compiler.chain_call("s", "u", now + 5)) == {"ok": "c"}


def test_every_provider_down_is_a_compile_failure(chain):
    install, calls = chain
    install({m: compiler._Unavailable("down", cooldown=600) for m in "abcd"})
    with pytest.raises(compiler.CompileFailed):
        run(compiler.chain_call("s", "u", time.monotonic() + 5))


def test_batch_is_split_into_chunks(monkeypatch):
    seen = []

    async def fake_batch(texts, deadline):
        seen.append(len(texts))
        return [{"when": {"fact": "event.amount", "op": "gte", "value": 1},
                 "then": {"decision": "HOLD", "reason": "NONE", "freeze": False}, "stop": False} for _ in texts]

    monkeypatch.setattr(compiler, "batch_translator", fake_batch)
    monkeypatch.setattr(compiler, "BATCH_SIZE", 5)
    compiler._cache.clear()
    texts = [f"If the amount is 1 or more, hold it for the analysts with no fraud reason, and keep checking the rest. #{i}"
             for i in range(12)]
    run(compiler._prefill_batch(texts, time.monotonic() + 5))
    assert sorted(seen) == [2, 5, 5]
    assert all(compiler._cache_key(t) in compiler._cache for t in texts)
