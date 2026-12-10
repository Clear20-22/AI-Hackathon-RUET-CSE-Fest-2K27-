# Team instructions: who does what until 10 PM

**Read this first.** Four roles, each with its own files, so nobody edits the same file as someone else.
The design is in [PLAN.md](PLAN.md); the code is already on `main` (PRs #3, #4).

## 1. Roles

The names below are a proposal. Swap them if you agree on something else, but keep **one person per role**.

| Role | Proposed | Owns (only this person edits these) | Main job |
|---|---|---|---|
| **Coder** | Jubayer (`Clear20-22`) | `app/**`, `requirements.txt`, `Dockerfile` | Fix bugs and make the changes the others ask for |
| **Reviewer** | Mehedi (`hasanmehediii`) | `docs/Code_Review.md`, `README.md`, `docs/PLAN.md` | Review every PR, merge PRs, keep docs true |
| **Edge cases** | Akram (`Md-Akram-Khan`) | `tests/test_edge_akram.py`, `tests/nights/**`, `tools/**` | Break the service with spec traps; turn each one into a test |
| **Security and deploy** | RobBunny (`RobBunny`) | `render.yaml`, `deploy/**`, `.gitignore`, `.env.example`, GitHub settings, Render dashboard | Deploy, secrets, caps, branch lock, uptime |

### Everyone, on top of their role

All four of us **hunt edge cases** and **review code** all the time, not only the owner of that role.

- **Edge cases:** whenever you spot a spec trap or a suspicious behaviour, write a test for it in **your own
  file**, `tests/test_edge_<yourname>.py` (for example `tests/test_edge_jubayer.py`). Because each person has
  their own file, nobody's tests conflict. A test that shows a real bug is marked
  `@pytest.mark.xfail(reason="bug: ...")` and gets an issue for the Coder. Akram (Edge cases) keeps the overall
  list of PLAN.md §5 traps and checks which ones are still untested.
- **Code review:** read every PR, even if you are not the Reviewer, and leave comments on anything wrong or
  unclear. Use **Comment**, not **Approve**: the Reviewer (Mehedi) still gives the final approval and does the
  merge, so there is one decision per PR.
- **Spare 10 minutes?** Pick an untested trap from PLAN.md §5 or an open PR, say in the group which one you took
  so two people don't take the same one, and do it.

**Never edit a file you don't own.** If you need a change in someone else's file, open an issue or ask in the
group with the file and the exact change. The existing tests (`tests/test_core.py`, `test_features.py`,
`test_traps.py`, `test_night0.py`, `conftest.py`) belong to the Coder; Edge cases adds **new** files instead.

## 2. How we work with git

1. Always start from the latest `main`: `git checkout main && git pull`.
2. One branch per task, named `<role>/<topic>`, for example `edge/stale-seq`, `coder/fingerprint`,
   `sec/render-env`, `review/pr-7`.
3. Small PRs (one topic each). Open the PR as soon as it is ready; don't sit on it.
4. **Reviewer merges**, using **Squash and merge**. Nobody pushes straight to `main`.
   The Coder may merge the Reviewer's own docs PRs.
5. Before opening a PR, run the tests:
   ```bash
   .venv/bin/python -m pytest -q tests
   ```
   A PR with failing tests is not merged, except for a new edge-case test that shows a real bug. Mark it
   `@pytest.mark.xfail(reason="bug: ...")` and open an issue for the Coder.
6. If `main` moved while you worked: `git pull --rebase origin main` on your branch, then push again.
7. Delete your branch after it is merged.

**Never commit:** API keys (`.env` is git-ignored; keep it that way), the Render base URL, or anything from
another team.

## 3. Setup (everyone, 5 minutes)

```bash
git clone https://github.com/Clear20-22/AI-Hackathon-RUET-CSE-Fest-2K27-.git && cd AI-Hackathon-RUET-CSE-Fest-2K27-
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q tests            # expect: 18 passed
```

The tests use a stub in place of the LLM, so they need no API key.

## 4. Task list per role

### Coder (`app/**`)
- [ ] **LLM provider.** Claude (no credit), Groq (free tier: about 1 rule per minute) and DeepSeek (balance 0)
      are all blocked. Get one with credit, then set it as the default and smoke-test Night 0.
- [ ] Compiler: one call per ruleset instead of per rule, a shorter prompt, and fallback to another Groq model on
      429.
- [ ] Review items from PR #5 (`docs/Code_Review.md`), after the team decides:
      R-B2 fingerprint and `received_at` (PLAN Q2), R-H2 `MAX_DEPTH`, R-M1 wait budget, R-M2 hard-coded `amount`,
      R-M3 "latest" ordering.
- [ ] Fix every issue that Edge cases opens.

### Reviewer (docs + merging)
- [ ] Merge Akram's review (PR #5, `docs/Code_Review.md`); from then on you own that file.
- [ ] Review each PR within 10 minutes: does it match PLAN.md and the spec, are there tests, does it touch only
      the author's files?
- [ ] Keep `README.md` correct (AI tools used, library credits, run steps). **No base URL in it.**
- [ ] Update PLAN.md §6 when the organizers answer Q1, Q2, Q4 or Q9.

### Edge cases (`tests/test_edge_*.py`, `tests/nights/`)
- [ ] One test per item in PLAN.md §5 (19 spec traps) that is not covered yet. Check the existing test files
      first to avoid duplicates.
- [ ] Write new nights in the Night 0 file format in `tests/nights/` and run them with `tools/replay.py`.
- [ ] Compiler paraphrase set: write 15–20 rule texts in the desk's style (outcome first/last, nested groups,
      undefined window, "the number 1", quoted Bangla, empty list) with the expected AST. Coder runs it once an LLM
      works.
- [ ] Each bug found: an xfail test plus an issue for the Coder.

### Security and deploy (`render.yaml`, `deploy/`, settings)
- [ ] Render: Blueprint from this repo, service name `nw-d6a84de787` (unguessable, keeps the URL secret),
      plan **Starter** (free sleeps), env vars `NW_PROVIDER` + the key. Then **Settings → Auto-Deploy: No**.
- [ ] After deploy: `curl <url>/health`, then `python -m tools.replay problem_set/Night_Watch_Night_0.json --url <url>`.
      Share the URL **only** in the team chat, never in the repo, the video or another channel.
- [ ] GitHub `main` protection now: block force-push and deletion. At 10 PM: lock the branch.
- [ ] Before 9:15 PM: check that no key or URL is in git: `git log -p | grep -E "sk-|gsk_|onrender.com"` should
      find nothing.
- [ ] Uptime monitor on `/health` every 5 minutes until 14 Dec 10 PM.
- [ ] After 14 Dec 10 PM: revoke every API key that was shared in a chat.

## 5. Shared deadlines (Bangladesh time, today)

| Time | What |
|---|---|
| **9:15 PM** | Code freeze. Only verified correctness fixes after this, merged by the Reviewer. |
| **9:30 PM** | Final deploy (Security), then Night 0 replay against the production URL. |
| **9:50 PM** | Submit the form: base URL, repo, commit hash, explanation video. |
| **10:00 PM** | Lock. No commits, pushes or redeploys until 14 Dec 10 PM. |

## 6. Ground rules

- All code is written during the event (Rulebook §4.1). Everyone must be able to explain their part.
- No hard-coded answers, no Night 0 special cases, no fraud logic of our own.
- When the spec is unclear: do not guess silently. Write it in the group, and record the decision in PLAN.md §6.
