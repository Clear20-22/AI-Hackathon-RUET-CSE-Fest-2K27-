# Mehedi's Review — Night Watch Build Plan

**Reviewed:** `PLAN.md` (Mission 01)  
**Reviewer:** Mehedi  
**Status:** Approve the overall architecture, with changes required before implementation.  
**Scope:** Cross-checked against `Night_Watch_Problem_Statement.pdf` (PS), `Night_Watch_Rule_Language.pdf` (RL), and `Night_Watch_Night_0.json`. The separate `rulebook.pdf` referenced in PLAN.md was not supplied for this review; its compliance claims need independent confirmation by the team.

## 1. Overall assessment

The plan is well thought out and is suitable for a four-hour backend-focused hackathon. I agree with FastAPI, a single async worker, independent per-session state, a deterministic banking/rule evaluator, a declarative feature registry, early deployment, and replay-based testing. Using an LLM only to translate rules rather than to decide each transaction is the right architectural separation.

However, I would not implement the plan exactly as written. A few compiler guardrails contradict the official language, partial compilation can install an incorrect ruleset, and the proposed timing and three-person division need tightening. These issues can affect several scoring dimensions simultaneously.

**Recommendation:** Keep the architecture. Fix the P0 items below first, then prioritize correctness tests over additional infrastructure. No frontend, ML training, or unrelated fraud logic is needed.

### Priority definitions

- **P0 — Must fix:** specification contradiction, major correctness risk, or likely blocker.
- **P1 — Should fix:** important robustness or test coverage improvement.
- **P2 — Optional:** useful only if the core implementation and deployment are already working.

## 2. P0 — Required changes

### C01. Do not reject deliberately mismatched fact/value types

**PLAN.md:** §4.8 guardrails (2), §9.4.  
**Source:** RL §1.4 (p. 5), §1.7 (p. 7).

The proposed compiler validator requires values to match the fact's expected type, e.g., `counterparty.is_new` must have a boolean. This is incorrect for this contest. The desk can deliberately say that a boolean fact equals the **number 1**, or a numeric fact equals the **string "7000"**. Such a condition is valid, but evaluates to false.

**Change:** Validate AST structure, operator syntax and value shape, not semantic type compatibility between fact and value. Preserve the exact explicit literal type, including enum-like strings that intentionally do not match the fact's domain. For numeric comparison operators the supplied comparison value must be an integer; for `in`/`not_in` it must be an array; for `contains_any` it must be an array of strings. Runtime type compatibility belongs in the evaluator.

Test:
- `counterparty.is_new eq 1` with actual `true` → false.
- `event.amount eq "7000"` with actual `7000` → false.
- `not` surrounding either mismatched leaf → true.
- `neq` with incompatible types → false, not true.
- `is_missing` on a present empty string → false.

### C02. Ruleset updates must be atomic; no partial ACK

**PLAN.md:** §6 Q3, §4.8.  
**Source:** RL §1.8 (p. 9).

The proposal to return ACK when some enabled rules compile and silently disable the others conflicts with the ruleset compilation failure behavior. This also risks incorrect decisions and missing facts on many subsequent events.

**Change:**
1. Compile all enabled rules into a temporary candidate ruleset.
2. Validate the complete candidate; publish it only on success.
3. If an enabled rule cannot be compiled, return `422 {"error":"COMPILATION_FAILED"}` and consume/cache that seq.
4. On failed `RULES_UPDATE`, keep the **entire previous ruleset**, including its default.
5. On failed `SESSION_START`, the session still exists with its configured accounts and incoming ruleset's default, but no compiled rules.
6. Disabled rules remain ignored; no LLM call is necessary for them. An empty enabled-rule set is a successful compilation.

A valid reference answer is always ACK, so invest in avoiding compilation failure, not hiding it. An intentionally unknown fact or unsupported feature window is **not** itself a compilation failure; represent it as missing.

### C03. Make the eight-second deadline an end-to-end budget

**PLAN.md:** §4.3, §4.8, §6 Q5, §9.1.  
**Source:** PS §5.1, §6.2, §12; RL §1.8.

A five-second model call plus another five-second retry already exceeds the total request limit. A global semaphore can also introduce queue delay, and a buffered event can have already spent 1.5 seconds waiting for a missing seq. The proposed seven-second compilation budget is therefore not safe as a fixed independent budget.

**Change:** Track a monotonic deadline from request arrival. Include queue wait, gap wait, compilation, validation, retry and response serialization in that budget. Leave a response margin; for example, aim to finish processing by approximately 7.0–7.5 seconds, then measure actual remote behavior.

- Give the compiler only the remaining budget; include semaphore acquisition and SDK retries in it.
- Configure SDK timeouts and automatic retries deliberately. Do not assume an HTTP timeout covers all retries.
- Retry only when time remains, preferably with a shorter bounded fallback.
- For rulesets with multiple rules, benchmark one batched structured-output call versus parallel per-rule calls. A batch can reduce network overhead and repeated context, but must still validate all rule outputs and have a bounded output size.
- Use asynchronous I/O and keep model calls off the transaction hot path.
- Prevent a timed-out/cancelled compilation from later publishing a ruleset or changing money state. Ensure all waiters eventually complete and future events continue.
- Test a slow rules update followed by a burst of buffered events; the later requests must not inherit an unlimited wait.

**Important:** The exact model identifiers, supported structured-output parameters, latency, and billing controls in the plan have not been verified here. Make the model configurable with an environment variable and run a real API smoke test using the production key and SDK immediately. Choose the fastest sufficiently accurate model from actual results, not from the model name alone. A coding-assistant subscription is not proof of runtime API access.

### C04. Use exact Unicode lowercasing, not casefold interchangeably

**PLAN.md:** §4.6.  
**Source:** RL §1.4.

`contains_any` uses Unicode NFC normalization and lowercasing. Python's `casefold()` is more aggressive than `lower()` and can produce different answers (e.g., German `ß` versus `ss`).

**Change:** Apply `unicodedata.normalize("NFC", value).lower()` to both sides, then perform literal substring matching. No trimming, transliteration, regex matching or additional normalization. Preserve case-sensitive exact comparison for `eq`, `neq`, `in` and `not_in`.

### C05. Replace over-restrictive compiler text checks

**PLAN.md:** §4.8 guardrails (3)–(5).  
**Source:** RL §1.7, §2.

The proposed checks requiring every number and quoted string in the sentence to appear in the AST can falsely reject valid rules. Numbers may describe enum values (e.g., age band `60+`), fixed feature definitions (e.g., small card payments at most 100), or text within a quoted literal. An undefined window also needs to remain undefined, not be rounded to a known feature.

**Change:** Make literal checks syntax-aware and use them as targeted verification or diagnostics, not blanket rejection rules. Extract explicit outcome, reason, freeze and stop phrases outside quoted literals, preserving apostrophe variants and outcome-first sentences. Cross-check thresholds and feature windows separately. Preserve literal case, spaces, Unicode and type. Keep unknown facts as missing.

Prefer a hybrid compiler:
- A small deterministic extractor for fixed outcome/reason/stop/freeze phrases.
- An LLM for semantic mapping and condition grouping.
- A strict AST structural validator plus targeted consistency checks.
- A deterministic evaluator that never executes generated code.

Use a static, compact prompt with the complete keyword definitions and representative examples. Never shorten the keyword descriptions so much that key, window, filter or include-current information is lost.

### C06. Resolve decision aggregation before coding, or isolate the assumption

**PLAN.md:** §4.6, §6 Q1.  
**Source:** RL §1.2; PS §8.2, §10.2.

The spec describes evaluation order, stop behavior, matched rules and freeze actions, but the supplied documents do not explicitly define the winner among conflicting matched decisions or whether repeated reasons are deduplicated / NONE removed. The proposed severity ordering is plausible, not confirmed.

**Change:** Ask the organizers immediately for all three details: winning decision, reason ordering/deduplication, and handling of NONE. Until answered, keep aggregation in a single pure function and document the assumption. Do not label the proposal as an official rule.

Build fixtures for:
- APPROVE + HOLD + DECLINE without stop.
- Two rules with the same reason.
- An APPROVE/NONE rule and a fraud rule.
- A matching stop rule with later enabled rules still contributing their facts.
- A matching DECLINE with freeze combined with another matching decision.

### C07. Fix the three-member work allocation

**PLAN.md:** §8.

The four-role plan is good, but its three-person fallback only allocates built-ins and operators. It leaves the largest scoring area — the historical feature registry and feature computation — without a clear owner.

**Suggested allocation for three people:**

| Member | Primary ownership | Deliverables |
|---|---|---|
| P1 — API & reliability | HTTP, validation, sequencer, idempotency, session isolation, replay tool | `main.py`, `validation.py`, `sequencer.py`, `tools/replay.py` |
| P2 — Banking & history | State model, ledger, holds, freeze, verdicts, built-ins, all historical features and registry | `session.py`, `pipeline.py`, `rules/features.py`, `rules/registry.py` |
| P3 — Compiler & evaluator | Compiler, prompt, AST validation, operators, aggregation, compiler tests; deployment with P1 | `rules/compiler.py`, `rules/evaluator.py`, `rules/prompt.md`, deployment config |

P2 has a heavy workload: P1/P3 should help write feature fixtures once their interfaces are stable. Assign one integration owner and one final deployment owner. Agree on shared types and signatures first, and keep branches small.

## 3. P1 — Reliability and implementation improvements

### C08. Make sequencer state transitions explicit

**PLAN.md:** §4.3, §6 Q2/Q4.

The general ordering design is sound. The implementation should distinguish `PENDING`, `PROCESSING`, `COMPLETED` and `SKIPPED` slots. A duplicate arriving while its original event is compiling must attach to the existing result, not trigger a second compile or mutate state.

- Use a short per-session lock to protect bookkeeping and a single drain task per session. Do not hold that lock while awaiting a missing event or an external model call.
- Ensure creating the session and accepting the initial event is atomic. A duplicate `SESSION_START`, including a failed one, must not reset balances or history.
- Use a shared future or shield individual waiters from cancellation; one disconnected duplicate must not cancel every waiter.
- Settle the cached response and advance seq exactly once. Reschedule the drain if work arrived while it was finishing.
- Store immutable copies of payload fingerprints and response bodies.
- Keep gap timing based on `loop.time()`. The proposed shared deadline for consecutive missing slots is reasonable for bounded latency, but the exact chained-gap behavior is not fully specified. Confirm with organizers, test both single and consecutive gaps, and isolate the policy.

**Fingerprint (Q2):** PS §6 describes duplicates as the same seq and same payload. PS §7.2 says no rule or pipeline step uses `received_at`; it does not explicitly exempt it from payload identity. Safest literal default is to compare the full parsed payload, including `received_at`, until organizers clarify. Keep the fingerprint policy in one function. Extra-field treatment and differences in JSON formatting should also have tests. Do not include raw whitespace or JSON key order in semantic comparison.

**Validation precedence:** Invalid events must not consume a slot or mutate session state. Test invalid duplicate variants separately; the official guarantee of one invalid problem per test means we should not invent a large precedence framework.

### C09. Clarify interfaces and response contracts

**PLAN.md:** §3, §4.1, §4.9.

`process()` and `compile_rule()` are written like synchronous functions although compilation is asynchronous. Agree on concrete interfaces before splitting the code:

```python
async def process(session, event, deadline) -> ApiResponse: ...
async def compile_ruleset(ruleset, deadline) -> CompiledRuleset: ...
def evaluate(ruleset, ctx) -> EvalResult: ...
def compute_fact(ctx, name): ...
```

Use a shared `ApiResponse(status, body)` type. Returning a plain dict from FastAPI alone always defaults to HTTP 200, so use `JSONResponse(status_code=..., content=...)` or equivalent for explicit 400/409/422. Do not allow default framework validation bodies to leak into responses.

Use an internal `MISSING` sentinel distinct from valid values. Convert it to JSON `null` when emitting graded facts. For money events always include a faithful explanation, even for early declines and credits. Make the response builder shared by every money pipeline branch.

### C10. Strengthen feature registry and test coverage

**PLAN.md:** §4.7, §5, §7.  
**Source:** RL §1.5–1.6 and §2 (pp. 10–15).

The registry approach is excellent. Make it the source of truth for supported feature names and metadata, and use the same definitions in the compiler prompt/validator and feature evaluator.

- Store original validated event history in seq order; append only after processing. Preserve declined and held events, early pipeline exits and pre-update history.
- Enforce event applicability: extra fields on an unrelated type should not accidentally make an inapplicable fact present (e.g., a `TRANSFER` with a stray merchant field must not act like a card transaction).
- Use the documented key exactly. Never infer `device_id` from a customer's previous login or `account_id` from a customer ID when the current event lacks the required key.
- Distinguish empty results (`0` for counts/sums; missing for designated max/latest/minutes-since features) from a missing current key.
- Enforce inclusive windows, exact integer floor for elapsed minutes, and include-current only for the six listed features. Do not append the current event first and accidentally count it twice.
- Read facts for **all enabled rules**, including a rule after a matched stop and any short-circuited condition branch.
- Memoize each fact within a single event evaluation. Precompute the ruleset's set of referenced facts at successful compilation. Do not cache dynamic fact values across transactions.
- Start with direct history scans; avoid premature database/index complexity. Profile first. Add indexes only if actual load tests show a bottleneck.
- Add a registry-completeness test against the full RL keyword table, expanding only the published windows. Similar names (e.g., `f.out_cnt_60m` and `f.out_count_30m`) are not interchangeable.

**Extra tests:** missing current key, exact time boundary and one second outside it, multiple customers sharing a device, multiple senders sharing a payee, latest memo missing despite an older memo being present, unknown feature with `is_missing` and `not`, and all three decisions appearing in history. Test `f.cust_amt_60m` with a LOGIN lacking amount and `f.dev_big_60m` with MFS events that lack a device.

### C11. Guard the ledger with simple invariants

**PLAN.md:** §4.5, §9.3.  
**Source:** PS §10.

The banking logic is mostly correct. Add invariant checks and a few high-value tests:

- Exact balance equals amount → allowed through to the rule engine.
- Decline leaves balance unchanged. HOLD reserves once; FRAUD releases once; LEGIT captures without subtracting again.
- Approved INTERNAL transfer credits the receiver exactly once. A held INTERNAL transfer credits only after LEGIT; FRAUD releases to sender.
- Frozen accounts can receive incoming funds, including approved INTERNAL transfers; no outgoing payments from frozen accounts.
- A FRAUD verdict on any processed transfer marks the payee, even if the original was APPROVE or DECLINE. A verdict referring to a future or unprocessed seq has no effect.
- Holds consume capacity based on the event's calendar date and hour, not receipt time. A verdict never replenishes it.
- Do not use floats for money. Available balances should never become negative through a valid outgoing decision.

Keep the final money effect, history append, cached response and seq advance logically atomic within the session. The catch-all exception strategy should not commit partially applied transfers or silently proceed with corrupted state. A generic 500 is a failed check, not a valid fallback.

### C12. Replay tool must reproduce delivery, not just sort events

**PLAN.md:** §7.  
**Source:** PS §14 and Night 0.

Night 0 lists seq 3 and 4 in sequence order in `deliveries`, but `waves[0].order` instructs delivery as **4, then 3**. The replay tool must honor wave/block metadata and launch concurrent HTTP calls. Awaiting seq 4 before sending seq 3 defeats the test.

- Use an async HTTP client, send the wave in the specified order with the intended stagger, then gather responses.
- Compare status and each graded field by original event identity; preserve array order and JSON type. Treat permitted missing/null `balance_after` and omitted/empty `facts` appropriately, while checking required fact keys and values on rule-engine events.
- Do not compare explanation wording exactly, but require a meaningful string on every money event.
- Use fresh session IDs for independent replays, keeping them consistent within a replay. A deliberate duplicate test must reuse the exact original identity.
- Produce a short report per dimension and event, with expected/actual differences, maximum response time and nonzero exit status on a mismatch.
- Do not send the expected body or scoring metadata to `/decide`; only the `event` object.

### C13. Expand the compiler test set using paraphrases, not only samples

**PLAN.md:** §7.

25 hand-written rules are a useful start, not proof of generalization. Hidden rules use new wording and thresholds.

Prioritize a compact set that covers every operator and every feature family; generate paraphrases with known expected ASTs (review them by hand), including outcome-first/outcome-last, typed mismatches, nested groups, negative numbers, quoted Bangla/English strings, unknown facts, empty groups and lists, and stop/continue.

Measure both canonical AST agreement and actual decisions/facts on representative histories. Semantically equivalent ASTs can differ structurally; raw exact-match accuracy alone is not the final score. Do not use a second LLM as the only correctness oracle.

### C14. Make compiler cache concurrency-safe and reproducible

**PLAN.md:** §4.8.

Cache only validated successful ASTs. Include a compiler schema/prompt/registry version in the cache key alongside exact rule text; never use rule ID as a semantic cache key. Reattach metadata from each current ruleset. Two simultaneous requests for the same text should share one in-flight compilation rather than paying twice.

If disk caching is retained, use atomic writes and load safely. An ephemeral filesystem is not durable storage. A cache improves repeatability on a hit; it does not guarantee identical outputs on independent cold calls. Keep runtime cache data separate from source control and final deployment artifacts.

### C15. Validate public-host assumptions before relying on them

**PLAN.md:** §6 Q6–Q8, §9.

I agree with a single long-running process/instance and HTTPS. Verify the final host actually has one worker, no sleeping/scale-to-zero, no automatic redeploy, and adequate uptime and API egress. A restart loses every in-memory active session; this is an accepted trade-off, not a recovery solution.

- Start `/health` early and perform an actual remote compiler call and Night 0 replay from the final host.
- Keep app, proxy and client timeout settings consistent with the grader's eight-second deadline.
- Treat body/session/ruleset limits as operational safeguards, not official input limits. Night 0 alone cannot establish safe maximum rule counts, text lengths, event sizes or retention time. Confirm limits or make them conservative and configurable; do not evict active sessions.
- A 30-minute completed-session TTL or two-hour idle TTL is an assumption; preserve completed response caches for the evaluation window when memory allows, since duplicate semantics are important. Do not evict merely to accommodate new traffic without tracking the resulting correctness risk.
- Do not require authentication or impose a per-IP limit unless organizers support it. Keep secrets out of logs and source control. Keep LLM cost controls, bounded input and concurrency, generic error handling and health monitoring, but avoid spending the contest implementing extensive custom infrastructure.
- Confirm API key/quota/credit availability and spend enforcement with the provider. Use a dedicated key and avoid logging the raw request or model secrets.
- Consider durable state (e.g., SQLite with atomic event commits) only if the core service is already green and the host offers a persistent volume. Do not add a second worker or distributed state system during the four-hour build without a demonstrated need.

### C16. Clarify strict validation without inventing extra restrictions

**PLAN.md:** §4.2.  
**Source:** PS §7.2–7.7, §8.4.

The required-field table is broadly correct. Check every nested block's type and each required nested key; distinguish missing/null from wrong type. Explicitly allow empty strings wherever the spec permits them, and don't trim strings. Use strict integer and boolean checks, and real calendar/time parsing.

The source states account ownership and timestamp relationships as input guarantees. Where the document doesn't prescribe an error for a violation, avoid adding unsupported business constraints. In particular, a future `ANALYST_VERDICT.ref_seq` must be accepted as ACK with no effect, not rejected simply because it refers to a future event. Validate the known account IDs for money events, including both sides of INTERNAL transfers.

## 4. Open-question recommendations (for §6)

| Question | Review recommendation |
|---|---|
| Q1 — Multiple matching rules | Ask organizers; keep severity ordering as a clearly labeled provisional assumption. |
| Q2 — `received_at` in fingerprint | Default to full semantic JSON equality until clarified; isolate policy. |
| Q3 — Partial compilation | Do not partially install. Use the official atomic 422 behavior. |
| Q4 — Gap timer | Monotonic real clock, bounded waiting, explicit skipped slots; confirm chained-gap semantics. |
| Q5 — Model | Test real credentials/model/schema now; select by measured correctness and full request latency. |
| Q6 — Host | Prefer an already accessible, persistent single-instance host. Deploy a health endpoint immediately. |
| Q7 — Uptime | PS requires through 12 Dec, 10 PM. The plan reports a later rulebook deadline of 14 Dec, 10 PM; follow the stricter deadline if confirmed. |
| Q8 — Safety caps | Use configurable conservative bounds; Night 0 and the stated burst size are not proofs of maximum ruleset size or session lifetime. |

## 5. Practical execution priorities

**Scoring:** Facts 18 + Rules 14 = 32 marks. Concurrency 12 + ordering 12 + idempotency 9 + isolation 6 = 39 marks. Ledger 10 + validation 7 = 17 marks. Consequences are the remaining 12 marks and depend on correct behavior, not extra fraud detection. The deterministic infrastructure is as important as the AI component.

I would keep the schedule but make each milestone an acceptance gate:

| Time (BST, 10 Dec) | Gate |
|---|---|
| 6:20 PM | Shared contracts, actual LLM credential/model smoke test, production `/health`, organizer questions sent. |
| 7:00 PM | Night 0 rule compilation plus a paraphrase works; latency checked from host; registry/ledger/sequencer interfaces in place. |
| 7:45 PM | Deterministic modules and core tests pass; begin integration even if optional features of the tooling are unfinished. |
| 8:15–8:30 PM | Night 0 replay passes locally and remotely, including the actual 4→3 arrival order. |
| 9:00 PM | High-value trap tests pass: multi-session, duplicate while compiling, timeout/stale, funds, hold capacity, rule update failure, facts/type semantics. |
| 9:15 PM | Code freeze target. No optional redesign. Fix only verified correctness blockers before the official lock. |
| 9:30 PM | Deploy final commit, rerun smoke and replay checks against HTTPS, verify secrets/config and restart policy. |
| 9:50 PM | Submit URL, repository and explanation video. Keep proof of submission and final commit. |

If time is tight, reduce nonessential infrastructure and polish first, not the official rules or required feature families. Keep the video concise: explain English-to-AST compilation, exact feature computation, concurrency/idempotency, and demonstrate the actual Night 0 result.

## 6. Final pre-submission acceptance checklist

- [ ] All P0 comments resolved or explicitly recorded as organizer-dependent assumptions.
- [ ] Both endpoints respond using exact HTTP status/body contracts.
- [ ] Night 0 produces HOLD, rule `R-ATO-03`, balance 65000 and the four expected facts.
- [ ] All published keyword families covered; unknown facts/windows remain missing.
- [ ] Deliberate typed mismatches compile and evaluate correctly; Unicode uses NFC + lower.
- [ ] Entire ruleset installs atomically; failed update keeps old rules, failed start retains default.
- [ ] Facts from all enabled rules are emitted, even after stop.
- [ ] Duplicate pending/processing/completed requests cause no second state mutation.
- [ ] Missing seq timeout, late copies, invalid-then-valid and concurrent sessions work.
- [ ] Ledger invariants, INTERNAL transfer, freeze, capacity and verdict tests pass.
- [ ] Production latency measured, including LLM queueing, gaps and retries; no request exceeds the grader budget in test runs.
- [ ] Model credentials, host uptime, final commit and deployment configuration verified.
- [ ] Missing participant rulebook and organizer clarifications checked by team.
- [ ] No hardcoded Night 0 answers or extra fraud policies; submission completed before 10 PM.

## 7. Final comment

I support proceeding with this plan after the critical corrections above. The best competitive advantage is not a more complicated AI system; it is an accurate compiler feeding a simple, deterministic engine that stays correct under every delivery pattern. We should aim to finish a working end-to-end service early and spend the remaining time on hidden-test-style cases rather than unnecessary architecture.

This is a design review, not a certification of implementation. No code, deployment, API latency, live model access or external participant rulebook has been verified in this review.
