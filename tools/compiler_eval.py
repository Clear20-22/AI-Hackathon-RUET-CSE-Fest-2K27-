"""Measure rule-compiler accuracy on tests/compiler_eval/cases.json.

Usage (needs API keys in the environment, e.g. `set -a; . ./.env; set +a`):
  python -m tools.compiler_eval                              # default chain, one call per rule
  python -m tools.compiler_eval --model gemini:gemini-3.5-flash
  python -m tools.compiler_eval --batch                      # all cases in one call, like a ruleset
  python -m tools.compiler_eval --only not-group,empty-in    # a few cases
  python -m tools.compiler_eval --cases my_cases.json        # your own cases

Each case: {"id", "text", "when", "then": [decision, reason, freeze], "stop"}.
Use "undefined.*" as the fact for a concept the table does not define (any undefined.<words> matches).
all/any children are compared as sets. Every request spends free-tier quota: run small sets.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import time

from app.rules import compiler

DEFAULT = pathlib.Path(__file__).resolve().parents[1] / "tests" / "compiler_eval" / "cases.json"


def canon(c):
    if isinstance(c, dict):
        if "all" in c or "any" in c:
            k = "all" if "all" in c else "any"
            return {k: sorted((canon(x) for x in c[k]), key=lambda v: json.dumps(v, sort_keys=True))}
        if "not" in c:
            return {"not": canon(c["not"])}
        f = c.get("fact")
        if isinstance(f, str) and f.startswith("undefined."):
            f = "undefined.*"
        out = {"fact": f, "op": c.get("op")}
        if c.get("op") != "is_missing":
            out["value"] = c.get("value")
        return out
    return c


def same(a, b) -> bool:
    return json.dumps(canon(a), sort_keys=True, ensure_ascii=False) == json.dumps(canon(b), sort_keys=True, ensure_ascii=False)


def check(case, got) -> list[str]:
    errs = []
    if not same(case["when"], got["when"]):
        errs.append("when: " + json.dumps(got["when"], ensure_ascii=False))
    d, r, fr = case["then"]
    if (got["decision"], got["reason"], got["freeze"]) != (d, r, fr):
        errs.append(f"then: {got['decision']} {got['reason']} freeze={got['freeze']}")
    if got["stop"] != case["stop"]:
        errs.append(f"stop: {got['stop']}")
    return errs


async def main(a) -> int:
    cases = json.loads(pathlib.Path(a.cases).read_text())
    if a.only:
        keep = set(a.only.split(","))
        cases = [c for c in cases if c["id"] in keep]
    if a.model:
        compiler.CHAIN[:] = [tuple(a.model.split(":", 1))]
    ok = 0
    t_all = time.monotonic()
    if a.batch:
        t0 = time.monotonic()
        raws = await compiler.llm_translate_batch([c["text"] for c in cases], time.monotonic() + 60)
        print(f"batch call: {time.monotonic() - t0:.1f}s")
        results = []
        for c, raw in zip(cases, raws):
            try:
                results.append((c, compiler._merge(c["text"], raw), None))
            except Exception as e:
                results.append((c, None, e))
    else:
        results = []
        for c in cases:
            t0 = time.monotonic()
            try:
                got = await compiler._compile_text_uncached(c["text"], time.monotonic() + 7.5)
                results.append((c, got, None))
            except Exception as e:
                results.append((c, None, e))
            print(f"  {c['id']}: {time.monotonic() - t0:.1f}s")
            await asyncio.sleep(a.pause)
    for c, got, err in results:
        errs = [f"ERROR {type(err).__name__}: {err}"] if err else check(c, got)
        ok += not errs
        print(("MATCH " if not errs else "MISS  ") + c["id"])
        for e in errs:
            print("      " + e)
    print(f"\n{ok}/{len(cases)} correct; total {time.monotonic() - t_all:.1f}s; chain {compiler.CHAIN}")
    return 0 if ok == len(cases) else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--cases", default=str(DEFAULT))
    p.add_argument("--model", help="provider:model, e.g. groq:openai/gpt-oss-120b")
    p.add_argument("--only")
    p.add_argument("--batch", action="store_true")
    p.add_argument("--pause", type=float, default=0.5, help="seconds between calls (free-tier friendly)")
    raise SystemExit(asyncio.run(main(p.parse_args())))
