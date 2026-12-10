# Rule-compiler accuracy: what we did, what to explore

Facts (18) and Rules (14) marks depend on each English rule compiling to the exact AST. This page lists what is
in place, how to measure it, and ideas for anyone with spare time.

## How to measure

```bash
set -a; . ./.env; set +a                     # keys stay in .env (git-ignored)
python -m tools.compiler_eval --batch --model gemini:gemini-3.5-flash
python -m tools.compiler_eval --batch --model groq:openai/gpt-oss-120b --only not-group,payers-exclude
python -m tools.compiler_eval --cases my_cases.json
```

- Cases live in `tests/compiler_eval/cases.json`: `id`, `text`, expected `when`, `then` = [decision, reason, freeze],
  `stop`. Use `"undefined.*"` as the fact for a concept the table does not define.
- **Every run spends free-tier quota.** Groq allows about 8k tokens per minute per model; keep batches to about 5 rules
  and wait about 40 s between Groq runs. Do not use OpenRouter for experiments (50 requests per day, kept for grading).
- To add cases, put them in **your own file** (for example `tests/compiler_eval/cases_akram.json`) so nobody's
  edits conflict, and run it with `--cases`. Write the expected AST from RL §1.7 and the keyword table by hand,
  never from a model's answer.

## Results so far (10 Dec, about 9:20 PM)

| Model | Cases | Result | Time per call |
|---|---|---|---|
| `gemini:gemini-3.5-flash` | 16 in one batch | 16/16 | 5.0 s (one run; a later run timed out at 6 s) |
| `groq:openai/gpt-oss-120b` | 2 batches of 5 | 9/10 → **10/10 after the prompt fix** | 4–5 s |
| Night 0 rules (Gemini, Groq, OpenRouter muse-ember) | 3 | 3/3 each | 1–6 s |

**Known risk:** under heavy use the free tiers throttle. During testing a 16-rule ruleset failed completely
(Gemini timed out, Groq returned 429) because our own eval runs had used up the minute's quota.

## What is in place

1. **Deterministic outcome extractor** (`app/rules/outcome.py`): decision, reason, freeze and stop come from the
   fixed outcome words, not from the model. Fixed tonight: "both of these hold:" was being read as a HOLD decision.
2. **Structural validator** plus retry hints for unknown fact names and numbers that are not in the text.
3. **Prompt** rendered from the registry, with the RL conventions, two worked examples, and explicit notes on
   the feature pairs that differ only in whether the current event counts (`f.senders_to_cp_60m` vs
   `f.payers_60m`, `f.out_sum_30m_inc` vs `f.out_sum_30m`).
4. **Batching:** a ruleset is compiled in chunks of `NW_BATCH_SIZE` (5) rules, in parallel; anything doubtful is
   recompiled one rule at a time.
5. **Failover chain** across Gemini, Groq, OpenRouter, DeepSeek and Claude (`NW_CHAIN`).

## Ideas to explore (pick one, say in the group which one)

| Idea | Expected gain | Cost / risk |
|---|---|---|
| **More eval cases** per feature family, especially wording that names a feature by its meaning only | Finds prompt gaps before the grader does | Quota per run |
| **Consensus:** compile with two providers in parallel, accept when the canonical ASTs agree, ask a third on disagreement | Catches one-off model mistakes | Twice the quota; slower on disagreement |
| **Quoted-literal check:** every `"..."` in the text must appear as a string value in the AST, else retry | Catches dropped or altered literals | Cheap; careful with `the string "7000"` cases |
| **Feature-name check by wording:** if the text says "not counting this one" / "this transfer included", verify the chosen feature's `current` flag | Fixes the exact mistake we saw | Heuristic, may misfire |
| **Smaller chunks** (`NW_BATCH_SIZE=3`) when providers are slow | Faster calls, fewer timeouts | More calls |
| Try other Gemini models (`gemini-3.8-flash`, `gemini-flash-latest`) when they stop returning 503 | Maybe better accuracy | Measure first |

Report any miss as a GitHub issue with the case id, the model and the wrong AST.
