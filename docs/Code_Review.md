# Night Watch — code review (implementation round)

**Reviews:** `main` @ `a3a7b17` (the full service, PRs #3–#4), against `docs/PLAN.md` v2 and the problem set.
**State when reviewed:** `python -m pytest -q` → **18 passed**. But note: the `anthropic` package is **not installed** in the dev env, and every test stubs `compiler.translator`. So **the real LLM compile path has never actually run** — see R-B1.

**How to read this:** each item has a severity and a `file:line`. **Blocker** = fix/verify before we deploy or it can cost many marks. **High/Med/Low** as usual. **Spec** = an interpretation to confirm with organizers (these already live in PLAN §6; this file re-flags them and adds two new ones). The R-numbers are so the next round can tick them off like C01–C16.

Overall: the implementation is **strong and faithful to the plan** — compute-then-commit, shared/shielded futures, in-flight dedupe, registry-as-source-of-truth, and the §5 trap list are all really there and tested. The risks below are mostly *operational* (the AI path) and *spec-interpretation*, not structural.

---

## Blockers — verify before deploy

### R-B1 · The live LLM call has never executed; its API shape is unverified
`app/rules/compiler.py:182-188` calls `client.messages.create(..., output_config={"effort": EFFORT})` with `MODEL = claude-opus-5-5`, SDK pinned `anthropic==2.19.0`.
- `anthropic` isn't installed locally, so `output_config` / `effort` have never been exercised. If that keyword shape is wrong for the pinned SDK, **every** `compile_text` raises → every ruleset is a compile failure → `SESSION_START` falls back to default-only and every `RULES_UPDATE` is 422. That silently forfeits most of **Rules (14) + Facts (18)**.
- **Do first (this is PLAN milestone T0+20m):** install `anthropic==2.19.0` on the real host, run one real `/decide SESSION_START` with the Night 0 rule, confirm a valid AST comes back, and measure latency. If `output_config`/`effort` is not a real param in this SDK, switch to the correct shape (e.g. plain `messages.create`, or the thinking/effort field the SDK actually exposes) **before** committing.
- **Also:** pick the provider and commit to it. If `NW_PROVIDER=groq`, `GROQ_API_KEY` must be set or `groq_translate` raises `KeyError`→`CompileFailed` on every call (`compiler.py:237`). Whichever we pick, add a one-line `/health`-style self-check that does a real compile at boot so we find this in seconds, not during grading.

### R-B2 · Decide and freeze the `received_at` fingerprint question *before* grading
`app/validation.py:243-245` — the idempotency fingerprint is the **whole payload including `received_at`**. See R-H1; promoting it here because a wrong call directly costs **Idempotency (9)** and can't be fixed after 10 PM.

---

## High

### R-H1 · Fingerprint includes `received_at` (PLAN §6 Q2, provisional)
`app/validation.py:245`. A duplicate delivery normally arrives at a *different* `received_at`. With it in the fingerprint, a legitimate retry gets `409 PAYLOAD_MISMATCH` instead of the stored answer → fails idempotency, and (worse) a `PAYLOAD_MISMATCH` on the grader's real seq can knock the night off its own-answer baseline.
- PS §7.2 says `received_at` is never used for ordering/timing — i.e. it's non-semantic delivery metadata. That is an argument to **exclude it** from "same payload".
- **Recommendation:** default to excluding `received_at` (strip it before `json.dumps` in `fingerprint`), keep the current behaviour behind a flag, and confirm against the exact wording of PS §6. There is no test today for *same logical event, different `received_at`* — add one either way.

### R-H2 · `MAX_DEPTH = 8` contradicts the spec/plan's "≤ 5"
`app/rules/compiler.py:39`. PLAN §4.8 and the §9.3 security claim both state depth is checked to be **≤ 5**; the validator allows 8. Being *more* permissive won't reject valid rules, so this isn't a scoring bug, but it makes the §9.3 statement false and diverges from RL §1.5. Set `MAX_DEPTH = 5` (or confirm RL's real limit and update the plan to match).

### R-H3 · Gap / out-of-order policy is provisional (PLAN §6 Q4) — 24 marks ride on it
`app/session.py:112-127`. The "one shared deadline from the earliest pending arrival" is an assumption. **Validated as implemented** (chained losses don't stack — `test_consecutive_losses_do_not_stack` and `test_duplicates_mismatch_gap_stale` pass), so no code change needed, but this is exactly the kind of thing the organizers should confirm because **Concurrency (12) + Out-of-order (12)** depend on it. Keep the email question open until answered.

---

## Medium

### R-M1 · The 8 s budget isn't enforced *around* a waiting request
`app/session.py:76-94`. `submit` does `await asyncio.shield(slot.future)` with no `wait_for(deadline)`. A request whose seq waits behind a slow earlier seq (e.g. a 5 s compile) can return **after** 8 s. It degrades safely — when its own turn comes `_run` settles `503 TIMEOUT` with no state change (`session.py:133-135`) — so money is untouched, but the HTTP response is late. Confirm the grader tolerates a late 503; if not, wrap the wait in `wait_for(remaining)` and return `TIMEOUT` promptly. Either way, make sure the replay load test actually surfaces the worst-case latency (it prints max latency — watch it).

### R-M2 · `sum:`/`max:` aggregation ignores its own path and hardcodes `amount`
`app/rules/features.py:146,148`. Every current `sum:`/`max:` feature *is* on `amount`, so it's correct today, but `distinct:` reads the path (`:149-144`) while `sum:`/`max:` don't — a latent trap if anyone adds `sum:<other>`. Either read the path from `agg` for all three, or assert at registry load that every `sum:`/`max:` feature's path is `amount`.

### R-M3 · "latest" means latest *in history order*, not latest *by `ts`*
`app/rules/features.py:153,157` and `counterparty.mins_since_beneficiary_add` at `:110`. History is appended in **commit (seq) order**, so under out-of-order delivery a higher-seq event with an earlier `ts` is treated as "later". For nights where seq order ≈ ts order this never shows, but `latest:`/`mins_since`/`mins_since_beneficiary_add` could disagree with a ts-based reading. Confirm the intended tie-break (seq vs ts) — it's a one-line sort if it needs to be ts.

### R-M4 · `explanation` head can disagree with the final decision
`app/pipeline.py:136-138` builds the head from `res.decision` (pre-capacity) while the body uses the possibly-overridden `decision` (HOLD→APPROVE at capacity). `explanation` isn't graded (PS §2), so this is cosmetic, but it reads oddly in logs/video. Use the final `decision` in the head too.

---

## Low / nits

- **R-L1** `requirements.txt` pins only runtime+pytest; `pytest-asyncio` is installed in the env but unlisted (tests use `asyncio.run`, so they pass without it — just don't let anyone start using `@pytest.mark.asyncio`). Consider a separate `requirements-dev.txt`.
- **R-L2** `_flat` (`features.py:161-171`) only exposes `amount`, `success`, `counterparty` to filters. That's all current filters need; add a short comment so the next filter author knows to extend it rather than silently get `missing`.
- **R-L3** The `MONEY` set is duplicated in `tools/replay.py:23` and `app/api_types.py:46-48`. Import one from the other so they can't drift.
- **R-L4** `Dockerfile` copies only `app/` (correct for serving) — just remember the replay tool/tests aren't in the image, so run replay from a checkout against the public URL, not from inside the container.
- **R-L5** Deploy hygiene is good (`render.yaml` autoDeploy:false, 1 instance, paid plan; Caddy body cap; non-root; docs disabled). Keep the **real** service name / domain out of every committed file (they currently use placeholders — good).
- **R-L6** Confirm `NW_EFFORT=low` is a value the chosen model/SDK accepts (ties into R-B1).

---

## Spec questions to keep open with organizers
Already in PLAN §6: **Q1** aggregation, **Q2** `received_at` in fingerprint (R-H1), **Q4** gap timeout (R-H3), **Q9** 8 s overrun (R-M1). Add two from this review: **depth limit** (R-H2) and **latest = seq-order vs ts-order** (R-M3). Each is isolated in one function already, which is exactly right.

---

## What's solid (don't touch)
- **Compute-then-commit** is clean: `process()` is pure, `commit()` is the only mutator, one-shot (`pipeline.py:166-185`). Ledger invariants hold in the tests.
- **Sequencer**: shared shielded future + in-flight compile dedupe means a duplicate arriving mid-compile shares one call (`test_duplicate_while_compiling_shares_one_compile`). Atomic session creation before any await.
- **Registry = single source of truth** with a completeness test (`test_registry_complete`); prompt, validator and feature engine all render from it.
- **Operators** match the §5 traps exactly: `lower()` not casefold, bool≠num, missing→false for everything but `is_missing`, empty-list semantics (`test_operators`).
- **Validation** rejects `bool`/float-as-int, requires `first_seen`, real-calendar dates, and 400s correctly don't take the seq's turn (`test_validation_and_unknowns`).
- **Groq fallback** is a smart latency/availability hedge given R-B1.

---

## Suggested next steps for the team
1. **P4:** do R-B1 on the real host **now** — it gates everything else. Report the real AST + latency back here.
2. **Team call on R-H1** (received_at) and **R-H2** (depth) — both are one-line changes, decide and apply.
3. Fold R-M2/M3/M4 into a cleanup branch; add the missing idempotency test from R-H1.
4. Update PLAN §6 with the two new open questions and send the organizer email if it hasn't gone yet.
