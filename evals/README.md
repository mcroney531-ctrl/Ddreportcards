# Phase A evaluation harness

Compares the GM Assistant's **baseline** prompt (pre-Phase-A) with the
**candidate** (Phase A) by running production's own chat loop, tools and
prompt builder for both. The prompt text is the only thing that differs.
Nothing here changes `/chat` or adds a production code path.

| File | What it does |
|---|---|
| `run_eval.py` | `smoke` calls every chat tool once, with no model calls. `paid` runs `cases.json` for both variants under a hard spend cap. |
| `frontend_capture.js` | Runs the real GM Command `index.html` in headless Chromium and captures its half of the prompt. |
| `build_snapshots.py` | Writes the full combined prompt per variant and situation, plus the instruction inventory, to `tests/fixtures/prompt_snapshots/`. |
| `instruction_inventory.py` | Every directive by source and topic; ownership rules; the conflict list. |
| `baseline_chat_prompt.py` | A verbatim pre-Phase-A copy of `chat_prompt.py`, pinned by a test. |
| `cases.json` | Six cases: C1 replays the Jones/Montgomery conversation against today's rosters; C2–C5 branch from its first turn; C6 covers intel. |
| `eval_intel.json` | Synthetic League Intel ("Marcus"). No real notes. |
| `runs/` | Approval files. Adding one in a push is what triggers a paid run. |

CI runs in `.github/workflows/phase-a-eval.yml`, only on pushes to
`claude/phase-a-conversation-quality`.

## One-time credential setup (owner)

1. In the Anthropic Console, create a **separate workspace**, for example
   `gm-eval`.
2. In that workspace's limits, set a **monthly spend limit of $10**. This is
   a backstop: the harness stops itself at $3 per variant before this is
   reached, and the Console limit may not apply instantly.
3. Create an **API key in that workspace**. Never paste it into chat, a file
   or a commit.
4. In GitHub, go to **mcroney531-ctrl/Ddreportcards → Settings → Secrets and
   variables → Actions → New repository secret**:
   - Name: `ANTHROPIC_EVAL_API_KEY`
   - Value: the key from step 3
5. Leave the production key (on Render) alone. The harness never uses it.

The secret reaches only the `paid` job, from pushes to this branch. GitHub
masks it in logs, and the harness refuses to save any output containing a
key-shaped string.

## Approving a paid run

A paid run happens only when a push adds exactly one file under
`evals/runs/`, shaped like this:

```json
{"run_id": "phase-a-1", "approved_by": "owner (in chat)", "approved_on": "YYYY-MM-DD",
 "cap_usd_per_variant": 3, "variants": ["baseline", "candidate"]}
```

The cap is clamped to `HARD_CAP_USD` ($3) in code, whatever the file says.

## Spend control

- Every model round reserves its maximum possible cost before the call: the
  counted input plus the full `max_tokens` of output, at the production
  prices in `budget.MODEL_PRICING` (`claude-sonnet-5`: $2 / $10 per million
  tokens).
- It settles to the actual cost afterwards. A failed call keeps its
  reservation.
- The first refused reservation or model API error stops the whole run:
  no further requests go to either variant. Partial results are still
  reported, and the ledger records `run_stopped` (reason, case, turn,
  variant, and an error kind only, never the raw message) plus
  `completed_turns` per variant.
- SDK retries are off (`max_retries=0`), and the harness never retries.
- Spend is tracked under a fixed key per run, so the cap can't reset at
  midnight UTC.
- `ledger.json` reports actual tokens and dollars per variant.

## Comparable evidence

Both variants share one cache of tool responses. The first identical call
goes live; every later one replays the recorded response. Turns alternate
between variants, so a run cut short leaves both with equal coverage. The cache is saved with the results.

## B1 (football reasoning)

**What's compared.** The `b1` comparison sets Phase A as deployed against B1:
- **Baseline:** `evals/b1_baseline_chat_prompt.py`, a verbatim copy of `chat_prompt.py` at f3ed767, with the tool definitions as deployed (`evals/b1_baseline_tools.json`). Its app text comes from gm-command `main`.
- **Candidate:** `chat_prompt.py` and `api.CHAT_TOOLS` on this branch. Its app text comes from the gm-command B1 branch.

Both variants run on corrected data, because this branch pins the dynasty-core stats fix. The only differences between them are the prompt text and the tool descriptions.

**Cases.** `evals/cases_b1.json` holds three cases:
- **T1:** the six-player trade, cold, then the user's argument.
- **J1:** the offensive-environment argument.
- **P1:** a proportion control.

The partner is "Dale", a synthetic name (`evals/eval_intel_b1.json`). An approval chooses cases with `case_ids`, so the trade can run first.

**The held-out case** is never committed. It arrives through the `EVAL_HELDOUT_CASES` repository secret as `{"cases": [{"id": "H1", "turns": ["..."]}]}`, and only when the approval sets `include_heldout: true`. The harness never prints it. Every file that contains it is sealed before upload.

**Workflow.** `.github/workflows/b1-eval.yml` runs on pushes to `claude/b1-football-reasoning`, with the same spend guards as Phase A:
- the paid job runs only on a newly added approval file, and only on a run's first attempt;
- the harness refuses consumed run ids;
- spend is capped at min(cap, $3) per variant;
- the client makes no retries, and the run stops on the first error.

**What the ledger records.** Spend, tokens and the tool-cache summary, plus per turn: model rounds, tool calls, whether the 5-round limit was hit, whether there was no final text, seconds, and dollars. It never records case text.

**Sealing.** Results are sealed to every public key in `evals/keys/` (a review key and an owner-held recovery key), so either private key opens them. See `evals/KEYS.md` for fingerprints, recovery and rotation, and for the B1 key lost on 2026-12-10.

Example approval (tranche 1: the trade only):

```json
{"run_id": "b1-1", "approved_by": "owner (in chat)", "approved_on": "YYYY-MM-DD",
 "cap_usd_per_variant": 2.5, "variants": ["baseline", "candidate"], "comparison": "b1",
 "cases_file": "evals/cases_b1.json", "case_ids": ["T1"], "intel_file": "evals/eval_intel_b1.json"}
```
