# Night Watch: end-to-end build plan (Mission 01)

**Status:** draft for team review. Please comment on the PR, especially on [§6 Open questions](#6-open-questions-decide-before-coding).
**Hard deadline:** submissions lock **10:00 PM BST, 10 Dec 2026**. We aim to stop coding at 9:15 PM.
**Sources:** `problem_set/Night_Watch_Problem_Statement.pdf` (PS), `problem_set/Night_Watch_Rule_Language.pdf` (RL), `rulebook.pdf`, `problem_set/Night_Watch_Night_0.json`. Section references like PS §10.2 point into these files.

---

## 1. TL;DR

- **One Python service**: FastAPI + uvicorn, **one process, one worker**, asyncio, all state in memory, one state object per `session_id`.
- **AI does one job: compile.** Claude turns each English rule text into the JSON rule AST of RL §1. It runs only on `SESSION_START` and `RULES_UPDATE`. Deterministic checks verify every AST it returns, and results are cached by text. **No LLM call is made while deciding a money event.** Our own evaluator decides those.
- **Everything else is ordinary deterministic code**: validation, the seq sequencer (out-of-order delivery, duplicates, gap timeout, stale seqs), ledger, holds, freezes, analyst verdicts, and a declarative feature registry.
- **Acceptance test:** a replay tool that plays `Night_Watch_Night_0.json` plus our own trap nights against a base URL and diffs every graded field.
- **Deploy a `/health` hello-world in the first 20 minutes**, then redeploy continuously.

---

## 2. What the grader does

| Item | Value |
|---|---|
| Endpoints | `GET /health` returns 200 `{"status":"ok"}` (must be ready within 90 s). `POST /decide` takes one event and returns one JSON response. |
| Per-request timeout | **8 s**, including any time we hold the request back while waiting for missing seqs, and any rule compiling. |
| Gap timeout | `config.gap_timeout_ms` (1500 ms in every night) |
| Out-of-order stagger | at most 100 ms inside an ooo wave |
| Late copy of a dropped event | arrives at least 4 s after its slot was given up, and gets `409 STALE_SEQ` |
| Load | several nights in parallel, bursts of about 30 requests |
| Graded per response | HTTP status / error code, `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, every key in `facts` |
| Not graded | `explanation` (but it is required on money events), unknown fact names, extra fields |
| Scoring | Facts 18 · Rules 14 · Concurrency 12 · Out-of-order 12 · Taka 12 · Ledger 10 · Idempotency 9 · Validation 7 · Isolation 6 |

"Graded against your own night" (PS §11) means one mistake is not counted again on every later event. Each event is checked against what a correct service would answer given our earlier answers.

---

## 3. Architecture

```
POST /decide (raw bytes)
  │
  ├─ 1. parse + validate ──────────────► 400 {MALFORMED_JSON | MISSING_FIELD | INVALID_FIELD | UNKNOWN_TYPE}
  ├─ 2. session lookup ────────────────► 400 UNKNOWN_SESSION   (SESSION_START creates the session)
  ├─ 3. account check ─────────────────► 400 UNKNOWN_ACCOUNT
  ├─ 4. Sequencer.submit(event) ──┬────► stored response      (duplicate, same payload)
  │                               ├────► 409 PAYLOAD_MISMATCH (same seq, different payload)
  │                               ├────► 409 STALE_SEQ        (slot already given up / passed)
  │                               └────► buffer + await future
  │
  └─ Drain loop (per session, strictly in seq order)
        ├─ SESSION_START / RULES_UPDATE ─► compile ruleset ─► ACK (or 422, see §6 Q3)
        ├─ ANALYST_VERDICT ──────────────► apply verdict effects ─► ACK
        ├─ other non-money events ───────► ACK
        └─ money events ─────────────────► pipeline (PS §10.2 steps 1–7)
        then: append to history, store response under seq, resolve futures
```

### Module layout

```
app/
  main.py            FastAPI app: /health, /decide (reads the raw body, so FastAPI never returns its own 422)
  validation.py      per-type schema checks that produce the 400 codes
  sequencer.py       per-session ordering, dedupe, gap timer, stale detection
  session.py         SessionState (config, accounts, ruleset, history, holds, responses)
  pipeline.py        money pipeline + analyst verdicts + response builder + explanation
  rules/
    registry.py      keyword table: event paths, built-in facts, features (declarative)
    features.py      feature computation over history
    evaluator.py     operators, all/any/not, rule ordering, decision aggregation
    compiler.py      Claude call, guardrails, cache
    prompt.md        system prompt: grammar, RL §1.7 conventions, full keyword table, worked examples
tools/
  replay.py          plays a night file against a base URL and diffs every graded field
tests/
  nights/            our own trap nights, in the Night 0 file format
  compiler_eval/     rule text → expected AST cases + runner
  test_*.py          unit tests (operators, features, validation, sequencer, pipeline)
```

### Interfaces we agree on now, so people can build in parallel

```python
validate(raw: bytes) -> Event | ApiError                   # stateless checks
Session.submit(event: Event) -> Awaitable[Response]        # sequencer entry point
process(session: Session, event: Event) -> Response        # called by the drain loop, in seq order
compile_rule(text: str) -> CompiledRule | CompileError     # async, cached
evaluate(ruleset, ctx: FactContext) -> EvalResult          # decision, reasons, matched ids, freeze, facts
FactContext(session, event).get(name) -> value | MISSING   # event.* paths, built-ins, f.* features
```

---

## 4. Module specs

### 4.1 HTTP layer (`main.py`)
- Read `await request.body()` and parse it ourselves. Do not let FastAPI or pydantic validate the request: its automatic 422 is a wrong answer here.
- Treat a body that is not JSON, or JSON that is not an object, as `MALFORMED_JSON`. Also reject `NaN`/`Infinity` (`json.loads(parse_constant=...)`).
- Error body: exactly `{"error": "<CODE>"}`, with status 400, 409 or 422.
- Return responses as plain dicts. Omit `facts` when the event did not reach the rule engine, and omit `balance_after` on non-money events.

### 4.2 Validation (`validation.py`)
Each invalid test event has **exactly one** problem, so the order of checks barely matters. A 400 changes no state, is not stored, and **does not take the seq's turn**.

Type rules:
- Integers must be JSON ints. **Reject `bool`** (Python's `isinstance(True, int)` is `True`) and reject floats such as `15000.0`.
- `amount` must be > 0. `seq` must be ≥ 1. Balances and day counts must be ≥ 0.
- Timestamps must match `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$` **and** parse as a real date (Feb 30 is invalid).
- `first_seen` must match `^\d{4}-\d{2}-\d{2}$` and be a real date, or be `null`. Its **key is required**.

`MISSING_FIELD` means the field is absent **or `null`**. There are two exceptions:
- `memo` may be absent or `null`.
- `counterparty.first_seen` may be `null`, but the key must be present.

| type | required fields besides the envelope (`session_id`, `seq`, `type`, `ts`, `received_at`) |
|---|---|
| ANALYST_VERDICT | `ref_seq` int, `verdict` ∈ {FRAUD, LEGIT} |
| BENEFICIARY_ADD | `customer`, `beneficiary{account_id, bank, name}` |
| BILL_PAY | `customer`, `account_id`, `amount`, `biller_category` |
| CARD_TXN | `customer`, `account_id`, `amount`, `card_id`, `merchant{id, category, country}`, `entry_mode` ∈ {ONLINE, POS} |
| DEVICE_CHANGE | `customer`, `old_device_id`, `new_device_id` |
| LOGIN | `customer`, `device_id`, `geo`, `success` (bool) |
| MFS_CASHOUT | `customer`, `account_id`, `amount`, `agent_id`, `geo`, `memo`? |
| PASSWORD_RESET | `customer`, `device_id`, `method` |
| REMITTANCE_IN | `customer`, `account_id`, `amount`, `source_country` |
| RULES_UPDATE | `rules` (always well-formed, RL §1.1) |
| SALARY_CREDIT | `customer`, `account_id`, `amount`, `source` |
| SESSION_END | none |
| SESSION_START | `config{night_start, night_end, hold_capacity_per_hour, gap_timeout_ms, accounts[{account_id, customer_id, balance}], rules}` |
| SIM_SWAP | `customer` |
| TRANSFER | `customer`, `account_id`, `amount`, `rail` ∈ {NPSB, BEFTN, RTGS, INTERNAL}, `device_id`, `geo`, `counterparty{account_id, bank, name, first_seen}`, `memo`? |

- **Customer block:** `id`, `segment` ∈ {STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL}, `age_band` ∈ {18-25, 26-35, 36-45, 46-59, 60+}, and the ints `account_age_days`, `last_active_days`, `avg_monthly_out`, plus `home_geo`.
- **Account checks:** `UNKNOWN_SESSION` applies when no `SESSION_START` has been seen for the `session_id`. `UNKNOWN_ACCOUNT` applies when a money event's `account_id` is not in `config.accounts`, or when an **INTERNAL** transfer's `counterparty.account_id` is not in `config.accounts`.
- **Extra fields** are ignored for validation. Note that they are still part of the payload.

### 4.3 Sequencer (`sequencer.py`). This covers Out-of-order (12) and Idempotency (9), and feeds Concurrency (12).

Per-session state:
- `next_expected`
- `pending{seq: (event, fingerprint, futures[], arrived_at)}`
- `responses{seq: (status, body, fingerprint)}`
- `given_up: set[int]`

How `submit` handles an event:
1. `seq in responses`: if the fingerprint is equal, return the **stored** response, even if the rules have changed since (this includes a stored 422). If it differs, return `409 PAYLOAD_MISMATCH`.
2. `seq in given_up`, or `seq < next_expected`: return `409 STALE_SEQ`.
3. `seq in pending`: if the fingerprint is equal, attach to the same future. If it differs, return `409 PAYLOAD_MISMATCH`.
4. Otherwise, add it to `pending` and kick the drain loop.

How the drain loop runs:
- Process while `next_expected in pending`, strictly one at a time.
- If `pending` is non-empty but `next_expected` is missing, arm **one** timer for `min(arrived_at of pending) + gap_timeout_ms`. When it fires:
  1. Add `next_expected` to `given_up`.
  2. Increment `next_expected`.
  3. Drain again.

  If the next slot is also missing, its deadline is already past, so it is given up at once. This keeps chains of lost seqs within the 8 s limit.
- Use a **real wall clock** (`loop.time()`), never `ts` or `received_at`. No pipeline step uses `received_at` (PS §7.2).

Other rules:
- **Fingerprint:** a canonical JSON dump (`sort_keys=True`) of the payload **minus `received_at`** (see §6 Q2).
- **SESSION_START** is processed directly. It creates the session, and afterwards `next_expected = 2`. The grader sends it alone and waits for the ACK.
- **Isolation:** there is no shared mutable state between sessions. Everything is keyed by `session_id`. Never hold a global lock while awaiting the LLM.

### 4.4 Session state (`session.py`)

| Field | Contents |
|---|---|
| `config` | as received |
| `accounts` | `{account_id: {customer_id, available, frozen}}` |
| `ruleset` | `{version, default, rules: [CompiledRule]}`; empty after a failed `SESSION_START` (the default applies) |
| `history` | processed events in seq order: every valid, non-duplicate event, **whatever decision it got** |
| `holds` | `{seq: {account_id, amount, open, internal_target}}` |
| `holds_used` | `{(date, hour): count}`, using the Dhaka clock of the held event's `ts` |
| `fraud_payees` | `set[counterparty.account_id]` |

### 4.5 Money pipeline (`pipeline.py`). This covers Ledger (10) and Taka (12).

Money-in events are `SALARY_CREDIT` and `REMITTANCE_IN`. Money-out events are `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN` and `BILL_PAY`.

1. **Money in:** `available += amount`, even into a frozen account. Respond `APPROVE` with `["NONE"]`. No rules run and there is no `facts` field.
2. **Frozen:** `DECLINE` with `["ACCOUNT_FROZEN"]`, `matched_rules: []`, `actions: []`.
3. **Funds:** if `available < amount` (strictly less), `DECLINE` with `["INSUFFICIENT_FUNDS"]`.
4. **Rule engine:** see §4.6. `account.balance` is the available balance **before** this event.
5. **Hold capacity:** if the decision is HOLD and `holds_used[bucket] >= hold_capacity_per_hour`, change it to `APPROVE` with `["HOLD_CAPACITY_EXCEEDED"]`. `matched_rules` stays as it is. Only a **final** HOLD increments the counter.
6. **Freeze:** if the final decision is DECLINE and any matched DECLINE rule has `freeze`, set `actions = [{"type":"FREEZE","account_id":…}]` and `frozen = True`.
7. **Apply:**
   - `APPROVE`: `available -= amount`. If the rail is INTERNAL, the target's `available += amount`.
   - `HOLD`: `available -= amount` and record an open hold.
   - `DECLINE`: nothing.

   Then set `balance_after = available`.

**Analyst verdicts** (`ANALYST_VERDICT`, always answered with a plain ACK):
- If the stored final decision of `ref_seq` is HOLD and the hold is still open:
  - `FRAUD`: `available += amount` (released).
  - `LEGIT`: the debit stands (captured). On an INTERNAL transfer, also credit the target.
  - Either way, close the hold.
- In every other case there is no money effect: the event was not a HOLD, was already resolved, was never processed, was given up, is still in the future, or is not a money event.
- A `FRAUD` verdict whose `ref_seq` is a processed **TRANSFER** adds its `counterparty.account_id` to `fraud_payees`, whatever we decided about that transfer.

### 4.6 Rule evaluator (`evaluator.py`). This covers Rules (14).

- **Order:** use enabled rules only. Sort by `(priority, id)`; Python string comparison is code-point order, as required.
- **Matching:** walk the sorted rules. Each matching rule's id is appended to `matched_rules`. If that rule has `stop`, break.
- **No match:** use `default.decision` and `[default.reason]`.
- **Aggregation of several matches is NOT stated in the spec** (see §6 Q1). Proposed:
  - final decision = most severe matched decision (DECLINE > HOLD > APPROVE);
  - `reason_codes` = reasons of the matched rules in evaluation order, de-duplicated, with `NONE` dropped unless nothing else is left.

  Keep this logic in one function so it is a one-line change.

Operators (RL §1.4). Every leaf returns `true` or `false` and never raises.

- **Missing, null, or wrong type:** the leaf is `false` for **every** operator except `is_missing`, including `neq` and `not_in`.
- **`eq` / `neq`:** compare only when the fact and the value have the same JSON type. A `bool` is never a number.
- **`gt` / `gte` / `lt` / `lte`:** the fact must be a non-bool int.
- **`in` / `not_in`:** an element of a different type never equals the fact. With an empty list, `in` is false and `not_in` is true (if the fact is present).
- **`contains_any`:** NFC-normalize and `casefold`/`lower` both sides, then do a substring match. An empty-string element matches any present string. An empty list is false. A fact that is not a string gives false.
- **Unknown facts:** a fact name that is not in the registry is missing.

### 4.7 Facts and features (`registry.py`, `features.py`). This covers Facts (18), the biggest bucket.

**`event.*` paths:** only the paths listed in the RL keyword table are defined. An extra field that happens to be present on the event is still **missing** ("anything the keyword table does not define counts as missing"). An absent path or a `null` value is missing. `""` is present.

**Built-in facts:**

| Fact | Definition |
|---|---|
| `account.balance` | available balance before this event |
| `txn.hour` | the Dhaka hour of `ts` |
| `txn.geo_is_home` | `geo == customer.home_geo`; only on TRANSFER / MFS_CASHOUT, missing otherwise |
| `txn.amount_pct_of_monthly_avg` | `amount * 100 // max(1, avg_monthly_out)` |
| `counterparty.is_new` | `first_seen is None` |
| `counterparty.first_seen_days` | `(ts.date() - first_seen).days`; missing if `first_seen` is null |
| `counterparty.confirmed_fraud` | `account_id in fraud_payees` |
| `counterparty.mins_since_beneficiary_add` | minutes since this customer's latest `BENEFICIARY_ADD` with `beneficiary.account_id == counterparty.account_id`; missing if never |

The four `counterparty.*` facts exist only on TRANSFER events.

**Features:** one declarative spec per keyword, with `{N}` families expanded to their listed windows only. An undefined window (for example `f.out_count_40m`) is just an unknown name, so it is missing.

```python
Feature(name, types={...}, key="account_id"|"customer.id"|"card_id"|"device_id"|"counterparty.account_id",
        filter=lambda e: ..., window_min=W|None, include_current=bool,
        agg="count"|"distinct:<path>"|"sum:<path>"|"max:<path>"|"latest:<path>"|"mins_since",
        empty=0|MISSING)
```

How a feature is computed:
- Scan `history` (it is small) for events of the listed types that have the same key value. If the current event has no value at the key, the feature is **missing**.
- The window is inclusive: `t - W*60 <= ts_e <= t`.
- "Minutes since" is floor division by 60.
- `include_current` matters for these features (others exclude the current event): `f.agents_90m`, `f.card_max_120m`, `f.cp_senders_30m`, `f.senders_15m`, `f.senders_to_cp_60m`, `f.out_sum_30m_inc`.
- `latest:<path>` takes the latest matching event only. If that event lacks the field, the feature is missing. **Do not** skip back to an older event.
- Sums skip events without `amount`. For example, `f.cust_amt_60m` includes LOGIN events, which have no amount.

What goes in the response's `facts`:
- **Included:** every built-in fact and feature read by **any enabled rule** of the live ruleset, even rules after a `stop`, with `null` for missing values.
- **Not included:** `event.*` facts. Unknown names are omitted.

Features are computed only for events that reach step 4, but **history includes everything processed**, including declined events and events from before a `RULES_UPDATE`.

### 4.8 Rule compiler (`compiler.py`, `prompt.md`). This is the AI core.

| Aspect | Plan |
|---|---|
| Unit of work | One rule text produces `{when, then:{decision, reason, freeze}, stop}`. `id`, `priority` and `enabled` come from the JSON. Compile **enabled rules only**, all in parallel with `asyncio.gather`. |
| Model | `claude-opus-5-5` at `effort: "low"` (thinking cannot be disabled on this model). Measure p95 latency in a spike during the first hour. If it is too slow for the 8 s budget, try `speed: "fast"` (more expensive), then decide on `claude-sonnet-5-5` as a team (§6 Q5). Use the async client `anthropic.AsyncAnthropic()`. |
| Output format | `output_config.format` json_schema for the envelope. Recursive `condition` schemas may not be supported, so if needed `when` stays loosely typed and our validator below is the real gate. Spike this first. |
| Prompt | A static system prompt (prompt-cached) that contains: the RL §1.1–1.5 grammar, the RL §1.7 conventions **verbatim**, the **full keyword table verbatim**, the Night 0 worked example (R-1 and R-2 texts with their ASTs), and a "traps" section (§5 items 8–14). |
| Guardrails (deterministic) | (1) Schema and depth ≤ 5. (2) Operators valid, and value types match the fact type (`gte` takes an int, `is_new` takes a bool, enums must be valid members). (3) The outcome must agree with a regex over the fixed outcome words: approve/hold/decline, the reason phrase, "freeze the account", and "don't check any further rules" vs "keep checking the rest". (4) Every number in the text appears as a value or as a window in a chosen feature name, and vice versa. (5) Every double-quoted string in the text appears exactly as a value. |
| On a guardrail failure | Retry once with the validator's error appended. If it still fails, see §6 Q3. |
| Cache | `sha256(text)` maps to the AST, kept in memory and in a JSON file on disk so it survives restarts. The same text always gives the same AST, which keeps us deterministic. |
| Time budget | 5 s per call, about 7 s total per `SESSION_START` / `RULES_UPDATE` request. |
| Secrets | `ANTHROPIC_API_KEY` lives only in the host's env and secret store. Never commit it. Set a spend limit on the key. |

### 4.9 Responses and explanation

- **Non-money events:** exactly `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
- **Money events:** add `balance_after` and `explanation`. Add `facts` only when the event reached the rule engine.
- **Explanation format**, copied from Night 0: `"HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, ..."`. For steps 1–3 use a short fixed text such as `"DECLINE: account frozen"`.

---

## 5. Spec traps checklist (review this carefully)

1. A duplicate must return the **first** response byte-for-byte, even after a `RULES_UPDATE`, and even if that response was a 422.
2. A 400 does **not** consume the seq. The valid event may come later. A 422 **does** consume it.
3. When the gap timer fires, the slot is given up. A late copy then gets `409 STALE_SEQ`, and that event is never in history.
4. Use the available balance (after holds) for the funds check and for `account.balance`. The check is `available < amount`; equal amounts are allowed.
5. Money in is credited even when the account is frozen. An internal transfer into a frozen account is also credited.
6. A HOLD converted at step 5 does not use capacity. Capacity buckets use the **held event's** Dhaka hour, and capacity never comes back.
7. A FRAUD verdict on a TRANSFER marks the payee even if we declined that transfer. It only affects **later** transfers (by seq).
8. Booleans are not numbers. "the number 1" and "the string "7000"" set the value's type.
9. `neq` and `not_in` on a missing fact are **false**. `not(...)` then turns that into true.
10. "a transfer to a payee they have never paid before" compiles to just `counterparty.is_new eq true`. Do **not** add `event.type eq TRANSFER`. Each phrase maps to exactly one keyword, using the "Meaning" column.
11. Includes vs excludes the current event: `f.out_sum_30m_inc` vs `f.out_sum_30m`, and `f.senders_to_cp_60m` (includes) vs `f.payers_60m` (excludes). The wording decides which.
12. A window not in the table ("failed logins in the 50 minutes before") is **not** mapped to the nearest one. It is missing.
13. Something the table does not define ("risk score above 80") is a missing fact. Its leaf is false; never compute it.
14. "Add no fraud checks of your own." Enforce the text exactly, even when it looks like a mistake (RL §1.6 tip).
15. `facts` lists the facts of **all enabled rules**, not only the ones evaluated before a `stop`.
16. `received_at` has no order and is never used.
17. Customer-keyed and account-keyed features give the same counts in practice, because each customer owns exactly one account. The window size and the event types are what distinguish them.

---

## 6. Open questions (decide before coding)

| # | Question | Proposal |
|---|---|---|
| Q1 | When several rules match (without `stop`), what is the final decision, and which reasons are reported? The spec does not say. | Most severe decision wins (DECLINE > HOLD > APPROVE). `reason_codes` = matched reasons in evaluation order, de-duplicated, `NONE` dropped unless nothing else is left. |
| Q2 | Should the duplicate / mismatch fingerprint include `received_at`? A re-delivered duplicate might carry a new one. | Exclude `received_at`; compare everything else. |
| Q3 | Some rule cannot be compiled. Do we answer `422` as RL §1.8 says, or `ACK` with that rule inert? 422 is "never the expected answer", so it always loses that event's checks. | Spec-faithful default: 422 only if **no** enabled rule compiles. If only some fail, ACK and treat the failed rules as never matching. Needs team agreement. |
| Q4 | When does the gap timer start? | At the earliest arrival among buffered later seqs (§4.3). Chained losses then do not stack 1.5 s each. |
| Q5 | Which model, and what latency is acceptable? | `claude-opus-5-5` at low effort. Benchmark in the first hour; fall back to fast mode, or Sonnet 5.5 as a team decision. |
| Q6 | Where do we host? It must be always on, with exactly 1 instance and no scale-to-zero, for the whole evaluation window. | A small VM (a partner host such as GOTMYHOST or Poridhi.io, or any VPS) with Caddy for automatic HTTPS and systemd/docker `restart=always`. Alternative: Railway or Fly.io with min 1 instance. |
| Q7 | How long does the service stay up? The PS says until **12 Dec 10 PM**, but the rulebook §3.1 says "online and **unchanged** until finalists are announced (**14 Dec 10 PM**)". | Keep it up and untouched until **14 Dec 10 PM**. |

---

## 7. Testing plan

**`tools/replay.py`** (owner: P1; ready by 7:30 PM):
- Plays a night file: `seq` waves are sent one by one, and each `ooo` block is fired in its `order` with a 20–50 ms stagger.
- Diffs the status and every graded field.
- Exits non-zero on any difference.
- Runs against `localhost` and against the production URL.

**Trap nights** (`tests/nights/*.json`, same format as Night 0, expected answers written by hand from the spec). At least one night per trap:

| Night | What it exercises |
|---|---|
| dup / mismatch | duplicate delivery, and the same seq with a different payload |
| lost / stale | a lost event, a gap timeout, then a stale late copy (and the wait-then-drop timing) |
| invalid then valid | an invalid event followed later by the valid one for the same seq |
| funds | insufficient funds, and an exactly equal amount |
| freeze | a freeze followed by money in and money out |
| hold capacity | capacity overflow across an hour boundary |
| verdicts | FRAUD and LEGIT, repeated verdicts, a future `ref_seq`, a non-HOLD target |
| internal | an INTERNAL transfer, both approved and held then LEGIT |
| update | a `RULES_UPDATE` that reads history from before the update |
| multi-match | several matched rules, and a `stop` |
| operators | an `operators × missing/null/type-mismatch` matrix |

**Unit tests:** every operator, **every feature keyword** (one test each), the validation table, and the sequencer with a fake clock.

**Compiler eval** (`tests/compiler_eval/cases.jsonl`):
- At least 25 hand-written texts in the desk's style with expected ASTs, covering every feature family, nesting, `not`, lists, empty lists, typed values, includes-current wording, undefined windows, and undefined facts.
- The runner reports exact-match rate and p50/p95 latency.
- Iterate on `prompt.md` until it passes. This costs a little API spend.

**Load:** 5 replays in parallel plus a 30-request burst. Target p95 under 1 s, excluding compile time and gap waits.

---

## 8. Team split and timeline (BST, 10 Dec)

**Roles:**
- **P1 Gatekeeper:** HTTP, validation, sequencer, idempotency, `replay.py`.
- **P2 Ledger:** session state, money pipeline, holds/verdicts/freeze, response builder.
- **P3 Features:** registry, built-in facts, features, evaluator and operators, their unit tests.
- **P4 Compiler and ops:** prompt, Claude client, guardrails, cache, compiler eval, deployment.
- With 3 people, P3's work splits between P2 (built-ins) and P1 (operators). With 2 people, P1+P2 and P3+P4.

**Timeline:**

| Time | Milestone |
|---|---|
| 6:20 | Plan agreed. Skeleton repo pushed. `/health` deployed on HTTPS. |
| 7:00 | Compiler spike: Night 0 rules compile correctly, latency measured. Replay tool skeleton ready. |
| 7:45 | Modules done behind the agreed interfaces. Unit tests green. |
| 8:30 | Integrated. **Night 0 replay passes locally and in production.** |
| 9:15 | Trap nights and compiler eval green. Load test done. **Code freeze.** |
| 9:30 | Final deploy. Replay against the production URL. Record the commit hash. |
| 9:50 | README done, explanation video recorded, form submitted (base URL, repo, video). |
| 10:00 | Lock. Do not touch the deployment until 14 Dec 10 PM. |

---

## 9. Submission and compliance checklist

- [ ] Base URL (public HTTPS, not a tunnel), with `GET /health` returning 200.
- [ ] GitHub repo, public or shared with the organizers after the deadline, with the commit hash of the deployed version.
- [ ] README covering setup, run instructions, tech stack, **AI tools used** (Claude API for rule compiling, plus any AI coding assistants), and credits for every library.
- [ ] Explanation video (it breaks ties).
- [ ] All code written during the event (rulebook §4.1). This plan counts as planning notes, which is allowed.
- [ ] Every member can explain the code (the organizers may call us for a walkthrough).
- [ ] No hard-coded or faked outputs. Night 0 answers are **not** the test set; never special-case them.
- [ ] Uptime monitor running until 14 Dec 10 PM. API key spend limit set. Restart policy on.
