"""Evaluation harness: baseline vs. candidate prompt, same everything else.

Comparisons (approval field "comparison"):
  phase-a  pre-Phase-A prompt (evals/baseline_chat_prompt.py) vs Phase A as
           deployed (evals/b1_baseline_chat_prompt.py). Both use the pre-B1
           tool definitions (evals/b1_baseline_tools.json).
  b1       Phase A as deployed, with the pre-B1 tool definitions, vs B1
           (chat_prompt.py with api.CHAT_TOOLS). Same corrected data for both.

What runs is production code: api.run_chat_loop (the /chat tool loop),
api.CHAT_TOOLS, api._execute_chat_tool (the real tools), and
chat_prompt.build_chat_system. The ONLY difference between variants is the
prompt text: evals/baseline_chat_prompt.py (pre-Phase-A) vs chat_prompt.py,
plus the app's half of the prompt captured by frontend_capture.js from
gm-command main (baseline) and the Phase A branch (candidate).

Modes
  smoke  No model calls. Calls each tool once from wherever this runs and
         reports which upstream services answer. Costs nothing.
  paid   Runs evals/cases.json for both variants. Refuses to start without a
         committed approval file (evals/runs/<id>.json) and the
         ANTHROPIC_EVAL_API_KEY environment variable.

Spend control (paid)
  * Each variant gets its own budget store with a cap of
    min(approval cap, HARD_CAP_USD) and a fixed key, so the run's total
    can't reset at midnight UTC.
  * The production loop reserves every model round's upper bound before the
    call (counted input plus the full max_tokens of output, at
    budget.MODEL_PRICING) and settles it to actual usage afterwards. A
    failed call keeps its reservation. A refused reservation ends the
    variant; whatever finished is reported.
  * The Anthropic client has max_retries=0, so the SDK can't retry and bill
    more than one attempt per reservation. The harness never retries.
  * The Anthropic workspace limit on the evaluation key is a backstop only.

Comparable evidence
  Tool calls go through a cache shared by both variants (key: tool name,
  canonical input, latest user text). The first call to a key goes live and
  is recorded; every later identical call, including by the other variant,
  replays the same response. Cases run variant-interleaved, so live misses
  land minutes apart. The cache is saved, so a rerun can replay it exactly.

Outputs (--out): per-variant transcripts with tool calls and results, a
usage and cost ledger, the tool cache, and a blind copy of the transcripts
labelled A/B with the mapping in a separate file. Nothing written contains a
credential: the output directory is scanned before the run ends.
"""
import argparse
import asyncio
import collections
import copy
import hashlib
import json
import os
import pathlib
import random
import re
import sys
import time
from unittest import mock

import anthropic
import httpx
from fastapi import HTTPException

import api
import budget
import chat_prompt
from evals import b1_baseline_chat_prompt, baseline_chat_prompt
from evals.source_snapshot import SourceSnapshot, frozen_clock

HERE = pathlib.Path(__file__).resolve().parent
HARD_CAP_USD = 3.00
# Every comparison in one approval together. Enforced before dispatch: the
# per-variant caps the run will use can't add up to more than this.
AGGREGATE_HARD_CAP_USD = 10.00
PRE_B1_TOOLS = json.loads((HERE / "b1_baseline_tools.json").read_text())
A9 = ("When evaluating trades give a clear verdict.", "When he asks for a verdict, give a clear one.")
A10 = ("so a live lookup OVERRIDES it: call ",
       "so when one of those facts matters to your answer, a live lookup overrides it: call ")
B1_APP = ("Keep responses concise — this is a mobile app.",
          "Keep responses tight for a phone: cut repetition and filler, never the football reasoning.")
# variant -> (prompt module, tool definitions; None = api.CHAT_TOOLS), plus the
# only app-text edits the two captured app prompts may differ by.
COMPARISONS = {
    "phase-a": {"baseline": (baseline_chat_prompt, PRE_B1_TOOLS),
                "candidate": (b1_baseline_chat_prompt, PRE_B1_TOOLS), "app_edits": (A9, A10)},
    "b1": {"baseline": (b1_baseline_chat_prompt, PRE_B1_TOOLS),
           "candidate": (chat_prompt, None), "app_edits": (B1_APP,)},
    # Layer 1 ladder: the B1 prompt and app on both sides, one tool change each.
    # R1a: evidence shaping alone (the profile, with its headlines switched off).
    "r1a": {"baseline": (chat_prompt, None),
            "candidate": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL], {"profile_headlines": False}),
            "app_edits": (), "app": "candidate", "intervention_tools": ["get_player_profile"]},
    # R1b: on-demand news access alone.
    "r1b": {"baseline": (chat_prompt, None),
            "candidate": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_HEADLINES_TOOL]),
            "app_edits": (), "app": "candidate", "intervention_tools": ["get_player_headlines"]},
    # R1a'/R1b': the same interventions with tool-selection guidance.
    "r1a2": {"baseline": (chat_prompt, None),
             "candidate": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL],
                           {"profile_headlines": False, "prompt_edits": "R1A_PROMPT_EDITS"}),
             "app_edits": (), "app": "candidate", "intervention_tools": ["get_player_profile"]},
    "r1b2": {"baseline": (chat_prompt, None),
             "candidate": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_HEADLINES_TOOL],
                           {"prompt_edits": "R1B_PROMPT_EDITS"}),
             "app_edits": (), "app": "candidate", "intervention_tools": ["get_player_headlines"]},
    # R3': Layer 2 on top of the R1a' foundation. Both sides: B1 prompt with
    # the R1a' selection edits, today's tools plus the profile (headlines
    # off). The candidate adds the reasoning workflow; nothing else differs.
    "r3p": {"baseline": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL],
                         {"profile_headlines": False, "prompt_edits": "R1A_PROMPT_EDITS"}),
            "candidate": (chat_prompt, api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL],
                          {"profile_headlines": False, "prompt_edits": "R1A_PROMPT_EDITS", "loop": "reasoning"}),
            "app_edits": (), "app": "candidate", "intervention_loop": True},
    # R2: the Layer 2 workflow alone (begin_evaluation, football-only research,
    # validated assessment, judgment), with today's tools.
    "r2": {"baseline": (chat_prompt, None),
           "candidate": (chat_prompt, None, {"loop": "reasoning"}),
           "app_edits": (), "app": "candidate"},
    # R3: Layer 1 tools with and without the workflow.
    "r3": {"baseline": (chat_prompt, api.CHAT_TOOLS + api.LAYER1_TOOLS),
           "candidate": (chat_prompt, api.CHAT_TOOLS + api.LAYER1_TOOLS, {"loop": "reasoning"}),
           "app_edits": (), "app": "candidate"},
}
# R1' (after r1-1, where neither candidate called its new tool): the same
# interventions plus the smallest prompt change that tells the model to use
# them. Candidate-only, evidence-selection sentences only; each edit must
# apply exactly once (checked by the preflight and again at run time).
R1A_PROMPT_EDITS = (
    ("for those players that means how they have played (get_player_stats), not only their value.",
     "for those players that means how they have played, not only their value: start with "
     "get_player_profile, your primary football research tool (role, usage, recent games and rates in one "
     "call), and use get_player_stats when you need more per-game detail than the profile gives."),
    ("For how he has actually PLAYED, that is a different tool: get_player_stats.",
     "For how he has actually PLAYED, that is a different tool: get_player_profile first, and "
     "get_player_stats for more per-game detail."),
    ("receiver room, pull get_player_stats for that player and for the teammates competing for the ",
     "receiver room, pull get_player_profile for that player (its position group shows the teammates' "
     "usage), and get_player_stats for per-game detail on the teammates competing for the "),
    ("Call get_player_stats for the players an evaluation turns on, when he describes how a player has "
     "looked or played, and when current role or workload is part of the argument.",
     "Call get_player_profile for the players an evaluation turns on, when he describes how a player has "
     "looked or played, and when current role or workload is part of the argument; get_player_stats is "
     "there for deeper per-game detail."),
)
R1B_PROMPT_EDITS = (
    ("3. Call get_player_news for any player whose current depth chart position, injury, or team "
     "membership is central to the answer.",
     "3. Call get_player_news for any player whose current depth chart position, injury, or team "
     "membership is central to the answer. When recent developments could change the evaluation (an "
     "injury or return, a role or depth change, a shift in performance, or something at the organization "
     "such as the quarterback, coaching or transactions), call get_player_headlines for dated reporting "
     "on him and his team. It isn't needed for every question."),
)

# The app's own feed URLs (index.html NEWS_FEEDS), recorded so the app capture
# can be served the same headlines production would have shown.
APP_FEEDS = [
    "https://www.rotowire.com/rss/news.php?sport=NFL",
    "https://www.rotowire.com/rss/news.php?sport=NFL&type=transactions",
    "https://www.espn.com/espn/rss/nfl/news",
    "https://profootballtalk.nbcsports.com/feed/",
    "https://www.cbssports.com/rss/headlines/nfl/",
    "https://www.pff.com/news/feed",
]
# Per-run context shared by both variants: the frozen date and the draft
# calendar line (production adds it to every turn).
RUN_CTX = {"today": None, "calendar": ""}
# get_trending_players' limit is part of Sleeper's URL, so the crawl records
# the values the model plausibly asks for; any other value shows as a miss.
TRENDING_LIMITS = (5, 10, 15, 20, 25, 30, 40, 50, 100)
VARIANT_PROMPTS = {"baseline": baseline_chat_prompt, "candidate": chat_prompt}
HELDOUT_ENV = "EVAL_HELDOUT_CASES"
KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")


# ── shared tool cache ────────────────────────────────────────────────────────
class ToolCache:
    def __init__(self, path: pathlib.Path):
        self.path = path
        self.entries = json.loads(path.read_text()) if path.exists() else {}
        self.misses = []

    @staticmethod
    def key(name, tool_input, latest_user_text):
        raw = json.dumps([name, tool_input, latest_user_text], sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()

    def executor(self, variant, log):
        def run(name, tool_input, latest_user_text=""):
            k = self.key(name, tool_input, latest_user_text)
            if k in self.entries:
                result, source = self.entries[k]["result"], "replay"
            else:
                result = api._execute_chat_tool(name, tool_input, latest_user_text)
                self.entries[k] = {"name": name, "input": tool_input, "latest_user_text": latest_user_text,
                                   "result": result, "first_by": variant, "at": time.time()}
                self.misses.append({"variant": variant, "name": name})
                source = "live"
            log.append({"name": name, "input": tool_input, "source": source, "result": result})
            return result
        return run

    def save(self):
        self.path.write_text(json.dumps(self.entries, indent=1, default=str))


# ── metered client ──────────────────────────────────────────────────────────
class Meter:
    def __init__(self):
        self.calls = []

    def wrap(self, client):
        meter = self
        real_create, real_count = client.messages.create, client.messages.count_tokens

        def create(**kw):
            r = real_create(**kw)
            u = r.usage
            meter.calls.append({"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                                "usd": budget.usage_cost_micro(kw["model"], u.input_tokens, u.output_tokens) / budget.USD})
            return r

        client.messages.create = create
        client.messages.count_tokens = real_count
        return client

    @property
    def usd(self):
        return sum(c["usd"] for c in self.calls)


# ── paid run ────────────────────────────────────────────────────────────────
def load_approval(path: str) -> dict:
    a = json.loads(pathlib.Path(path).read_text())
    for field in ("run_id", "approved_by", "approved_on", "cap_usd_per_variant", "variants"):
        if field not in a:
            raise SystemExit(f"approval file missing {field!r}")
    if set(a["variants"]) - set(VARIANT_PROMPTS):
        raise SystemExit("approval names an unknown variant")
    a.setdefault("comparison", "phase-a")
    for c in a.get("comparisons") or [a["comparison"]]:
        if c not in COMPARISONS:
            raise SystemExit("approval names an unknown comparison")
    if a.get("snapshot_from_run") and not a.get("source_snapshot"):
        raise SystemExit("snapshot_from_run needs source_snapshot")
    if a.get("snapshot_store") not in (None, "save", "refresh"):
        raise SystemExit("snapshot_store must be save or refresh")
    if a.get("snapshot_from_run") and a.get("snapshot_store") == "save":
        raise SystemExit("a reused snapshot is already stored; use snapshot_store=refresh to extend it")
    if a.get("snapshot_store") == "refresh" and not a.get("snapshot_from_run"):
        raise SystemExit("snapshot_store=refresh re-keeps an earlier run's ciphertext; it needs snapshot_from_run")
    consumed = json.loads((pathlib.Path(__file__).parent / "consumed_runs.json").read_text())["consumed"]
    if a["run_id"] in consumed:
        raise SystemExit(f"approval {a['run_id']!r} is already consumed; a new paid run needs a new approval")
    # A workflow re-run replays the original push, approval file included.
    # Only the first attempt of a run may spend.
    if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        raise SystemExit("refusing a re-run: only the first attempt of a workflow run may spend")
    return a


def reply_text(payload: dict) -> str:
    if payload.get("error"):
        return f"[error] {payload['error']}"
    return "".join(b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text")


_ERR_STATUS = re.compile(r"Error code: (\d{3})")
_ERR_TYPE = re.compile(r"'type': '([a-z_]+_error)'")


def classify_api_error(message: str) -> dict:
    """Public-safe summary of a model API error: status, type, and a coarse
    kind. Never the raw message (it can echo request content)."""
    status = _ERR_STATUS.search(message or "")
    etype = _ERR_TYPE.search(message or "")
    text = (message or "").lower()
    kind = ("credit_balance" if "credit balance" in text else
            "rate_limit" if "rate" in text and "limit" in text else
            "overloaded" if "overloaded" in text else "other")
    return {"status": int(status.group(1)) if status else None,
            "type": etype.group(1) if etype else None, "kind": kind}


def new_case_state(case, transcripts):
    history = []
    if "branch_from" in case:
        src = transcripts[case["branch_from"]["case"]]
        history = copy.deepcopy(src["history"][: 2 * case["branch_from"]["after_turns"]])
    out = {"case": case["id"], "turns": [], "history": history}
    transcripts[case["id"]] = out
    return out


def unavailable_source_mentions(text: str) -> int:
    import reasoning
    return sum(1 for line in re.split(r"(?<=[.!?])\s+", text or "") if reasoning.cites_unavailable_source(line))


def evidence_returned(name: str, result) -> bool:
    """Level 2 of exposure: did the call bring back usable evidence, not an
    error or an empty shell? Profile: season rates or recent games; headlines:
    at least one dated item about him or his team."""
    if not isinstance(result, dict) or result.get("error"):
        return False
    if name == "get_player_profile":
        return bool(result.get("season") or (result.get("recent") or {}).get("games"))
    if name == "get_player_headlines":
        c = result.get("counts") or {}
        return result.get("available", True) is not False and (c.get("about_player", 0) + c.get("about_team", 0)) > 0
    return True


def intervention_levels(tools: list, log: list) -> dict:
    calls = [t for t in log if t["name"] in tools]
    ok = [t for t in calls if evidence_returned(t["name"], t.get("result"))]
    return {"calls": len(calls), "returned_evidence": len(ok), "empty_or_error": len(calls) - len(ok)}


def edited_prompt(module, opts) -> str:
    """The variant's prompt text, with its approved edits (if any) applied.
    Every edit must match exactly once, or the run stops before any call."""
    text = module.CHAT_SYSTEM_PROMPT
    edits = opts.get("prompt_edits")
    for old, new in (globals()[edits] if isinstance(edits, str) else edits or ()):
        if text.count(old) != 1:
            raise SystemExit(f"prompt edit does not apply exactly once: {old[:60]!r}")
        text = text.replace(old, new)
    return text


def run_turn(variant, text, cases_doc, frontend, cache, client, out, spec=None):
    """One user turn for one variant. Returns ("ok", None), ("budget", detail)
    or ("api_error", classification). spec = (prompt module, tool definitions)."""
    module, tools, *rest = spec or COMPARISONS["phase-a"][variant]
    opts = rest[0] if rest else {}
    contexts = {c["text"]: c for c in frontend["contexts"]}
    history = out["history"]
    history.append({"role": "user", "content": text})
    ctx = contexts.get(text, {})
    app_system = frontend["liveSystemPrompt"] + ("\n\n" + ctx["context"] if ctx.get("context") else "")
    outbound = copy.deepcopy(history)
    if ctx.get("news"):
        outbound[-1] = {"role": "user", "content": ctx["news"] + "\n\n" + text}
    with mock.patch.object(chat_prompt, "CHAT_SYSTEM_PROMPT", edited_prompt(module, opts)), \
         mock.patch.object(chat_prompt, "_conversation_stance", module._conversation_stance):
        system = chat_prompt.build_chat_system(app_system, outbound,
                                               RUN_CTX["today"] or time.strftime("%Y-%m-%d", time.gmtime()),
                                               calendar=RUN_CTX["calendar"])
    tool_log = []
    import player_profile
    headlines = mock.patch.object(player_profile, "INCLUDE_HEADLINES", opts.get("profile_headlines", True))
    try:
        with headlines:
            kw = dict(model=cases_doc["model"], max_tokens=cases_doc["max_tokens"], system=system,
                      messages=copy.deepcopy(outbound), client=client,
                      execute_tool=cache.executor(variant, tool_log), tools=tools)
            if opts.get("loop") == "reasoning":
                import reasoning
                all_p = api.get_all_players()
                names = [p.get("full_name") for p in all_p.values()
                         if p.get("team") and p.get("position") in ("QB", "RB", "WR", "TE")]
                payload = asyncio.run(reasoning.run_reasoning_loop(**kw, user_roster_ids=api._user_roster_ids(),
                                                                   player_names=names))
            else:
                payload = asyncio.run(api.run_chat_loop(**kw))
    except HTTPException as exc:
        history.pop()
        out["turns"].append({"user": text, "stopped": f"budget: {exc.status_code}"})
        return "budget", str(exc.status_code)
    if payload.get("error") and str(payload["error"]).startswith("Error code:"):
        history.pop()
        info = classify_api_error(str(payload["error"]))
        out["turns"].append({"user": text, "stopped": f"api_error: {info}"})
        return "api_error", info
    reply = reply_text(payload)
    history.append({"role": "assistant", "content": reply})
    turn = {"user": text, "reply": reply, "tools": tool_log}
    if payload.get("workflow"):
        turn["workflow"] = payload["workflow"]
    out["turns"].append(turn)
    return "ok", None


def load_cases(approval: dict, default_path: str) -> dict:
    """The cases this approval covers: its cases_file (default --cases),
    narrowed to case_ids when given, plus the held-out cases when
    include_heldout is set. Held-out cases arrive only through the
    EVAL_HELDOUT_CASES environment variable (a GitHub secret) and are never
    printed; their ids must start with "H"."""
    path = HERE.parent / approval["cases_file"] if approval.get("cases_file") else pathlib.Path(default_path)
    doc = json.loads(path.read_text())
    if approval.get("case_ids"):
        wanted = list(approval["case_ids"])
        byid = {c["id"]: c for c in doc["cases"]}
        missing = [w for w in wanted if w not in byid]
        if missing:
            raise SystemExit(f"approval names unknown case ids: {missing}")
        doc["cases"] = [byid[w] for w in wanted]
    if approval.get("max_turns"):
        # Run only the first N turns of each selected case (e.g. a cold
        # evaluation before its follow-up has been approved).
        n = int(approval["max_turns"])
        if n < 1:
            raise SystemExit("max_turns must be at least 1")
        for c in doc["cases"]:
            c["turns"] = c["turns"][:n]
    if approval.get("include_heldout"):
        raw = os.environ.get(HELDOUT_ENV, "")
        if not raw:
            raise SystemExit("include_heldout is set but no held-out cases were provided; refusing to run.")
        try:
            held = json.loads(raw)["cases"]
        except Exception:  # noqa: BLE001 - never echo the secret's content
            raise SystemExit("held-out cases are not valid JSON of the form {\"cases\": [...]}") from None
        if not held or any(not str(c.get("id", "")).startswith("H") or not c.get("turns") for c in held):
            raise SystemExit("every held-out case needs an id starting with H and at least one turn")
        doc["cases"] = doc["cases"] + held
    return doc


def capture_spec(args):
    """Write the app-capture spec for an approval: every turn's text (held-out
    included) and the approval's synthetic intel. Prints nothing about cases."""
    approval = load_approval(args.approval)
    doc = load_cases(approval, args.cases)
    intel_path = HERE.parent / approval.get("intel_file", "evals/eval_intel.json")
    spec = {"sleeper": "live", "intel": json.loads(intel_path.read_text())["intel"],
            "messages": [t for c in doc["cases"] for t in c["turns"]]}
    if approval.get("source_snapshot"):
        # The app reads the same frozen sources as the backend: recorded feeds,
        # recorded Sleeper responses, and the snapshot's clock.
        verify_snapshot(approval, args.snapshot)
        snap = SourceSnapshot.load(args.snapshot)
        spec.update(app_inputs(snap))
    pathlib.Path(args.out).write_text(json.dumps(spec))
    return 0


def verify_snapshot(approval: dict, path) -> None:
    """A reused snapshot (decrypted from an earlier run's encrypted artifact)
    must be byte-for-byte the one the approval names."""
    want = approval.get("snapshot_sha256")
    if approval.get("snapshot_from_run") and not want:
        raise SystemExit("snapshot_from_run needs snapshot_sha256")
    if want and file_sha256(path) != want:
        raise SystemExit("snapshot does not match the approval's snapshot_sha256; refusing to run")


def file_sha256(path) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _edits(opts):
    e = opts.get("prompt_edits")
    return tuple(globals()[e] if isinstance(e, str) else e or ())


def preflight(args):
    """Free check before a paid run, per approved comparison: every prompt
    edit applies exactly once; reverting each side's edits gives the same
    original prompt (nothing else differs); the tool lists differ only by the
    intervention tools; a tool intervention is named in the candidate's prompt
    and not the baseline's; a workflow intervention is on for the candidate
    only. Prints hashes and booleans only."""
    approval = load_approval(args.approval)
    report = {}
    for name in approval.get("comparisons") or [approval["comparison"]]:
        comp = COMPARISONS[name]
        sides = {}
        for v in ("baseline", "candidate"):
            module, tools, *rest = comp[v]
            opts = rest[0] if rest else {}
            sides[v] = {"prompt": edited_prompt(module, opts), "edits": _edits(opts), "opts": opts,
                        "tools": [t["name"] for t in (tools if tools is not None else api.CHAT_TOOLS)]}
        want = comp.get("intervention_tools") or []
        base, cand = sides["baseline"], sides["candidate"]
        checks = {
            "prompt_edits_applied": {v: len(x["edits"]) for v, x in sides.items()},
            "only_the_edits_differ": _revert(cand["prompt"], cand["edits"]) == _revert(base["prompt"], base["edits"]),
            "prompts_identical": cand["prompt"] == base["prompt"],
            "intervention_tools_offered_to_candidate": all(t in cand["tools"] for t in want),
            "intervention_tools_withheld_from_baseline": not any(t in base["tools"] for t in want),
            "other_tools_identical": [t for t in cand["tools"] if t not in want] == base["tools"],
            "workflow": {v: x["opts"].get("loop", "production") for v, x in sides.items()},
        }
        bad = (not checks["only_the_edits_differ"] or not checks["intervention_tools_offered_to_candidate"]
               or not checks["intervention_tools_withheld_from_baseline"] or not checks["other_tools_identical"])
        if want:
            checks["candidate_prompt_names_intervention"] = all(t in cand["prompt"] for t in want) if cand["edits"] else None
            checks["baseline_prompt_names_intervention"] = any(t in base["prompt"] for t in want)
            bad = bad or checks["baseline_prompt_names_intervention"] or checks["candidate_prompt_names_intervention"] is False
        if comp.get("intervention_loop"):
            bad = bad or checks["workflow"] != {"baseline": "production", "candidate": "reasoning"} \
                or not checks["prompts_identical"]
        report[name] = {"checks": checks, "ok": not bad,
                        "prompt_sha256": {v: hashlib.sha256(x["prompt"].encode()).hexdigest()[:16]
                                          for v, x in sides.items()}}
    print(json.dumps(report, indent=1))
    if not all(r["ok"] for r in report.values()):
        raise SystemExit("preflight failed")
    return 0


def _revert(text, edits):
    for old, new in reversed(edits):
        text = text.replace(new, old)
    return text


def app_inputs(snap: SourceSnapshot) -> dict:
    feeds, sleeper = {}, {}
    for k, e in snap.entries.items():
        url, params = k.split("|", 1)
        if params or e["status"] != 200:
            continue
        if url.startswith("https://api.sleeper.app/"):
            sleeper[url] = e["body"]
    for u in APP_FEEDS:
        e = snap.entries.get(f"{u}|")
        feeds[u] = e["body"] if e and e["status"] == 200 else ""
    return {"feeds": feeds, "sleeper_recorded": sleeper, "now_ms": int(snap.frozen_at * 1000)}


def crawl(args):
    """Record the source snapshot for a frozen comparison: every upstream read
    the tools could make for this league, taken in one pass just before the
    scored runs. Costs nothing (no model calls). The snapshot holds league
    data, so it stays on the runner: it is never uploaded or printed."""
    import news
    from concurrent.futures import ThreadPoolExecutor
    snap = SourceSnapshot()
    errors = {}

    def call(name, tool_input):
        try:
            r = api._execute_chat_tool(name, tool_input, "")
        except Exception as exc:  # noqa: BLE001
            r = {"error": type(exc).__name__}
        if isinstance(r, dict) and r.get("error"):
            errors[name] = errors.get(name, 0) + 1
        return r

    # The news store's history (dedicated database, read-only token in CI),
    # read before anything else: it isn't a GET, so it's captured explicitly.
    live_store = news.store()
    if live_store is not None:
        try:
            hist = live_store.recent(snap.frozen_at - news.RETENTION_DAYS * 86400)
            snap.extras["news_store"] = {"items": hist, "captured_at": snap.frozen_at}
        except Exception as exc:  # noqa: BLE001
            errors["news store"] = type(exc).__name__
    with snap.active("record"):
        mem = news.MemoryNewsStore()
        news.collect(mem)
        news._set_store_for_tests(mem)
        for u in APP_FEEDS:
            try:
                news.fetch_feed(u)
            except Exception:  # noqa: BLE001 - a broken feed is recorded as missing
                errors["app feed"] = errors.get("app feed", 0) + 1
        for name in ("get_league_info", "get_league_rosters_summary", "get_pick_inventory"):
            call(name, {})
        for limit in TRENDING_LIMITS:
            call("get_trending_players", {"limit": limit})
        import picks
        picks.draft_calendar_context(api.LEAGUE_ID, now=snap.frozen_at)
        owners = [u.get("display_name") for u in api.get_league_users(api.LEAGUE_ID) if u.get("display_name")]
        # The app's own first Sleeper read: its user by display name.
        httpx.get(f"https://api.sleeper.app/v1/user/{api.LEAGUE['my_display_name']}", timeout=15)
        for o in owners:
            call("get_roster", {"owner": o})
            call("get_pick_inventory", {"owner": o})
        all_p = api.get_all_players()
        teams = sorted({p.get("team") for p in all_p.values() if p.get("team")})
        rostered = {pid for r in api.get_league_rosters(api.LEAGUE_ID) for pid in (r.get("players") or [])
                    if all_p.get(pid, {}).get("position") in ("QB", "RB", "WR", "TE")}
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda t: call("get_team_roster", {"team": t}), teams))

            def player(pid):
                for name, inp in (("get_player_profile", {"sleeper_id": pid}),
                                  ("get_player_stats", {"sleeper_id": pid, "games": 6}),
                                  ("get_player_news", {"sleeper_id": pid}),
                                  ("get_player_headlines", {"sleeper_id": pid})):
                    call(name, inp)
                call("get_player_value", {"player_name": all_p.get(pid, {}).get("full_name") or ""})
            list(pool.map(player, sorted(rostered)))
        news._set_store_for_tests(None)
    snap.save(args.out)
    s = snap.summary()
    # Counts only: no names, no league content.
    print(json.dumps({"entries": s["entries"], "by_host": s["by_host"], "frozen_at": s["frozen_at"],
                      "sha256": file_sha256(args.out),
                      "news_store_items": len((snap.extras.get("news_store") or {}).get("items") or []),
                      "players": len(rostered), "teams": len(teams), "tool_errors": errors}, indent=1))
    return 0
    pathlib.Path(args.out).write_text(json.dumps(spec))
    return 0


def paid(args):
    approval = load_approval(args.approval)
    key = os.environ.get("ANTHROPIC_EVAL_API_KEY", "")
    if not key and not approval.get("dry_run"):
        raise SystemExit("ANTHROPIC_EVAL_API_KEY is not set; refusing to run.")
    cap_usd = min(float(approval["cap_usd_per_variant"]), HARD_CAP_USD)
    cases_doc = load_cases(approval, args.cases)
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    frontends = {v: json.loads(pathlib.Path(getattr(args, f"frontend_{v}")).read_text()) for v in approval["variants"]}
    names = approval.get("comparisons") or [approval["comparison"]]
    total = min(float(approval.get("cap_usd_total", cap_usd * len(approval["variants"]) * len(names))),
                AGGREGATE_HARD_CAP_USD)
    worst = cap_usd * len(approval["variants"]) * len(names)
    if worst > total + 1e-9:
        raise SystemExit(f"per-variant caps add up to ${worst:.2f}, over the aggregate cap ${total:.2f}; "
                         "refusing to run")
    if not approval.get("source_snapshot"):
        if len(names) > 1:
            raise SystemExit("several comparisons in one run need source_snapshot, so they share evidence")
        RUN_CTX.update(today=None, calendar="")
        return _run_comparison(names[0], approval, cases_doc, frontends, out, key, cap_usd, frozen=False)
    # Frozen sources: every upstream read comes from the snapshot recorded
    # just before this run, and the clock is pinned to the snapshot's time.
    verify_snapshot(approval, args.snapshot)
    snap = SourceSnapshot.load(args.snapshot)
    # The app capture must have read only the snapshot too.
    for v, fe in frontends.items():
        if fe.get("sleeper_live") or fe.get("sleeper_misses") or "sleeper_misses" not in fe:
            raise SystemExit(f"the {v} app capture did not run entirely from the snapshot; refusing to run")
    if approval.get("dry_run"):
        # Everything a paid run checks, then stop before any model client exists.
        for name in names:
            COMPARISONS[name]
        dry = {"dry_run": True, "model_calls": 0, "snapshot": {"sha256": file_sha256(args.snapshot),
                                                               "entries": len(snap.entries)},
               "snapshot_origin": ({"reused_from_run": approval["snapshot_from_run"]}
                                   if approval.get("snapshot_from_run") else {"crawled_in_this_run": True}),
               "clock_frozen_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(snap.frozen_at)),
               "comparisons": names, "cases": [c["id"] for c in cases_doc["cases"]],
               "app_captures_frozen": True}
        (out / "ledger.json").write_text(json.dumps(dry, indent=1))
        print(json.dumps(dry, indent=1))
        return 0
    import news
    import picks
    with snap.active("frozen"), frozen_clock(snap.frozen_at):
        mem = news.MemoryNewsStore()
        news.collect(mem)
        stored = (snap.extras.get("news_store") or {}).get("items") or []
        if stored:
            mem.add(stored, snap.frozen_at)              # the accumulated history, as of the crawl
        news._set_store_for_tests(mem)
        RUN_CTX.update(today=time.strftime("%Y-%m-%d", time.gmtime(snap.frozen_at)),
                       calendar=picks.draft_calendar_context(api.LEAGUE_ID, now=snap.frozen_at))
        ledgers = {}
        for name in names:
            sub = out / name if len(names) > 1 else out
            sub.mkdir(parents=True, exist_ok=True)
            misses_before = len(snap.misses)
            ledgers[name] = _run_comparison(name, approval, cases_doc, frontends, sub, key, cap_usd, frozen=True)
            ledgers[name]["snapshot_misses"] = len(snap.misses) - misses_before
            ledgers[name]["comparison_valid"] = ledgers[name]["snapshot_misses"] == 0
            (sub / "ledger.json").write_text(json.dumps(ledgers[name], indent=1))
    sm = snap.summary()
    summary = {"snapshot": {"sha256": file_sha256(args.snapshot), "entries": sm["entries"], "by_host": sm["by_host"],
                            "misses": sm["misses"],
                            # Hosts only: a missed URL can carry a username.
                            "missed_hosts": sorted({m.split("/")[2] for m in snap.misses})},
               "snapshot_origin": ({"reused_from_run": approval["snapshot_from_run"]}
                                   if approval.get("snapshot_from_run") else {"crawled_in_this_run": True}),
               "clock_frozen_at": int(snap.frozen_at),
               "clock_frozen_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(snap.frozen_at)),
               "draft_calendar_line": bool(RUN_CTX["calendar"]),
               "news_store": {"captured_items": len(stored), "items_in_run": len(mem.items),
                              "coverage_starts": (time.strftime("%Y-%m-%d", time.gmtime(min(i["ts"] for i in mem.items.values())))
                                                  if mem.items else None)},
               "provenance": {"dd_commit": os.environ.get("GITHUB_SHA"), "gm_app_commit": os.environ.get("GM_APP_SHA"),
                              "model": cases_doc["model"], "max_tokens": cases_doc["max_tokens"],
                              "cap_usd_per_variant": cap_usd, "cap_usd_total": total,
                              "app_capture_feed_items": {v: fe.get("feed_items") for v, fe in frontends.items()}},
               "spent_usd_total": round(sum(l[v]["usd"] for l in ledgers.values() for v in approval["variants"]), 4),
               "comparisons": ledgers}
    if len(names) > 1:
        (out / "ledger.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps({k: v for k, v in summary.items() if k != "comparisons"}, indent=1))
    return 0


def _run_comparison(name, approval, cases_doc, frontends, out, key, cap_usd, frozen):
    comparison = COMPARISONS[name]
    if comparison.get("app") == "candidate":
        # Both sides run the B1 app; only the backend tool set differs.
        frontends = {v: frontends["candidate"] for v in frontends}
    cache = ToolCache(out / "tool_cache.json")
    state = {}
    for v in approval["variants"]:
        store = budget.MemoryBudgetStore()
        meter = Meter()
        client = meter.wrap(anthropic.Anthropic(api_key=key, max_retries=0))
        state[v] = {"store": store, "meter": meter, "client": client, "transcripts": {}, "stopped": None,
                    "turn_metrics": []}
    # Alternate variants turn by turn, so a run that stops early (cap, API
    # error) leaves both variants with the same coverage, and both see live
    # data at nearly the same moment. Any budget refusal or API error stops
    # the WHOLE run: no further requests are sent.
    run_stop = None
    for case in cases_doc["cases"]:
        if run_stop:
            break
        outs = {v: new_case_state(case, state[v]["transcripts"]) for v in approval["variants"]}
        for i, text in enumerate(case["turns"], 1):
            if run_stop:
                break
            for v in approval["variants"]:
                s = state[v]
                calls0, usd0, t0 = len(s["meter"].calls), s["meter"].usd, time.time()
                with mock.patch.object(budget, "_store", s["store"]), \
                     mock.patch.object(budget, "DAILY_LIMIT_MICRO", int(cap_usd * budget.USD)), \
                     mock.patch.object(budget, "day_key", lambda now=None, _v=v: f"eval:{approval['run_id']}:{name}:{_v}"):
                    status, info = run_turn(v, text, cases_doc, frontends[v], cache, s["client"], outs[v],
                                            comparison[v])
                last = outs[v]["turns"][-1] if outs[v]["turns"] else {}
                s["turn_metrics"].append({
                    "case": case["id"], "turn": i, "status": status,
                    "model_rounds": len(s["meter"].calls) - calls0,
                    "tool_calls": len(last.get("tools") or []),
                    "tools_used": dict(sorted(collections.Counter(t["name"] for t in last.get("tools") or []).items())),
                    "rounds_exhausted": "maximum rounds" in (last.get("reply") or ""),
                    "no_final_text": status == "ok" and (not (last.get("reply") or "").strip()
                                                         or (last.get("reply") or "").startswith("[error]")),
                    "seconds": round(time.time() - t0, 1),
                    "usd": round(s["meter"].usd - usd0, 4),
                    "intervention_exposed": (bool((last.get("workflow") or {}).get("workflow") == "evaluation")
                                             if comparison.get("intervention_loop") else
                                             bool(set(comparison.get("intervention_tools") or ())
                                                  & {t["name"] for t in last.get("tools") or []})),
                    # Both arms: film/tape/snaps used as evidence in the reply (no tool provides them).
                    "unavailable_source_mentions": unavailable_source_mentions(last.get("reply") or ""),
                    **({"intervention": intervention_levels(comparison["intervention_tools"], last.get("tools") or [])}
                       if comparison.get("intervention_tools") else {}),
                    # Layer 2 trace: counts, phases and failure codes only.
                    **({"workflow": last["workflow"]} if last.get("workflow") else {})})
                if status != "ok":
                    s["stopped"] = case["id"]
                    run_stop = {"reason": status, "detail": info, "case": case["id"], "turn": i, "variant": v}
                    break
    cache.save()
    # Under a frozen snapshot re-fetching can't drift; misses are counted instead.
    drift = {"skipped": "sources frozen by snapshot"} if frozen else audit_drift(cache)
    parity = frontend_parity(frontends, comparison["app_edits"])
    ledger = {v: {"usd": round(s["meter"].usd, 4), "cap_usd": cap_usd, "model_calls": len(s["meter"].calls),
                  "input_tokens": sum(c["input_tokens"] for c in s["meter"].calls),
                  "output_tokens": sum(c["output_tokens"] for c in s["meter"].calls),
                  "stopped_at_case": s["stopped"], "turns": s["turn_metrics"]} for v, s in state.items()}
    ledger["comparison"] = name
    if comparison.get("intervention_loop"):
        turns = state["candidate"]["turn_metrics"] if "candidate" in state else []
        wf = [t.get("workflow") or {} for t in turns]
        entered = sum(w.get("workflow") == "evaluation" for w in wf)
        submitted = sum(w.get("assessment_valid") is not None for w in wf)
        ledger["exposure"] = {"intervention": "reasoning workflow",
                              "level_1_turns_entered": entered, "candidate_turns": len(turns),
                              "level_2_turns_with_assessment": submitted,
                              "level_2_assessments_valid": sum(w.get("assessment_valid") is True for w in wf),
                              "level_3_incorporated": "assessed in the grounding review",
                              "classification": "inconclusive: workflow never entered" if not entered
                              else ("entered in every turn" if entered == len(turns) else "entered in some turns")}
    elif comparison.get("intervention_tools"):
        turns = state["candidate"]["turn_metrics"] if "candidate" in state else []
        exposed = sum(t["intervention_exposed"] for t in turns)
        with_evidence = sum(1 for t in turns if (t.get("intervention") or {}).get("returned_evidence"))
        # A comparison whose candidate never used its intervention measures
        # noise, not the intervention: it is classed inconclusive.
        # Three levels: called (1) and returned evidence (2) are counted here;
        # whether it informed the answer (3) is judged in the grounding review.
        ledger["exposure"] = {"intervention_tools": comparison["intervention_tools"],
                              "candidate_turns_exposed": exposed, "candidate_turns": len(turns),
                              "level_1_turns_called": exposed,
                              "level_2_turns_with_evidence_returned": with_evidence,
                              "level_3_incorporated": "assessed in the grounding review",
                              "classification": "inconclusive: intervention never used" if not exposed
                              else ("exposed in every turn" if exposed == len(turns) else "partially exposed")}
    ledger["tool_cache"] = {"entries": len(cache.entries), "live_misses": cache.misses}
    ledger["evidence"] = {"drift_audit": drift, "frontend_parity": parity}
    ledger["run_stopped"] = run_stop
    ledger["completed_turns"] = {v: sum(1 for c in s["transcripts"].values() for t in c["turns"] if "reply" in t)
                                 for v, s in state.items()}
    (out / "ledger.json").write_text(json.dumps(ledger, indent=1))
    for v, s in state.items():
        (out / f"transcripts.{v}.json").write_text(json.dumps(s["transcripts"], indent=1, default=str))
    labels = list(state)
    random.SystemRandom().shuffle(labels)
    mapping = dict(zip("AB", labels))
    for letter, v in mapping.items():
        # The workflow trace would name the variant; the reviewer sees replies and tool calls only.
        blind = {cid: {**c, "turns": [{k: t[k] for k in t if k != "workflow"} for t in c["turns"]]}
                 for cid, c in state[v]["transcripts"].items()}
        (out / f"blind.{letter}.json").write_text(json.dumps(blind, indent=1, default=str))
        # Stage 1 of review: answers only, no tool traces, so they're scored
        # before anyone sees what evidence each side fetched.
        answers = {cid: [{"user": t["user"], "reply": t.get("reply", f"[stopped: {t.get('stopped')}]")}
                         for t in c["turns"]] for cid, c in state[v]["transcripts"].items()}
        (out / f"blind_answers.{letter}.json").write_text(json.dumps(answers, indent=1))
    (out / "blind_key.json").write_text(json.dumps(mapping))
    if not frozen:
        print(json.dumps(ledger, indent=1))
    return ledger



# ── evidence checks (paid) ──────────────────────────────────────────────────
def audit_drift(cache: "ToolCache") -> dict:
    """Re-fetch every recorded tool response after both variants finish.

    Identical calls already replay identical responses. A call only one variant
    made went live once, minutes from the other variant's calls. If nothing in
    the cache changed by the end of the run, every response either variant saw
    was current for the whole window, including the calls it alone made.
    Reports tool names and counts only, never response content.
    """
    changed, errors = [], 0
    for entry in cache.entries.values():
        try:
            now = api._execute_chat_tool(entry["name"], entry["input"], entry.get("latest_user_text", ""))
        except Exception:  # noqa: BLE001
            errors += 1
            continue
        if json.dumps(now, sort_keys=True, default=str) != json.dumps(entry["result"], sort_keys=True, default=str):
            changed.append(entry["name"])
    return {"rechecked": len(cache.entries), "changed": len(changed), "changed_tools": sorted(set(changed)),
            "errors": errors}


def frontend_parity(frontends: dict, edits=(A9, A10)) -> dict:
    """The two app captures must differ only by the comparison's approved
    app edits (Phase A: A9/A10; B1: the length line).

    Both are captured from live Sleeper seconds apart; if league data changed in
    between, the variants would see different rosters. Normalise the two
    approved edits and require everything else to be identical.
    """
    if set(frontends) != {"baseline", "candidate"}:
        return {"checked": False}

    def norm(cap):
        text = json.dumps({k: cap[k] for k in ("liveSystemPrompt", "contexts")}, sort_keys=True, ensure_ascii=False)
        for old, new in edits:
            text = text.replace(old, new)
        return text

    same = norm(frontends["baseline"]) == norm(frontends["candidate"])
    return {"checked": True, "identical_except_approved_edits": same}

# ── smoke ───────────────────────────────────────────────────────────────────
def smoke(args):
    results = []

    def call(name, tool_input):
        t = time.time()
        try:
            r = api._execute_chat_tool(name, tool_input, "")
            ok = isinstance(r, dict) and "error" not in r
            detail = "" if ok else str(r.get("error"))[:160]
        except Exception as exc:  # noqa: BLE001
            r, ok, detail = None, False, type(exc).__name__
        results.append({"tool": name, "ok": ok, "ms": int((time.time() - t) * 1000), "detail": detail})
        return r

    def first_id(result):
        hits = (result or {}).get("results") or []
        return hits[0].get("player_id") if hits else None

    pid = first_id(call("get_player_value", {"player_name": "Aaron Jones"}))
    pid2 = first_id(api._execute_chat_tool("get_player_value", {"player_name": "David Montgomery"}, ""))
    call("get_roster", {"owner": "TitansTrev55"})
    call("get_pick_inventory", {"owner": "TitansTrev55"})
    call("get_league_rosters_summary", {})
    call("get_team_roster", {"team": "MIN"})
    call("get_trending_players", {"limit": 3})
    call("get_league_info", {})
    if pid:
        call("get_player_news", {"sleeper_id": pid})
        stats = call("get_player_stats", {"sleeper_id": pid, "games": 3})
        # Per-game lines come from ESPN $ref links; check they resolve from this
        # runner, since an empty list would look like "no recent games".
        results.append({"tool": "get_player_stats game lines", "ok": bool((stats or {}).get("recent_games")),
                        "ms": 0, "detail": "" if (stats or {}).get("recent_games") else "no per-game lines"})
        if pid2:
            call("evaluate_trade", {"team_a_sends": [pid], "team_b_sends": [pid2]})
    else:
        results.append({"tool": "get_player_news/get_player_stats/evaluate_trade", "ok": False, "ms": 0,
                        "detail": "skipped: no player_id from get_player_value"})
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "smoke.json").write_text(json.dumps(results, indent=1))
    for r in results:
        print(f"{'OK ' if r['ok'] else 'ERR'} {r['tool']:28} {r['ms']:6}ms {r['detail']}")
    return 0 if all(r["ok"] for r in results) else 1


def scan_for_credentials(out_dir: pathlib.Path) -> None:
    for p in out_dir.rglob("*"):
        if p.is_file() and KEY_PATTERN.search(p.read_text(errors="ignore")):
            raise SystemExit(f"credential-shaped string found in {p.name}; refusing to keep outputs")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["smoke", "paid", "spec", "snapshot", "preflight"])
    ap.add_argument("--snapshot", help="frozen source snapshot (written by the snapshot mode)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--approval")
    ap.add_argument("--cases", default=str(HERE / "cases.json"))
    ap.add_argument("--frontend-baseline")
    ap.add_argument("--frontend-candidate")
    args = ap.parse_args()
    try:
        rc = (smoke(args) if args.mode == "smoke" else capture_spec(args) if args.mode == "spec"
              else crawl(args) if args.mode == "snapshot" else preflight(args) if args.mode == "preflight"
              else (paid(args) or 0))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        # CI logs are public: report the failure by type only, never a
        # traceback that could carry roster or transcript content.
        print(f"evaluation failed: {type(exc).__name__}", file=sys.stderr)
        rc = 1
    out = pathlib.Path(args.out)
    scan_for_credentials(out if out.is_dir() else out.parent)
    return rc


if __name__ == "__main__":
    sys.exit(main())
