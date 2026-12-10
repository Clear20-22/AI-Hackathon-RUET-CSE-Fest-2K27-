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
