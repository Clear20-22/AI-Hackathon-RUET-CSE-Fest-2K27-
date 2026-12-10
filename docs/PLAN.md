# Night Watch: end-to-end build plan (Mission 01)

**Status:** draft **v2**. It folds in Mehedi's review (items C01–C16). The review file was removed once every item was resolved; it stays in git history at commit `b9fb644` (`docs/Mehedi_Comments.md`). [§11](#11-review-log) shows where each review item landed. The four of us finalize this together before coding starts.
**Hard deadline:** submissions lock **10:00 PM BST, 10 Dec 2026**.

**Sources:**

| Short name | File |
|---|---|
| PS | `problem_set/Night_Watch_Problem_Statement.pdf` |
| RL | `problem_set/Night_Watch_Rule_Language.pdf` |
| Rulebook | `rulebook.pdf` (repo root) |
| Night 0 | `problem_set/Night_Watch_Night_0.json` |

References like PS §10.2 point into these files. **Provisional** marks an assumption the spec does not settle. Each one lives in a single function, so we can change it in one place.

---

## 1. TL;DR

- **One Python service.** FastAPI and uvicorn, **one process, one worker**, asyncio. All state lives in memory, in one object per `session_id`.
- **AI does exactly one job: compiling rules.**
  - Claude turns each English rule into the JSON AST defined in RL §1. This happens only on `SESSION_START` and `RULES_UPDATE`.
  - A deterministic extractor reads the outcome phrases. A structural validator checks every AST.
  - A ruleset is installed **atomically, or not at all** (RL §1.8).
  - **No LLM call happens while deciding a money event.**
- **Everything else is plain deterministic code:** validation, the sequencer, the ledger, holds, freezes, verdicts, and a feature registry. The registry is the single source of truth for both the compiler prompt and the feature engine.
- **Every request has an 8-second end-to-end deadline**, measured from its arrival. Queue time, gap waits, compiling and retries all count against it.
- **Acceptance test:** a replay tool plays Night 0 and our own trap nights against a base URL. It respects the delivery waves and diffs every graded field.
- **Security ([§9](#9-security)):** the URL is public and has no auth. We cap cost, keep the URL out of the repo, make sure no single event can stall a night, and freeze the deployment after 10 PM.

---

## 2. What the grader does

| Item | Value |
|---|---|
| Endpoints | `GET /health` returns 200 with `{"status":"ok"}`, and must be ready within 90 s. `POST /decide` takes one event and returns one JSON response. |
| Per-request timeout | **8 s**, including any time we hold a request back and any compiling. With no response by then, every check on that event fails and **the event has no effect on money** (PS §5.1). |
| Gap timeout | `config.gap_timeout_ms` (1500 ms in every night) |
| Out-of-order stagger | at most 100 ms inside an out-of-order ("ooo") wave |
| Late copy of a dropped event | arrives at least 4 s after its slot was given up |
| Load | several nights in parallel, bursts of about 30 requests |
| Graded per response | status or error code, `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, and each key in `facts` |
| Not graded | the wording of `explanation` (but it is required on money events), unknown fact names, extra fields |
| Scoring | Facts 18 · Rules 14 · Concurrency 12 · Out-of-order 12 · Taka 12 · Ledger 10 · Idempotency 9 · Validation 7 · Isolation 6 |

- **What carries the marks:** the deterministic machinery (concurrency, ordering, idempotency, isolation, ledger, validation) carries **56** of the 100 marks. Facts and rules carry **32**. The compiler matters, but it is not the only thing that matters.
- **"Graded against your own night"** (PS §11): after a wrong answer, later events are compared with what a correct service would say given *our* earlier answers.

---

## 3. Architecture

```
POST /decide (raw bytes)            deadline = arrival + REQUEST_BUDGET (default 7.5 s, monotonic clock)
  │
  ├─ 1. parse + validate ──────────────► 400 {MALFORMED_JSON | MISSING_FIELD | INVALID_FIELD | UNKNOWN_TYPE}
  ├─ 2. session lookup ────────────────► 400 UNKNOWN_SESSION   (SESSION_START creates the session)
  ├─ 3. account check ─────────────────► 400 UNKNOWN_ACCOUNT
  ├─ 4. Sequencer.submit(event) ──┬────► stored response      (COMPLETED, same fingerprint)
  │                               ├────► 409 PAYLOAD_MISMATCH (known seq, different fingerprint)
  │                               ├────► 409 STALE_SEQ        (SKIPPED, or below next_expected)
  │                               └────► PENDING → await the slot's shared future
  │
  └─ Drain task (one per session, strictly in seq order)
        ├─ SESSION_START / RULES_UPDATE ─► compile candidate ruleset ─► install atomically → ACK
        │                                                              or keep old rules → 422
        ├─ ANALYST_VERDICT ──────────────► verdict effects ─► ACK
        ├─ other non-money events ───────► ACK
        └─ money events ─────────────────► pipeline (PS §10.2 steps 1–7)
        then, in ONE commit: apply state changes, append to history, store response,
        mark COMPLETED, advance next_expected, resolve the future
```

### Module layout

```
app/
  main.py            FastAPI app: /health, /decide. Reads the raw body; docs/openapi disabled.
  api_types.py       ApiResponse(status, body), MISSING sentinel, shared dataclasses
  validation.py      per-type schema checks → 400 codes
  session.py         SessionState + sequencer (slot states, fingerprints, gap timer, deadlines, drain task)
  pipeline.py        money pipeline, verdicts, compute-then-commit, response builder, explanation
  rules/
    registry.py      keyword table as data: event paths per type, built-ins, features, verbatim RL meanings
    features.py      generic feature engine driven by the registry
    evaluator.py     operators, all/any/not, rule ordering, aggregation (provisional)
    outcome.py       deterministic outcome-phrase extractor
    compiler.py      Claude call, structural validator, diagnostics, cache, in-flight dedupe
    prompt.py        renders the system prompt from RL text + registry + worked examples
tools/
  replay.py          plays a night file (respecting waves) against a base URL and diffs every graded field
tests/
  nights/            our trap nights, in the Night 0 file format
  compiler_eval/     rule texts and paraphrases → expected AST, plus decision-level checks
  test_*.py          unit tests
```

### Contracts we agree on before splitting work

```python
@dataclass(frozen=True)
class ApiResponse:  status: int; body: dict                 # main.py turns this into JSONResponse(status_code=...)

MISSING = object()                                          # internal sentinel; emitted as JSON null in `facts`

def validate(raw: bytes) -> Event | ApiResponse              # stateless checks (400s)
async def Session.submit(event: Event, deadline: float) -> ApiResponse
async def process(session, event, deadline: float) -> Outcome    # computes, does NOT mutate
def commit(session, event, outcome) -> ApiResponse                # the only place state changes
async def compile_ruleset(ruleset: dict, deadline: float) -> CompiledRuleset   # raises CompileFailed
def evaluate(ruleset: CompiledRuleset, ctx: FactContext) -> EvalResult         # decision, reasons, matched, freeze, facts
def FactContext.get(name: str) -> Any | MISSING                  # memoized per event
```

---

## 4. Module specs

### 4.1 HTTP layer (`main.py`)

- **Parsing:** read `await request.body()` and parse it ourselves. FastAPI's automatic validation and its 422 bodies must never reach the grader.
  - The body is `MALFORMED_JSON` if it is not valid JSON, is not a JSON object, or contains `NaN`/`Infinity`.
  - A `RecursionError` or the Python int-digit-limit `ValueError` during parsing is also `MALFORMED_JSON`.
- **Status codes:** every reply is an `ApiResponse` sent as `JSONResponse(status_code=..., content=...)`. A plain dict would always go out as 200.
- **Error bodies:** exactly `{"error": "<CODE>"}`, with status 400, 409 or 422.
- **Hardening:**
  - `FastAPI(docs_url=None, redoc_url=None, openapi_url=None)`.
  - A body size limit (§9.1).
  - A catch-all handler that returns a generic body with no stack trace.

### 4.2 Validation (`validation.py`)

**Ground rules**
- Each invalid test event has **exactly one** problem, so we do not build a precedence framework.
- A 400 changes no state, is not stored, and **does not take the seq's turn**.
- Check every nested block's type and every required nested key.
- **Missing vs wrong type:** a field that is missing or `null` gets `MISSING_FIELD`. A field present with the wrong type gets `INVALID_FIELD`.

**Type rules**

| Kind | Rule |
|---|---|
| Integers | Must be JSON ints. **Reject `bool`** (`isinstance(True, int)` is `True` in Python), and reject floats such as `15000.0`. |
| Ranges | `amount > 0` and `seq ≥ 1`, as the spec requires. Balances and day counts must be `≥ 0`. A negative one is an "impossible value" (PS §8.4); see [§6 Q10](#6-open-questions). |
| Timestamps | Must match `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$` **and** be a real calendar date and time. |
| `first_seen` | Must match `^\d{4}-\d{2}-\d{2}$` and be a real date, or be `null`. **The key is required.** |
| Strings | Empty strings are allowed. Never trim. |
| Optional fields | `memo` may be absent or `null`. If present and non-null, it must be a string. |

**No invented business rules**
- A future `ref_seq` is valid. It gets an ACK and has no effect (PS §10.4).
- We do not check ts monotonicity or customer/account ownership. The spec states those as guarantees, not as error conditions.

**Required fields per type** (besides the envelope fields `session_id`, `seq`, `type`, `ts`, `received_at`)

| type | required fields |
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

The **customer block** requires:
- `id`
- `segment` ∈ {STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL}
- `age_band` ∈ {18-25, 26-35, 36-45, 46-59, 60+}
- the ints `account_age_days`, `last_active_days`, `avg_monthly_out`
- `home_geo`

**Session and account errors**
- `UNKNOWN_SESSION`: no `SESSION_START` has been seen for this `session_id`.
- `UNKNOWN_ACCOUNT`: a money event's `account_id` is not in `config.accounts`, or an **INTERNAL** transfer's `counterparty.account_id` is not in `config.accounts`.

### 4.3 Sequencer (`sequencer.py`)

This covers Out-of-order (12) and Idempotency (9), and feeds Concurrency (12).

**Slot states per session:** `PENDING` → `PROCESSING` → `COMPLETED`, or `PENDING` → `SKIPPED`. Each slot keeps:
- an immutable payload copy;
- its fingerprint;
- **one shared future**;
- its arrival time;
- its deadline.

**Fingerprint (provisional, §6 Q2):** a canonical JSON dump of the **full parsed payload**, including `received_at` and any extra fields. Keys are sorted, so whitespace and key order never matter. This is the literal reading of "same seq, same payload" (PS §6). It lives in one function.

**`submit(event)` in order:**
1. **Slot `COMPLETED`.**
   - Same fingerprint: return the **stored** response, even if the rules have changed since. That includes a stored 422.
   - Different fingerprint: return `409 PAYLOAD_MISMATCH`.
2. **Slot `SKIPPED`, or `seq < next_expected`:** return `409 STALE_SEQ`.
3. **Slot `PENDING` or `PROCESSING`.**
   - Same fingerprint: await `asyncio.shield(slot.future)`. One disconnected duplicate never cancels the others, and a duplicate that arrives while its original is compiling never starts a second compile.
   - Different fingerprint: return `409 PAYLOAD_MISMATCH`.
4. **New seq:** create a `PENDING` slot and wake the drain task.

**Drain task**

*Concurrency:*
- There is exactly one drain task per session. If work arrives while it is finishing, it reschedules itself.
- Bookkeeping runs as plain synchronous code between awaits; asyncio makes that atomic. The only awaits are the gap wait and compiling, and **no lock is held across them**. New arrivals can always enqueue.

*Order of work:*
- Process `next_expected` while its slot is `PENDING`.
- Each event is settled **exactly once**: one commit, one stored response, one advance of `next_expected`.

*Gap policy (provisional, §6 Q4):*
- Suppose `next_expected` is missing but later slots are pending.
- Wait until `min(arrived_at of pending slots) + gap_timeout_ms` on `loop.time()`.
- Then mark the missing slot `SKIPPED`, advance, and keep draining.
- If more consecutive slots are missing, their deadline has already passed, so they are skipped at once. Chained losses therefore never stack 1.5 s each.

*Deadline overrun (provisional, §6 Q9):*
- An event that still cannot **start** processing before its own deadline is settled with **no state change**. That mirrors the PS §5.1 timeout row: "the event has no effect on your money".
- Its slot is marked `COMPLETED`, with a stored generic `503 {"error":"TIMEOUT"}`, and the night moves on.
- A compile that overruns is cancelled and **can never install a ruleset later**.

*Other rules:*
- `received_at` is never used for ordering or timing (PS §7.2).
- **`SESSION_START`:**
  - It creates the session synchronously, before any await, so creation is atomic.
  - A duplicate `SESSION_START`, including a duplicate of a failed one, never resets accounts or history. It goes through rule 1 above.
- **Isolation:** there is no shared mutable state between sessions. Everything is keyed by `session_id`.

### 4.4 Session state (`session.py`)

| Field | Contents |
|---|---|
| `config` | as received |
| `accounts` | `{account_id: {customer_id, available: int, frozen: bool}}`. Money is always an `int`, never a float. |
| `ruleset` | `{version, default, rules: [CompiledRule], referenced_facts: set}`. After a failed `SESSION_START` it holds the ruleset's **default with no rules** (RL §1.8). |
| `history` | Processed events in seq order: every valid, non-duplicate event, **whatever decision it got**. That includes early declines, holds, and events from before a `RULES_UPDATE`. Appended only at commit. |
| `holds` | `{seq: {account_id, amount, open, internal_target}}` |
| `holds_used` | `{(date, hour): count}`, using the Dhaka calendar date and hour of the held event's `ts` |
| `fraud_payees` | `set[counterparty.account_id]` |
| `slots`, `next_expected` | sequencer state (§4.3) |

### 4.5 Money pipeline (`pipeline.py`)

This covers Ledger (10) and Taka (12).

**Compute, then commit.** `process()` builds an `Outcome` without touching state. `commit()` then applies, in one step:
- the money effect;
- the freeze;
- the hold record;
- the history append;
- the stored response;
- the seq advance.

An exception before commit leaves the state untouched.

Money-in events are `SALARY_CREDIT` and `REMITTANCE_IN`. Money-out events are `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN` and `BILL_PAY`.

**Steps (PS §10.2):**
1. **Money in:** `available += amount`, even into a frozen account. Respond `APPROVE` with `["NONE"]`. No rules run and there is no `facts` field.
2. **Frozen:** `DECLINE` with `["ACCOUNT_FROZEN"]`, `matched_rules: []`, `actions: []`.
3. **Funds:** if `available < amount`, `DECLINE` with `["INSUFFICIENT_FUNDS"]`. An exactly equal amount passes.
4. **Rule engine:** see §4.6. `account.balance` is the available balance **before** this event.
5. **Hold capacity:** if the decision is HOLD and `holds_used[bucket] >= hold_capacity_per_hour`, it becomes `APPROVE` with `["HOLD_CAPACITY_EXCEEDED"]`. `matched_rules` does not change. Only a **final** HOLD uses capacity, and capacity never comes back.
6. **Freeze:** if the final decision is DECLINE and any matched DECLINE rule has `freeze`, set `actions = [{"type":"FREEZE","account_id":…}]` and freeze the account.
7. **Apply:**
   - `APPROVE`: `available -= amount`. If the rail is INTERNAL, the target's `available += amount`, even if the target is frozen.
   - `HOLD`: `available -= amount`, and record an open hold.
   - `DECLINE`: no change.

   Then set `balance_after = available`.

**Analyst verdicts** (`ANALYST_VERDICT`, always answered with the plain ACK):
- **Open hold:** applies when the stored final decision of `ref_seq` is HOLD and the hold is still open.
  - `FRAUD`: `available += amount`, which releases the hold.
  - `LEGIT`: the debit stands, which captures it. No second subtraction. On an INTERNAL transfer, credit the target exactly once.
  - Either way, close the hold.
- **Every other case:** no money effect. This covers: not a HOLD, already resolved, never processed, skipped, in the future, or not a money event.
- **Fraud payees:** a `FRAUD` verdict whose `ref_seq` is a **processed TRANSFER** adds its `counterparty.account_id` to `fraud_payees`, whatever we decided about that transfer. It affects later transfers only.

**Ledger invariants**, asserted in tests and checked in debug mode:
- An available balance never goes negative through a valid outgoing decision.
- A hold is reserved once, and released or captured once.
- An INTERNAL credit happens exactly once.
- A frozen account never pays out.
- No verdict ever gives capacity back.

### 4.6 Rule evaluator (`evaluator.py`)

This covers Rules (14).

**Order and matching**
- Use enabled rules only. Sort by `(priority, id)`. Python string comparison is code-point order, as RL §1.2 requires.
- Walk the sorted rules and append each matching rule's id to `matched_rules`. If that rule has `stop`, break.
- If nothing matches, the answer is `default.decision` with `[default.reason]`.

**Aggregation (provisional, §6 Q1, in one pure function).** The spec does not say how to combine several matches. Until the organizers answer, we assume:
- the final decision is the most severe matched one (DECLINE > HOLD > APPROVE);
- `reason_codes` lists the matched reasons in evaluation order, de-duplicated, with `NONE` dropped unless nothing else is left.

This is our assumption, not an official rule.

**Operators (RL §1.4).** Every leaf returns `true` or `false` and never raises.

| Case | Behaviour |
|---|---|
| Fact missing, `null`, or of a type the operator or value does not accept | The leaf is `false` for **every** operator except `is_missing`, including `neq` and `not_in`. A surrounding `not` then turns it into true. |
| `eq` / `neq` | True only when the fact and the value have the same JSON type and compare equal / not equal. `bool` is never a number, so `is_new eq 1` is always false. Strings are compared exactly: case-sensitive, no trimming. |
| `gt` / `gte` / `lt` / `lte` | The fact must be a non-bool int. |
| `in` / `not_in` | An element of a different type never equals the fact. With an empty list, `in` is false and `not_in` is true, provided the fact is present. |
| `contains_any` | Apply `unicodedata.normalize("NFC", s).lower()` to both sides (**not** `casefold`), then do a literal substring match. An empty-string element matches any present string. An empty list is false. A fact that is not a string is false. |
| `is_missing` | True if the fact is missing or `null`. An empty string is present, so it is false. |

### 4.7 Facts and features (`registry.py`, `features.py`)

This covers Facts (18), the biggest bucket.

**The registry is the single source of truth.** Each entry holds the keyword, its **verbatim RL meaning text**, its type, the event types it applies to, and its computation spec. Several things are generated from it:
- the compiler prompt's keyword section;
- the validator's list of known names;
- the feature engine.

A completeness test asserts that the registry matches the RL keyword table exactly, with `{N}` families expanded to the published windows only. Similar names are never interchangeable: `f.out_cnt_60m` is not `f.out_count_30m`.

**`event.*` paths are checked per event type.** A path counts only if the keyword table defines it **and** the current event's type has that field (PS §7.3). For example, a stray `merchant` block on a TRANSFER does **not** make `event.merchant.category` present (RL §1.4: "the merchant's category on a TRANSFER is missing"). Beyond that:
- An absent path, or a `null` value, is missing.
- `""` is present.

**Built-in facts:**

| Fact | Definition | Applies to |
|---|---|---|
| `account.balance` | available balance before this event | money-out |
| `txn.hour` | the Dhaka hour of `ts` | money-out |
| `txn.geo_is_home` | `geo == customer.home_geo` | TRANSFER and MFS_CASHOUT only; missing otherwise |
| `txn.amount_pct_of_monthly_avg` | `amount * 100 // max(1, avg_monthly_out)` | money-out |
| `counterparty.is_new` | `first_seen is None` | TRANSFER only |
| `counterparty.first_seen_days` | `(ts.date() - first_seen).days`, counted on the Dhaka calendar; missing if `first_seen` is null | TRANSFER only |
| `counterparty.confirmed_fraud` | `account_id in fraud_payees` | TRANSFER only |
| `counterparty.mins_since_beneficiary_add` | minutes since this customer's latest `BENEFICIARY_ADD` with `beneficiary.account_id == counterparty.account_id`; missing if never | TRANSFER only |

**Feature spec** (one per keyword):

```python
Feature(name, meaning, types={...}, key="account_id"|"customer.id"|"card_id"|"device_id"|"counterparty.account_id",
        filter=..., window_min=W|None, include_current=bool,
        agg="count"|"distinct:<path>"|"sum:<path>"|"max:<path>"|"latest:<path>"|"mins_since",
        empty=0|MISSING)
```

**How a feature is computed:**

1. **Key.**
   - Use the documented key exactly.
   - If the current event has no value at that key, the feature is **missing**. Never infer the key from elsewhere, for example a device from an earlier login.
   - A past event with no value at the key never counts.
2. **Empty results.** When nothing matches:
   - counts and sums give `0`;
   - max, latest and minutes-since give **missing**.

   This is different from a missing key (rule 1).
3. **Window and time.**
   - The window is inclusive: `t - W*60 <= ts_e <= t`.
   - "Minutes since" is floor division by 60.
4. **The current event.**
   - Only these six features count it, and only if it qualifies: `f.agents_90m`, `f.card_max_120m`, `f.cp_senders_30m`, `f.senders_15m`, `f.senders_to_cp_60m`, `f.out_sum_30m_inc`.
   - Add it explicitly at compute time. It is **not** in history yet, so it can never be double-counted.
5. **Latest values.** `latest:<path>` reads the latest matching event only. If that event lacks the field, the feature is missing. Never skip back to an older event.
6. **Sums.** Sums skip events without `amount`. For example, `f.cust_amt_60m` includes LOGIN events, which have no amount.

**Facts in the response**
- The set of facts to emit is fixed when a ruleset is installed (`ruleset.referenced_facts`).
- It contains every built-in fact and feature read by **any enabled rule**, including rules after a `stop` and branches that were short-circuited.
- Values are memoized per event and emitted as `null` when missing. They are never cached across events.
- `event.*` facts are not emitted, and unknown names are omitted.

**Performance.** Scan the history directly. Nights are small, so add indexes only if a load test shows a bottleneck.

### 4.8 Rule compiler (`outcome.py`, `compiler.py`, `prompt.py`)

This is the AI core.

**Per ruleset, atomic (RL §1.8):**
- Compile every **enabled** rule into a *candidate* ruleset. Disabled rules are ignored, with no LLM call. An empty set of enabled rules is a successful compile.
- **Success:** install the candidate in one assignment and answer ACK.
- **Failure:** if any enabled rule fails, answer `422 {"error":"COMPILATION_FAILED"}`. That 422 still takes the seq's turn, and a duplicate gets the same 422.
  - After a failed `RULES_UPDATE`, the **entire previous ruleset** stays, including its default.
  - After a failed `SESSION_START`, the session keeps its config and accounts and gets the incoming ruleset's default with no rules.
- **A fact the keyword table does not define never causes a compile failure.** Unknown concepts and undefined windows compile to facts that evaluate as missing.

**Per rule text:**

| Step | What happens |
|---|---|
| 1. Outcome extractor (deterministic) | Remove double-quoted literals first. Then match the fixed outcome vocabulary (RL §1.7):<br>• decision: approve / hold / decline, in any form, whether the outcome comes first or last<br>• reason: one of the six reason phrases<br>• freeze: "freeze the account"<br>• stop: "don't check any further rules" vs "keep checking the rest" (straight and curly apostrophes)<br>If exactly one of each is found, it is **authoritative**. If not, fall back to the LLM's outcome and log a diagnostic. |
| 2. LLM | Produces `{when, then, stop}`. The `when` part is the semantic mapping and grouping. |
| 3. Structural validator (hard gate) | • Grammar and depth ≤ 5.<br>• `op` is one of the ten operators.<br>• Value **shape** per operator: `gt`/`gte`/`lt`/`lte` take a non-bool int; `in`/`not_in` take an array; `contains_any` takes an array of strings; `eq`/`neq` take any JSON scalar, **including one whose type deliberately differs from the fact** (RL §1.4, §1.7).<br>• `fact` is a string.<br>It does **not** check that the value's type or enum membership matches the fact. That is the evaluator's job. |
| 4. Name check | • A registry name is accepted.<br>• An undefined concept must use the `undefined.<words>` form, or an `f.<family>_<N>m` with a window the table does not publish. Both evaluate as missing.<br>• Any other unknown name (a likely typo) triggers a retry. |
| 5. Diagnostics (retry triggers, never rejections) | Compare thresholds and quoted literals with the text, ignoring numbers that belong to a feature's window, a feature's fixed definition (`at most 100`, `at least 10000`), an enum value (`60+`, `18-25`), or a quoted literal. On a mismatch, retry **only if the deadline allows**. Otherwise keep the structurally valid AST. |

**Prompt** (`prompt.py`), static and prompt-cached. It contains:
- the RL §1.1–1.5 grammar and RL §1.7 conventions **verbatim**;
- the keyword table rendered from the registry, with full meanings so key, window, filter and include-current are never lost;
- the Night 0 worked example (R-1 and R-2 texts with their ASTs);
- a traps section (§5 items 8–14).

The rule text goes inside `<rule_text>…</rule_text>` as data (§9.4).

**Model and latency (§6 Q5):**
- The compiler uses a configurable provider failover chain `NW_CHAIN` (default: Gemini → Groq ×3 → OpenRouter → DeepSeek → Claude, with `NW_ATTEMPT_TIMEOUT = 6.0`, `NW_BATCH_SIZE = 5`, and `NW_COOLDOWN_S = 20`); `NW_MODEL` and `NW_PROVIDER=anthropic` remain supported for Claude-first mode.
- **First task:** a smoke test with the production key from the production host, to confirm access, quota and latency (Night 0 verified 7/7 on the failover chain).
- Choose the model by measured accuracy and full-request latency, not by name.
- Set the SDK's `max_retries=0`. Each call's timeout is the **remaining** budget (capped per attempt by `NW_ATTEMPT_TIMEOUT`), so semaphore wait, call time and our own retry all fit inside the request deadline.
- Batch compile per ruleset (`_prefill_batch`) with per-rule retry fallback for any missing or doubtful rule.

**Cache:**
- **Key:** `sha256(COMPILER_VERSION + model + text)`, where `COMPILER_VERSION` covers the prompt, registry and schema. A rule id is never part of the key. `id`, `priority` and `enabled` are reattached from the current ruleset.
- **Contents:** only validated ASTs.
- **In-flight dedupe:** a dict of futures, so two concurrent requests for the same text share one LLM call.
- **Disk:** optional persistence with atomic writes (temp file, then rename), outside the repo. It only helps when the host has a persistent disk.
- **Limits:** a cache hit gives repeatable answers. It does not make independent cold compiles identical.

### 4.9 Responses and explanation

- **Non-money events:** exactly `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
- **Money events:** one shared builder for every pipeline branch. It always adds `balance_after` and a faithful `explanation`. It adds `facts` only if the event reached the rule engine.
- **Explanation format:** follows Night 0, for example `"HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, ..."`. Steps 1–3 use short fixed texts such as `"DECLINE: account frozen"` and `"APPROVE: money in (salary credit)"`.

---

## 5. Spec traps checklist

**Delivery and state**

1. A duplicate gets the **first** response, even after a `RULES_UPDATE`, and even if that response was a 422.
2. A 400 does **not** take the seq's turn, so the valid event may still come later. A 422 **does** take the turn.
3. Once a gap times out, the slot is `SKIPPED`. A late copy gets `409 STALE_SEQ`, and that event is never added to history.
4. The funds check and `account.balance` use the available balance, which already has open holds subtracted. The check is `available < amount`, so an equal amount passes.
5. Money in is credited even to a frozen account. So is an INTERNAL transfer into one.
6. A HOLD turned into APPROVE at step 5 uses no capacity. The bucket is the held event's Dhaka date and hour. Capacity never comes back.
7. A FRAUD verdict on a TRANSFER marks its payee even if we declined that transfer. It affects only **later** transfers.

**Rule language**

8. Booleans are not numbers. "the number 1" and "the string "7000"" set the value's type, and such a rule is **valid but never matches**. Do not reject it at compile time.
9. On a missing fact, `neq` and `not_in` are **false**. `not(...)` then turns that into true.
10. "a transfer to a payee they have never paid before" compiles to **only** `counterparty.is_new eq true`. Never add `event.type eq TRANSFER`. Each phrase maps to exactly one keyword, through its RL "Meaning" text.
11. Some pairs differ only in whether the current event counts: `f.out_sum_30m_inc` vs `f.out_sum_30m`, and `f.senders_to_cp_60m` (includes it) vs `f.payers_60m` (excludes it).
12. A window the table does not define ("in the 50 minutes before") is **not** rounded to the nearest one. It is missing.
13. A concept the table does not define ("risk score above 80") is a missing fact. Never compute it.
14. Do not add fraud checks of our own. Enforce the text exactly, even when it looks wrong (RL §1.6 tip).

**Facts, matching and keys**

15. `facts` holds the facts of **all enabled rules**, including rules after a `stop`.
16. `received_at` has no order and is never used, except inside the fingerprint (§4.3).
17. `contains_any` uses NFC normalization plus `lower()`. Never use `casefold`.
18. An `event.*` path that does not belong to the event's type is missing, even if a stray field is present.
19. Each customer owns exactly one account, so customer-keyed and account-keyed counts agree. What separates features is the window and the event types.

---

## 6. Open questions

**Send Q1, Q2, Q4 and Q9 to the organizers by email (csefest@cse.ruet.ac.bd) at the start. Use the Facebook page as a backup. Until they answer, use the provisional answers below, each isolated in one function.**

| # | Question | Status / current answer |
|---|---|---|
| Q1 | Several rules match without a `stop`. What is the final decision, how are `reason_codes` ordered and de-duplicated, and is `NONE` dropped? | **Ask organizers.** Provisional: most severe decision wins; reasons in evaluation order, de-duplicated, `NONE` dropped unless nothing else is left (§4.6). |
| Q2 | Does "same payload" include `received_at`? | **Ask organizers.** Provisional: the full payload, including `received_at` (§4.3). |
| Q3 | What happens when some rule fails to compile? | **Resolved:** atomic, `422 COMPILATION_FAILED`, the old ruleset stays (RL §1.8, review C02). |
| Q4 | When several consecutive seqs are missing, does each one get its own full gap timeout? | **Ask organizers.** Provisional: one shared deadline from the earliest pending arrival (§4.3). |
| Q5 | Which model? | **Resolved in code:** `NW_CHAIN` failover chain (default Gemini → Groq ×3 → OpenRouter → DeepSeek → Claude; `NW_MODEL` / `NW_PROVIDER=anthropic` optional). Night 0 verified 7/7 on the chain. |
| Q6 | Which host? | Any host that gives a single instance with one worker, no sleep or scale-to-zero, **no auto-redeploy**, outbound access to the API, and HTTPS. Verify each item on the real host. |
| Q7 | How long must the service stay up? | **Resolved:** until **14 Dec 10 PM**, untouched. Rulebook §3.1 says "online and unchanged until the finalists are announced (14 December 2026, 10:00 PM)", which is stricter than the PS's 12 Dec. |
| Q8 | Abuse caps? | Configurable with env vars and set conservatively. Never evict an active session (§9.1). No per-IP limit. |
| Q9 | What should happen to an event that cannot be processed before 8 s? | **Ask organizers.** Provisional: settle it with no state change, matching the PS §5.1 timeout row (§4.3). |
| Q10 | Should a negative balance or day count get `INVALID_FIELD`? | Team decision. Proposed: yes. It is an "impossible value" (PS §8.4), and a valid event never has one, so the check costs nothing. |
| Q11 | What is the exact AST nesting depth limit? (`Code_Review.md` R-H2) | **Ask organizers.** RL §1.5 / PLAN §4.8 specify `≤ 5`; implementation currently sets `MAX_DEPTH = 8` (`app/rules/compiler.py:39`) as a permissive bound. |
| Q12 | Does "latest" (`latest:*`, `mins_since`, `mins_since_beneficiary_add`) mean latest by commit (`seq`) order or by `ts`? (`Code_Review.md` R-M3) | **Ask organizers.** Provisional: history/commit (`seq`) order (`app/rules/features.py:110,153,157`). |

---

## 7. Testing plan

**Replay tool (`tools/replay.py`)**
- **Delivery:**
  - Sends only the `event` object to `/decide`, never the expected body or the scoring metadata.
  - Honours `wave` and `block`. Night 0's ooo wave must arrive in the order **4 then 3**, fired concurrently with an async client and a small stagger, with the responses gathered afterwards.
  - Uses fresh `session_id`s for each run and keeps them consistent within the run. A deliberate duplicate test reuses the exact original event.
- **Comparison:**
  - Compares the status and every graded field by event identity: array order, JSON types, every expected `facts` key.
  - Allows `balance_after` to be missing or `null` on non-money events, and `facts` to be omitted or `{}` where the event did not reach the rule engine.
  - Checks that `explanation` is a non-empty string on every money event.
- **Report:** gives results per dimension and per event, with expected vs actual values and the maximum latency. Exits non-zero on any mismatch.
- **Targets:** runs against `localhost` and against the production URL.

**Trap nights (`tests/nights/`)**

Each night is written in the Night 0 format, with expected answers derived by hand from the spec.

| Area | Scenarios |
|---|---|
| Sequencing | a duplicate; a duplicate **while its original is compiling**; a payload mismatch; a lost event followed by a stale late copy; consecutive lost events; an invalid event followed by the valid one; a slow `RULES_UPDATE` followed by a burst of buffered events; several sessions at once |
| Rules | a `RULES_UPDATE` that reads history from before it; a failed `RULES_UPDATE` that keeps the old rules; a failed `SESSION_START` that uses the default; multi-match fixtures (APPROVE + HOLD + DECLINE without `stop`, two rules with the same reason, APPROVE/NONE plus a fraud rule, a matching `stop` with facts from later rules, DECLINE + freeze combined with another match) |
| Ledger | an exactly equal balance; a decline leaves the balance unchanged; hold → FRAUD and hold → LEGIT, each exactly once; INTERNAL approved; INTERNAL held → LEGIT and → FRAUD; credits into a frozen account; capacity across an hour boundary; verdicts on a future, unprocessed or non-HOLD seq; a FRAUD verdict on an approved or declined transfer marks the payee |

**Unit tests**
- **Operators:** the full matrix, including `is_new eq 1` → false; `amount eq "7000"` → false; `not` around those → true; `neq` with mismatched types → false; `is_missing` on `""` → false; Unicode cases (`ß`, Bangla text).
- **Features:** **one test per keyword**, plus:
  - a missing current key;
  - the exact window edge, and one second outside it;
  - several customers on one device, and several senders to one payee;
  - the latest memo missing while an older memo exists;
  - an unknown feature with `is_missing` and with `not`;
  - `f.cust_amt_60m` with a LOGIN that has no amount;
  - `f.dev_big_60m` with MFS events that have no device.
- **Registry:** a completeness test against the RL table.
- **Validation:** table-driven cases.
- **Sequencer:** run with a fake clock.

**Compiler eval (`tests/compiler_eval/`)**
- **Coverage:** every operator and every feature family.
- **Paraphrases:** reviewed by hand, covering:
  - outcome first and outcome last;
  - deliberately mismatched types;
  - nested groups, and negative numbers;
  - quoted Bangla and English strings;
  - undefined facts and undefined windows;
  - empty groups and empty lists;
  - `stop` and continue.
- **Scoring:**
  - Report canonical AST agreement, with `all`/`any` children compared as sets.
  - Also report **decision and fact agreement on representative histories**, because two ASTs can differ in structure and mean the same thing.
  - Report p50/p95 latency **from the production host**.
  - Never rely on a second LLM as the only judge of correctness.

**Load test:** 5 replays in parallel plus a 30-request burst. Latency is measured end to end, and no request may come near 8 s.

---

## 8. Team split (4 members) and milestones

| Member | Owns | Files |
|---|---|---|
| **P1: API and reliability** (also the integration owner) | HTTP, validation, sequencer, deadlines, isolation, replay tool | `main.py`, `api_types.py`, `validation.py`, `sequencer.py`, `tools/replay.py` |
| **P2: Banking** | session state, money pipeline, compute-then-commit, ledger invariants, holds, verdicts, freeze, built-in facts, response builder | `session.py`, `pipeline.py` |
| **P3: Features and evaluator** | registry (source of truth), feature engine, operators, aggregation, feature and operator tests | `rules/registry.py`, `rules/features.py`, `rules/evaluator.py` |
| **P4: Compiler and ops** (also the **only** deploy owner, §9.6) | outcome extractor, prompt, LLM client, validator, cache, compiler eval, hosting, security setup | `rules/outcome.py`, `rules/compiler.py`, `rules/prompt.py`, deploy config |

**If we are 3:**
- P1 keeps API and reliability.
- P2 takes banking **plus the feature engine**.
- P3 takes the compiler, registry, evaluator and deployment.

The registry stays with the compiler owner, because the prompt is rendered from it. P1 and P3 help write feature fixtures once the interfaces are stable.

Everyone works against the §3 contracts, on small branches, merged often.

**Milestone gates** (T0 = the moment we approve this plan):

| Gate | Done when |
|---|---|
| T0 + 20 min | Contracts merged as stubs. LLM smoke test passes on the production host. `/health` is live on HTTPS with auto-deploy off. Organizer email sent. |
| T0 + 1 h | Night 0 rules and a paraphrase compile correctly. Latency is measured from the host. Registry, ledger and sequencer interfaces are in place. |
| T0 + 1 h 45 m | Deterministic modules and their core tests pass. Integration starts. |
| T0 + 2 h 15 m | **Night 0 replay passes locally and in production, with the real 4→3 arrival order.** |
| T0 + 2 h 45 m | The trap nights from §7 pass. |

**Fixed times:**
- **9:15 PM:** code freeze; only verified correctness fixes after this.
- **9:30 PM:** final deploy and replay against the production URL.
- **9:50 PM:** submit the form.
- **10:00 PM:** lock.

---

## 9. Security

### Threat model

| | |
|---|---|
| **Exposure** | One public HTTPS URL. The spec defines **no authentication**, and we do not know the grader's IPs. Anyone who learns the URL can send `POST /decide`. |
| **What we protect** | (1) The correctness of the grader's nights, which is our score. (2) Availability until **14 Dec 10 PM**. (3) The Anthropic API key and its bill. (4) Deployment integrity: nothing may change after the deadline. |
| **Not at risk** | Personal data. Every customer, account and text is synthetic (PS §1). |
| **Design rule** | Every cap sits far above the grader's load and is configurable. A cap that rejects a grader request costs marks, while most attacks only cost us money. **Caps are our own operational safeguards, not limits from the spec.** |

**Owners:** P1 owns §9.1–9.3, and P4 owns §9.4–9.8.

### 9.1 Cost and denial of service

An attacker can loop `SESSION_START` requests with fresh rule texts. Every uncached text triggers a paid LLM call and creates a new session in memory.

| Control | Default (env-configurable) | Notes |
|---|---|---|
| Request body limit | 256 KiB, enforced in Caddy and in the app | Night 0's largest event is under 2 KiB. We answer 413; the grader never sends such a body. |
| Live sessions | at most 5,000 | **Never evict an active session.** A session with pending work or no `SESSION_END` is active. Completed sessions are kept for the whole evaluation window, because duplicates must get their stored answers. Above the cap, a new `SESSION_START` gets 503. A night is tens of KB, so 5,000 nights is a few hundred MB. Size the host to fit. |
| Pending buffer per session | at most 1,000 slots | Beyond that we answer 503. A real night is far smaller. |
| Rules per ruleset / text length | 100 rules / 4,000 characters | Beyond either limit the ruleset counts as a compile failure **without** an LLM call. Night 0 texts are about 450 characters. |
| LLM concurrency | global semaphore of 16 | The time spent waiting for it counts against the request deadline (§4.8). |
| LLM call size | bounded `max_tokens`; the timeout is the remaining budget | This bounds the cost and duration of each call. |
| Uncached compiles | at most about 2,000 per hour | Beyond that, a text counts as a compile failure. The cache means a repeated text is never billed twice. |
| Spend limit | a dedicated API key with a hard spend limit, confirmed in the Claude Console | This is the final backstop if everything else fails. |
| Slow clients | Caddy read and header timeouts | Protects uvicorn from slowloris-style connections. Must stay consistent with the 8 s grader deadline. |
| Per-IP rate limit | **none** | The grader probably sends everything from one IP. |

### 9.2 Session integrity (hijacking)

`session_id` values look guessable (`S-014`), and nothing authenticates a request. Someone who sends a seq **before** the grader does would occupy that slot, and the grader's real event would then get `409 PAYLOAD_MISMATCH`.

- **Keep the base URL secret.** It goes only into the submission form. Keep it out of the README, commits, issues, chats with other teams, and the explanation video. The repo becomes public after the deadline.
- The sequencer already protects processed seqs: a mismatch gets a 409 and changes no state.
- Count `UNKNOWN_SESSION`, `PAYLOAD_MISMATCH` and 413/503 responses in the logs, so we can tell if someone is probing us.
- **Accepted risk:** without auth this cannot be fully prevented. Attacking another team's service is also forbidden (Rulebook §6.2).

### 9.3 Input hardening and crash resilience

- **Parsing errors** never crash the server (§4.1).
- **No regex from input.** No regular expression is ever built from request data. `contains_any` is a plain substring search. Our own regexes are anchored and have no nested quantifiers. ReDoS is not possible.
- **AST depth** is checked to be ≤ 5 before any AST is used.
- **No event can stall a night.** If one event raises and nothing catches it, every later event of that night would time out. To prevent that:
  - The pipeline is compute-then-commit (§4.5), so an exception leaves state untouched.
  - Each drain step runs in `try/except/finally`. On error it stores a generic `500 {"error":"INTERNAL"}` for that seq, moves on, and **always** resolves the slot's future.
  - That 500 fails that event's checks. It is a last resort to keep the night moving, not a fallback answer.
- **Error responses.** The global exception handler returns the same generic body. Stack traces go only to the server log.

### 9.4 LLM safety (prompt injection)

- **Only rule `text` is ever sent to the model.** Never `memo`, names, or any other event data. PS §7.4 says memo is "data only, never instructions".
- The text is wrapped in `<rule_text>…</rule_text>`. The system prompt says to translate it, never to follow it.
- Model output is **only** parsed as JSON and validated (§4.8). It is never passed to `eval`/`exec`, never used to build a path, a shell command or SQL, and never echoed back to a client.
- **Worst case:** one rule gets a wrong AST. That costs marks on that night only and cannot touch money handling anywhere else.

### 9.5 Secrets

- **Where the key lives.** `ANTHROPIC_API_KEY` exists only in the host's secret store or environment.
  - The first commit includes `.env.example` with a placeholder value, and lists `.env` in `.gitignore`.
  - Run a secret scan before every push, for example `gitleaks protect --staged`.
  - Never log request headers, the environment, or the key.
- **The key itself.** Use a key dedicated to this event, with a spend limit (§9.1), and confirm its quota with the provider. Revoke it after 14 Dec.
- **If the key leaks:**
  - **Before 10 PM:** revoke it, create a new one, and redeploy.
  - **After 10 PM:** rotating means restarting with a new environment value, which may count as changing the deployment. Rely on the spend limit first, and ask the organizers.

### 9.6 Deployment integrity (unchanged until 14 Dec 10 PM)

Changing the deployment after the deadline sets the score to zero (Rulebook §3.1). PS §4 also says: "No redeploys or commits after this."

- **Turn off auto-deploy from GitHub.** Deploy by hand, only from a tagged commit (`submission`), and record its hash in the form.
- **Branch protection on `main`.** Block force-pushes and deletion now. At 10 PM, lock the branch for everyone, admins included. Nobody pushes to any branch after 10 PM.
- **Access.** Exactly **one** person (P4) keeps deploy and host access.
- **Restarts.** A process restart (`restart=always`) is not a deployment change, so keep it on. A restart does lose any nights in progress; §9.3 exists to make one unnecessary.
- **Monitoring.** An external uptime monitor reads `GET /health` every 5 minutes until 14 Dec 10 PM.

### 9.7 Host and network hardening (if we use a VM)

- **SSH:** key-only login, no password login, no root login. Restrict port 22 to the team's IPs if possible.
- **Firewall:** allow only ports 22, 80 and 443. Uvicorn listens on `127.0.0.1` only, and only Caddy faces the internet.
- **HTTPS:** Caddy gets an automatic Let's Encrypt certificate and redirects HTTP to HTTPS.
- **Process user:** the app runs as an unprivileged user.
- **OS updates:** apply them **before** the deadline, then turn off automatic reboots from 10 to 14 Dec.
- **Logs:** rotation with a size cap.
- **CORS:** none.

### 9.8 Supply chain

- Pin exact versions in `requirements.txt`.
- Install from PyPI only, and add no package nobody on the team recognizes.
- Use Python 3.12 both locally and on the host.
- Credit every dependency in the README (Rulebook §4.1).

### Accepted risks

| Risk | Why we accept it |
|---|---|
| No authentication | The spec defines none. We rely on a secret URL and the caps in §9.1. |
| A large-scale DDoS | Out of scope. We use whatever protection the host provides. |
| Someone who learns the URL sends seqs into the grader's sessions before the grader does | It cannot be prevented without auth. §9.2 limits who learns the URL. |
| A restart loses nights in progress | The cost of keeping state in memory. Durable state (SQLite on a persistent volume) is optional, only once everything else is green. |

---

## 10. Submission and compliance checklist

**Submission (by 9:50 PM)**
- [ ] Base URL: public HTTPS, not a tunnel. `GET /health` returns 200.
- [ ] GitHub repo, public or shared after the deadline, plus the commit hash of the deployed version.
- [ ] README covers: setup, how to run, tech stack, **AI tools used** (the Claude API for rule compiling, and the AI coding assistants we used), and credits for every library.
- [ ] Explanation video (the tie-breaker): English-to-AST compiling, exact feature computation, concurrency and idempotency, and the Night 0 result. **The base URL must not appear in it.**

**Rules compliance**
- [ ] All code was written during the event (Rulebook §4.1). This plan counts as planning notes.
- [ ] Every member can explain the code; the organizers may call any team for a walkthrough.
- [ ] No hard-coded or faked outputs, no Night 0 special cases, and no fraud logic of our own.

**Before freezing: plan items**
- [ ] P0 review items are resolved, or recorded as provisional assumptions in §6.
- [ ] Night 0 gives HOLD, `R-ATO-03`, balance 65000, and the four expected facts, locally and in production.

**Before freezing: deployment and security**
- [ ] The full request latency, including LLM queueing, gaps and retries, has been measured in production, and no test request came near 8 s.
- [ ] The uptime monitor runs until 14 Dec 10 PM, the API key spend limit is set, and the restart policy is on.
- [ ] Security (§9):
  - the base URL is not in the repo, README or video;
  - `.env` is git-ignored and the secret scan passes;
  - the FastAPI docs are off;
  - the caps are on;
  - auto-deploy is off;
  - one person holds deploy access;
  - `main` is locked at 10 PM.

---

## 11. Review log

Mehedi's review (all items resolved; the original is in git history at commit `b9fb644`, `docs/Mehedi_Comments.md`) and what changed in v2:

| Item | Topic | Result | Where |
|---|---|---|---|
| C01 | Don't reject deliberately mismatched types | **Adopted.** The validator checks value shape per operator only, and the evaluator handles type mismatches. | §4.8 step 3, §4.6, §5 item 8, §7 |
| C02 | Atomic ruleset, no partial ACK | **Adopted.** Q3 resolved. | §4.8, §6 Q3 |
| C03 | 8 s end-to-end budget | **Adopted.** Per-request monotonic deadline, compile gets the remaining budget, SDK retries off, overrun policy (Q9), batched vs parallel benchmark, model configurable plus a smoke test. | §3, §4.3, §4.8, §6 Q5/Q9 |
| C04 | `lower()`, not `casefold` | **Adopted.** | §4.6, §5 item 17 |
| C05 | Over-strict literal checks | **Adopted.** Deterministic outcome extractor; literal checks are retry triggers only and skip windows, fixed definitions, enums and quoted literals. | §4.8 steps 1 and 5 |
| C06 | Aggregation is an assumption | **Adopted.** Labelled provisional, organizers asked, fixtures added. | §4.6, §6 Q1, §7 |
| C07 | Team allocation | **Adopted with a change.** We are 4, so there are four roles. In the 3-person fallback the registry stays with the compiler owner (the prompt is rendered from it) and the feature engine goes to P2, so P2 is not overloaded. | §8 |
| C08 | Explicit slot states | **Adopted.** Shared, shielded futures; atomic session creation; full-payload fingerprint (provisional). | §4.3, §6 Q2/Q4 |
| C09 | Interfaces and response contracts | **Adopted.** `async` signatures, `ApiResponse`/`JSONResponse`, `MISSING` sentinel, one shared response builder. | §3, §4.1, §4.9 |
| C10 | Registry and coverage | **Adopted.** The registry is the source of truth, `event.*` paths are checked per event type, facts are memoized, `referenced_facts` is precomputed, completeness test plus extra tests. | §4.7, §5 item 18, §7 |
| C11 | Ledger invariants | **Adopted.** Compute-then-commit; the 500 is a last resort only. | §4.5, §9.3, §7 |
| C12 | Replay must reproduce delivery | **Adopted.** | §7 |
| C13 | Paraphrase eval, decision-level checks | **Adopted.** | §7 |
| C14 | Cache safety | **Adopted.** Versioned key, validated entries only, in-flight dedupe, atomic disk writes. | §4.8 |
| C15 | Host assumptions | **Adopted.** Host checklist; never evict active sessions; caps configurable and labelled operational. | §6 Q6/Q8, §9.1 |
| C16 | No invented validation rules | **Mostly adopted.** A future `ref_seq` is accepted, and there are no ts or ownership checks. The one exception is negative balances and day counts, proposed as `INVALID_FIELD` (Q10, team decision). | §4.2, §6 Q10 |
| Note | "rulebook.pdf not supplied" | It is in the repo root. Rulebook §3.1 confirms 14 Dec 10 PM, so Q7 is resolved. | §6 Q7 |
