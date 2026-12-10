"""Layer 2: an explicit football-reasoning step before the GM verdict.

Not wired into /chat. The evaluation harness runs it (comparisons r2 and r3)
in place of api.run_chat_loop, with the same signature, budget metering,
client and tool executor, so it can be measured against the production loop.

Workflow (spec r3)
  entry       Every turn's first call offers the ordinary tools plus
              begin_evaluation. The model calls it, alone, when the turn asks
              for an evaluation. If it arrives with other calls, only it runs;
              the others are answered "deferred". If it arrives in a later
              call (late entry), the turn still enters, and any market tool
              that already ran is recorded: the assessment is then not
              independent of the market.
  research    Up to 3 calls with football tools only. Every result is
              stripped of market fields, and the roster and lookup tools are
              offered under football-only names.
  assessment  submit_assessment. Forced once the research budget is spent.
              Validated deterministically; up to 1 repair call.
  judgment    Up to 2 calls with every ordinary tool, market included. The
              last one is forced to text.
  cap         8 model calls per turn, entry included. Ordinary turns that
              never enter keep the production loop's 5.

Every forced transition is logged in the payload's "workflow" trace, which the
harness copies (codes and counts only) into the public ledger.
"""
from __future__ import annotations

import asyncio
import json
import re

import budget
from fastapi import HTTPException

HARD_CAP = 8
ORDINARY_CAP = 5
RESEARCH_MAX = 3
JUDGMENT_MAX = 2

# Market data reaches the model only through tools (checked in spec r2): these
# are withheld until judgment, and these keys are stripped from every research
# result.
MARKET_TOOLS = {"get_player_value", "evaluate_trade", "get_roster", "get_league_rosters_summary",
                "get_pick_inventory", "get_trending_players"}
MARKET_KEYS = {"dynasty_value", "redraft_value", "dynasty_pos_rank", "search_rank", "total_pick_value",
               "value", "values", "trend", "pos_rank", "picks", "draft_picks", "own_picks", "picks_from_others",
               "pick_count", "add_count", "market"}
FOOTBALL_TOOLS = {"get_player_profile", "get_player_headlines", "get_player_stats", "get_player_news",
                  "get_team_roster", "get_league_info"}
MARKET_WORDS = re.compile(r"\b(fantasy ?calc|ktc|keep ?trade ?cut|dynasty value|market|trade value|redraft value|"
                          r"pos(?:ition(?:al)?)? rank|value of \d)", re.I)

BEGIN_EVALUATION_TOOL = {
    "name": "begin_evaluation",
    "description": (
        "Call this FIRST and ALONE, before any other tool, when this turn asks you to evaluate a trade, compare "
        "players, or judge a roster move (add, drop, start/sit, hold/sell). It starts an evaluation: football "
        "research first (profiles, stats, news, depth, with no market values), then a structured football "
        "assessment you submit, then market data and your verdict. Don't call it for follow-ups that don't "
        "need a fresh evaluation, or for questions that aren't evaluations."),
    "input_schema": {
        "type": "object",
        "properties": {
            "players": {"type": "array", "items": {"type": "string"},
                        "description": "Every player the evaluation is about, as named."},
            "kind": {"type": "string", "enum": ["trade", "player_comparison", "roster_move"]},
        },
        "required": ["players", "kind"],
    },
}

FIND_PLAYER_TOOL = {
    "name": "find_player",
    "description": ("Look a player up by name: Sleeper player_id, position, team, age, experience, depth chart, "
                    "injury status and which league team rosters him. No market values."),
    "input_schema": {"type": "object", "properties": {"player_name": {"type": "string"}},
                     "required": ["player_name"]},
}
ROSTER_FOOTBALL_TOOL = {
    "name": "get_roster_football",
    "description": ("A league team's roster by owner display name: each player's id, position, team, age, "
                    "experience and status. No market values and no picks."),
    "input_schema": {"type": "object", "properties": {"owner": {"type": "string"}}, "required": ["owner"]},
}
# Research names -> the production tool they read.
RESEARCH_ALIASES = {"find_player": "get_player_value", "get_roster_football": "get_roster"}

TRAJECTORIES = ["improving", "declining", "stable", "mixed", "unclear"]
OPERATIONS = ["ratio", "percent", "difference", "sum", "mean"]
_REF = {"type": "object", "properties": {"call": {"type": "string"}, "path": {"type": "string"}},
        "required": ["call", "path"]}
SUBMIT_ASSESSMENT_TOOL = {
    "name": "submit_assessment",
    "description": (
        "Submit your football assessment for this decision, from this turn's research, before any market data. "
        "Call it alone. It isn't shown to the user; your reply should still make the football case in words.\n"
        "What it's for: deciding what actually moves each player's outlook for THIS decision. Typical drivers "
        "are a change in health or role (an injury, a return, a promotion, a new competitor), career stage and "
        "trajectory against current production (a rookie earning volume is evidence of development, not just a "
        "smaller number), flashes versus sustained performance, the on-field trend versus the market's trend, "
        "and how much a few recent games should count against the larger sample. These are examples, not a "
        "checklist: name only the drivers that matter here, with the evidence for each.\n"
        "- weight 'deciding': a player whose outlook could decide this. Needs outlook, trajectory, at least one "
        "outlook_driver and evidence_refs. At least one player must be deciding; none wins by default.\n"
        "- weight 'secondary': needs why_secondary and at least one evidence_ref showing why he matters less.\n"
        "- evidence_refs point at this turn's tool results: {call: the tool_use id, path: a JSON path in that "
        "result}, e.g. 'season.yards_per_attempt', 'recent.games[5].line', 'role.position_group[0]'.\n"
        "- Derived figures are welcome. Put each in calculations: operands are evidence_refs, the label of an "
        "earlier calculation ({calc: label}), or a unit constant (1, 10, 100, 1000) with a why. Every "
        "statistical input (counts, games, attempts) must come from evidence, never typed in. Results are "
        "checked by recomputing. Numbers in prose aren't policed.\n"
        "- partner: 'none', or {read, evidence_refs} citing the other manager's roster from this turn "
        "(get_roster_football for his team). Standings in your context can inform it but can't be cited.\n"
        "- limits: what you couldn't establish (for example, there is no film or snap data; box scores aren't "
        "tape). Don't cite film, tape or snap counts as evidence.\n"
        "Checked for structure and consistency only; whether the football judgment is sound is not checked."),
    "input_schema": {
        "type": "object",
        "properties": {
            "players": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "sleeper_id": {"type": "string"},
                    "side": {"type": "string", "enum": ["user_gives", "user_gets", "other"]},
                    "weight": {"type": "string", "enum": ["deciding", "secondary"]},
                    "evidence_refs": {"type": "array", "items": _REF},
                    "outlook": {"type": "string"},
                    "trajectory": {"type": "string", "enum": TRAJECTORIES},
                    "outlook_drivers": {"type": "array", "items": {
                        "type": "object",
                        "properties": {"driver": {"type": "string"},
                                       "direction": {"type": "string", "enum": ["raises", "lowers", "unclear"]},
                                       "evidence_refs": {"type": "array", "items": _REF}},
                        "required": ["driver", "direction", "evidence_refs"]}},
                    "why_secondary": {"type": "string"},
                    "risks": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high", "unknown"]},
                },
                "required": ["name", "weight", "evidence_refs"],
            }},
            "calculations": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "operation": {"type": "string", "enum": OPERATIONS},
                    "operands": {"type": "array", "minItems": 1, "items": {
                        "type": "object",
                        "properties": {"call": {"type": "string"}, "path": {"type": "string"},
                                       "calc": {"type": "string", "description": "label of an earlier calculation"},
                                       "constant": {"type": "number", "enum": [1, 10, 100, 1000]},
                                       "why": {"type": "string"}}}},
                    "result": {"type": "number"},
                },
                "required": ["label", "operation", "operands", "result"]}},
            "partner": {"anyOf": [
                {"type": "string", "enum": ["none"]},
                {"type": "object", "additionalProperties": False,
                 "properties": {"read": {"type": "string"},
                                "evidence_refs": {"type": "array", "items": _REF, "minItems": 1}},
                 "required": ["read", "evidence_refs"]}]},
            "limits": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["players"],
    },
}

JUDGMENT_NOTE = (
    "Assessment recorded. Judgment phase: market tools are available now (values, evaluate_trade, picks, "
    "rosters with values). Build the verdict on the drivers you identified, then the market reference, both "
    "rosters after the move, the competitive window, the partner read and any counter, and say what the "
    "evidence couldn't establish. You have at most {n} more call(s); the last one must be your reply to him.")
FAILED_NOTE = (
    "The assessment did not pass validation: {items}. Where a failed item matters to the verdict, say what "
    "you could not establish and how much it limits the conclusion. Do not present the assessment as verified.")


# ── market stripping ─────────────────────────────────────────────────────────
def strip_market(x):
    if isinstance(x, dict):
        return {k: strip_market(v) for k, v in x.items() if k not in MARKET_KEYS}
    if isinstance(x, list):
        return [strip_market(v) for v in x]
    return x


# ── evidence paths ───────────────────────────────────────────────────────────
_PART = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def resolve_path(obj, path: str):
    """'a.b[2].c' in a tool result. Raises KeyError when it doesn't resolve."""
    path = (path or "").strip()
    if path.startswith("$"):
        path = path[1:].lstrip(".")
    if not path:
        return obj
    for key, idx in _PART.findall(path):
        if idx:
            if not isinstance(obj, list) or int(idx) >= len(obj):
                raise KeyError(path)
            obj = obj[int(idx)]
        else:
            if not isinstance(obj, dict) or key not in obj:
                raise KeyError(path)
            obj = obj[key]
    return obj


def _numeric_leaves(x, out=None):
    out = [] if out is None else out
    if isinstance(x, bool):
        return out
    if isinstance(x, (int, float)):
        out.append(float(x))
    elif isinstance(x, dict):
        for v in x.values():
            _numeric_leaves(v, out)
    elif isinstance(x, list):
        for v in x:
            _numeric_leaves(v, out)
    elif isinstance(x, str):
        for m in re.findall(r"-?\d+(?:\.\d+)?", x):
            out.append(float(m))
    return out


_NUM = re.compile(r"(?<![\w.])(?<!week )(?<!Week )(?<!wk )(?<!Wk )(\d+(?:\.\d+)?)(%?)")


def numbers_to_check(text: str) -> list[tuple[float, int, bool]]:
    """Figures in prose that should come from evidence: any decimal or
    percentage, and integers of 10 or more that aren't years. Small integers
    ("3 starts", "week 9") are too often ordinals or counts of the prose's own
    making to police."""
    out = []
    for num, pct in _NUM.findall(text or ""):
        dec = len(num.split(".")[1]) if "." in num else 0
        v = float(num)
        if not dec and not pct and (v < 10 or 1900 <= v <= 2100):
            continue
        out.append((v, dec, bool(pct)))
    return out


def _matches(v: float, dec: int, pct: bool, leaves: list[float]) -> bool:
    tol = 0.5 * 10 ** -dec + 1e-9
    for leaf in leaves:
        for cand in ((leaf, leaf * 100) if pct else (leaf,)):
            if abs(cand - v) <= tol:
                return True
    return False


# ── validation ───────────────────────────────────────────────────────────────
PARTNER_EVIDENCE_TOOLS = {"get_roster_football", "get_roster"}
UNIT_CONSTANTS = {1.0, 10.0, 100.0, 1000.0}


def validate_assessment(a: dict, results: dict, user_roster_ids: set | None = None,
                        calls: dict | None = None, user_owner: str | None = None) -> list[dict]:
    """Structure and factual consistency, not reasoning quality. results maps
    this turn's tool_use ids to the (stripped) results the model saw. Each
    failure is {code, player, detail}; codes are public-safe, details aren't."""
    fails = []

    def fail(code, i=None, detail=""):
        fails.append({"code": code, "player": i, "detail": detail})
    players = a.get("players") if isinstance(a, dict) else None
    if not isinstance(players, list) or not players:
        fail("no_players", None, "players is empty")
        return fails
    if not any(p.get("weight") == "deciding" for p in players if isinstance(p, dict)):
        fail("no_deciding_player", None, "at least one player must be deciding")
    for i, p in enumerate(players):
        if not isinstance(p, dict):
            fail("malformed_player", i, "not an object")
            continue
        who = p.get("name") or f"player {i}"
        refs = p.get("evidence_refs") or []
        if p.get("weight") == "deciding":
            if not (p.get("outlook") or "").strip():
                fail("missing_outlook", i, f"{who}: outlook is required for a deciding player")
            if p.get("trajectory") not in TRAJECTORIES:
                fail("missing_trajectory", i, f"{who}: trajectory must be one of {TRAJECTORIES}")
            if not refs:
                fail("missing_evidence", i, f"{who}: a deciding player needs evidence_refs")
        elif p.get("weight") == "secondary":
            if not (p.get("why_secondary") or "").strip():
                fail("missing_why_secondary", i, f"{who}: why_secondary is required")
            if not refs:
                fail("secondary_without_evidence", i, f"{who}: a secondary player must cite evidence for why")
        else:
            fail("bad_weight", i, f"{who}: weight must be deciding or secondary")
        for ref in refs:
            _check_ref(ref, results, fail, i, who)
        if p.get("weight") == "deciding":
            drivers = p.get("outlook_drivers") or []
            if not drivers:
                fail("missing_outlook_driver", i, f"{who}: name at least one driver of his outlook, with evidence")
            for d in drivers:
                if not (d.get("driver") or "").strip() or d.get("direction") not in ("raises", "lowers", "unclear"):
                    fail("malformed_driver", i, f"{who}: each driver needs driver text and a direction")
                if not d.get("evidence_refs"):
                    fail("driver_without_evidence", i, f"{who}: driver {d.get('driver', '')[:40]!r} cites no evidence")
                for ref in d.get("evidence_refs") or []:
                    _check_ref(ref, results, fail, i, who)
        texts = [p.get(f) or "" for f in ("outlook", "why_secondary", "risks")] + \
            [d.get("driver") or "" for d in p.get("outlook_drivers") or []]
        if any(MARKET_WORDS.search(t) for t in texts):
            fail("market_in_football_field", i, f"{who}: a football field uses market language")
        if any(cites_unavailable_source(t) for t in texts):
            fail("unavailable_source_cited", i, f"{who}: cites film, tape or snaps, which no tool provides")
        sid, side = p.get("sleeper_id"), p.get("side")
        if user_roster_ids and sid and side in ("user_gives", "user_gets"):
            mine = str(sid) in user_roster_ids
            if (side == "user_gives") != mine:
                fail("direction_mismatch", i,
                     f"{who}: side {side!r} but he is {'on' if mine else 'not on'} the user's roster")
    calcs = a.get("calculations")
    if calcs is not None and not isinstance(calcs, list):
        fail("bad_calculation", None, "calculations must be a list")
        calcs = []
    done = {}
    for k, c in enumerate(calcs or []):
        v = _check_calculation(c, k, results, fail, done)
        if v is not None:
            done[(c.get("label") or "").strip()] = v
    _check_partner(a.get("partner", None), "partner" in a, results, fail, calls, user_owner)
    return fails


_NEGATED = re.compile(r"\b(no|without|not|n't|lack\w*|unavailable|can't|cannot)\W+(?:\w+\W+){0,4}?"
                      r"(film|tape|snaps?)\b", re.I)
_SOURCE = re.compile(r"\b(film|tape|all-22|snap counts?|snap share|snaps)\b", re.I)


def cites_unavailable_source(text: str) -> bool:
    """Film, tape or snaps used as evidence. Saying they're unavailable is fine."""
    return bool(_SOURCE.search(_NEGATED.sub("", text or "")))


def _check_partner(partner, present, results, fail, calls, user_owner):
    """'none', or a structured read citing the other manager's roster.
    Arbitrary strings and evidence from unrelated tools don't pass."""
    if not present or partner == "none":
        return
    if not isinstance(partner, dict):
        fail("partner_unstructured", None, "partner must be 'none' or {read, evidence_refs}")
        return
    if not (partner.get("read") or "").strip() or partner.get("read", "").strip().lower() == "none":
        fail("partner_unstructured", None, "partner.read is empty; use 'none' instead")
        return
    refs = partner.get("evidence_refs") or []
    if not refs:
        fail("partner_without_evidence", None, "the partner read cites no roster evidence")
        return
    appropriate = 0
    for ref in refs:
        if _check_ref(ref, results, fail, None, "partner") is _MISSING:
            continue
        name, inp = (calls or {}).get((ref or {}).get("call"), (None, {}))
        if name not in PARTNER_EVIDENCE_TOOLS:
            fail("partner_evidence_not_roster", None,
                 f"partner evidence {ref.get('call')!r} comes from {name or 'an unknown tool'}, not a roster")
            continue
        owner = str((inp or {}).get("owner") or "").strip().lower()
        if user_owner and owner == user_owner.strip().lower():
            fail("partner_evidence_is_own_roster", None, "partner evidence cites the user's own roster")
            continue
        appropriate += 1
    if not appropriate:
        fail("partner_without_roster", None, "the partner read needs at least one cite of the partner's roster")


_MISSING = object()


def _check_ref(ref, results, fail, i, who):
    if not isinstance(ref, dict):
        fail("bad_ref", i, f"{who}: an evidence reference must be {{call, path}}")
        return _MISSING
    call, path = ref.get("call"), ref.get("path", "")
    if call not in results:
        fail("unknown_call", i, f"{who}: evidence call {call!r} isn't a tool result from this turn")
        return _MISSING
    try:
        return resolve_path(results[call], path)
    except KeyError:
        fail("bad_path", i, f"{who}: path {path!r} isn't in the result of {call}")
        return _MISSING


def _decimals(x: float) -> int:
    t = repr(float(x))
    return 0 if t.endswith(".0") else len(t.split(".")[1]) if "." in t else 0


def compute(operation: str, values: list[float]):
    if operation == "sum":
        return sum(values)
    if operation == "mean":
        return sum(values) / len(values) if values else None
    if len(values) != 2:
        return None
    a, b = values
    if operation == "difference":
        return a - b
    if b == 0:
        return None
    return a / b * (100 if operation == "percent" else 1)


def _finite_number(v) -> bool:
    import math
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _check_calculation(c, k, results, fail, done=None):
    """Recompute one calculation. Returns its value when it checks out, else
    None after recording why. Every operand is evidence, an earlier
    calculation, or a unit constant (1, 10, 100, 1000); statistical inputs
    typed in as constants are refused."""
    if not isinstance(c, dict):
        fail("bad_calculation", None, f"calculation {k} must be an object")
        return None
    label = (c.get("label") or "").strip() or f"calculation {k}"
    op = c.get("operation")
    if op not in OPERATIONS:
        fail("bad_calculation", None, f"{label}: operation must be one of {OPERATIONS}")
        return None
    operands = c.get("operands")
    if not isinstance(operands, list) or not operands:
        fail("bad_calculation", None, f"{label}: no operands")
        return None
    values = []
    for o in operands:
        if not isinstance(o, dict):
            fail("bad_operand", None, f"{label}: each operand must be an object")
            return None
        if "constant" in o:
            v = o["constant"]
            if not _finite_number(v):
                fail("bad_operand", None, f"{label}: constant must be a finite number")
                return None
            if float(v) not in UNIT_CONSTANTS:
                fail("statistical_input_as_constant", None,
                     f"{label}: {v} was typed in; statistical inputs must come from evidence "
                     "(only 1, 10, 100 or 1000 as unit constants)")
                return None
            if not (o.get("why") or "").strip():
                fail("bad_operand", None, f"{label}: a unit constant needs a why")
                return None
            values.append(float(v))
            continue
        if "calc" in o:
            prior = (done or {}).get((o.get("calc") or "").strip())
            if prior is None:
                fail("bad_operand", None, f"{label}: no earlier valid calculation named {o.get('calc')!r}")
                return None
            values.append(prior)
            continue
        v = _check_ref(o, results, fail, None, label)
        if v is _MISSING:
            return None
        if not _finite_number(v):
            fail("operand_not_numeric", None,
                 f"{label}: {o.get('path')!r} is {'null' if v is None else type(v).__name__}, not a finite number")
            return None
        values.append(float(v))
    got = compute(op, values)
    if got is None:
        fail("bad_calculation", None, f"{label}: {op} can't be computed from {len(values)} operand(s)")
        return None
    result = c.get("result")
    if not _finite_number(result):
        fail("bad_calculation", None, f"{label}: result must be a finite number")
        return None
    tol = max(0.5 * 10 ** -_decimals(result), abs(got) * 0.005) + 1e-9
    if abs(got - float(result)) > tol:
        fail("calculation_mismatch", None, f"{label}: {op} of the operands is {got:.4g}, not {result}")
        return None
    return float(result)


def untraced_numbers(a: dict, results: dict) -> int:
    """Instrumentation only (never a failure): figures in prose that match
    neither the cited evidence nor a calculation's result."""
    count = 0
    calc = [float(c["result"]) for c in a.get("calculations") or [] if isinstance(c.get("result"), (int, float))]
    for p in a.get("players") or []:
        if not isinstance(p, dict):
            continue
        cited = []
        for ref in p.get("evidence_refs") or []:
            try:
                cited.append(resolve_path(results[ref.get("call")], ref.get("path", "")))
            except Exception:  # noqa: BLE001
                pass
        leaves = _numeric_leaves(cited) + calc
        for v, dec, pct in numbers_to_check(p.get("outlook") or ""):
            if not _matches(v, dec, pct, leaves):
                count += 1
    return count


def looks_like_evaluation(text: str, names: list[str]) -> bool:
    """Instrumentation only (never enforced): two or more known player names
    plus trade or comparison wording."""
    t = (text or "").lower()
    if not re.search(r"\b(for|trade|offer|give|get|thoughts on|compare|vs\.?|or|over|sell|buy|start|sit|drop|add)\b", t):
        return False
    hits = sum(1 for n in names if n and len(n) > 4 and n.lower() in t)
    return hits >= 2


# ── the loop ─────────────────────────────────────────────────────────────────
async def _call(client, model, max_tokens, system, messages, tools, tool_choice=None):
    """One metered model call, exactly as api.run_chat_loop meters a round."""
    try:
        counted = await asyncio.to_thread(client.messages.count_tokens, model=model, system=system,
                                          messages=messages, tools=tools)
        counted_input = int(getattr(counted, "input_tokens", 0) or 0)
    except Exception:  # noqa: BLE001 - pessimistic estimate, never unmetered
        counted_input = -(-(len(str(messages)) + len(system) + len(json.dumps(tools))) // 3)
    try:
        reservation = budget.reserve(model, counted_input, max_tokens)
    except budget.BudgetExhausted as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except budget.BudgetUnavailable:
        raise HTTPException(status_code=503, detail="Spend accounting is unavailable, so this request "
                                                    "cannot be authorised. Try again shortly.")
    except budget.UnpricedModel as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    kw = {"model": model, "max_tokens": max_tokens, "system": system, "messages": messages, "tools": tools}
    if tool_choice:
        kw["tool_choice"] = tool_choice
    resp = await asyncio.to_thread(client.messages.create, **kw)     # a failure keeps its reservation
    usage = getattr(resp, "usage", None)
    budget.settle(reservation, getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0)
    return resp


def _latest_user_text(messages):
    return next((m["content"] for m in reversed(messages)
                 if m.get("role") == "user" and isinstance(m.get("content"), str)), "")


def _earlier_market(messages) -> bool:
    """Did an earlier reply in this conversation already quote the market?"""
    for m in messages[:-1]:
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and MARKET_WORDS.search(m["content"]):
            return True
    return False


async def run_reasoning_loop(*, model: str, max_tokens: int, system: str, messages: list, client, execute_tool,
                             tools: list | None = None, user_roster_ids=None, player_names=None,
                             user_owner: str | None = None) -> dict:
    import api
    tools = api.CHAT_TOOLS if tools is None else tools
    if user_owner is None:
        user_owner = api.LEAGUE.get("my_display_name")
    by_name = {t["name"]: t for t in tools}
    ordinary_tools = tools + [BEGIN_EVALUATION_TOOL]
    research_tools = [FIND_PLAYER_TOOL, ROSTER_FOOTBALL_TOOL] + \
        [t for t in tools if t["name"] in FOOTBALL_TOOLS] + [SUBMIT_ASSESSMENT_TOOL]
    judgment_tools = tools
    latest = _latest_user_text(messages)
    trace = {"workflow": "ordinary", "calls": 0, "phase_calls": {}, "forced": [], "entry": None,
             "entry_overhead_calls": 0, "market_seen_before_assessment": False,
             "market_seen_earlier_in_conversation": _earlier_market(messages),
             "assessment_valid": None, "validation_failures": [], "validation_failures_after_repair": [],
             "players": 0, "secondary_share": None, "likely_missed_evaluation": False}
    results: dict = {}           # tool_use id -> result as the model saw it
    calls_meta: dict = {}        # tool_use id -> (tool name as called, its input)
    phase = "ordinary"
    research_left = judgment_left = 0
    repaired = False
    final = None

    def count(ph):
        trace["calls"] += 1
        trace["phase_calls"][ph] = trace["phase_calls"].get(ph, 0) + 1

    async def run_tools(blocks, transform=None, alias=None):
        outs = await asyncio.gather(*[asyncio.to_thread(execute_tool, (alias or {}).get(b.name, b.name), b.input,
                                                        latest) for b in blocks])
        return [transform(r) if transform else r for r in outs]

    def append(resp, pairs, note=None):
        messages.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
        content = []
        for b, r in pairs:
            results[b.id] = r
            calls_meta[b.id] = (b.name, b.input if isinstance(b.input, dict) else {})
            item = {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(r)}
            if isinstance(r, dict) and r.get("_is_error"):
                item = {"type": "tool_result", "tool_use_id": b.id, "content": r["message"], "is_error": True}
            content.append(item)
        if note:
            content.append({"type": "text", "text": note})
        messages.append({"role": "user", "content": content})

    def enter(at_call):
        nonlocal phase, research_left
        phase = "research"
        trace["workflow"] = "evaluation"
        trace["entry"] = {"call": at_call, "late": at_call > 1}
        trace["entry_overhead_calls"] = 1
        remaining = HARD_CAP - trace["calls"]
        # Keep room for assessment (1), repair (1) and judgment (2).
        research_left = max(0, min(RESEARCH_MAX, remaining - 4))
        if research_left < RESEARCH_MAX:
            trace["forced"].append(f"research_budget_{research_left}_after_late_entry")

    def start_judgment(note_prefix=""):
        nonlocal phase, judgment_left
        phase = "judgment"
        judgment_left = max(1, min(JUDGMENT_MAX, HARD_CAP - trace["calls"]))
        return (note_prefix + "\n\n" if note_prefix else "") + JUDGMENT_NOTE.format(n=judgment_left)

    while trace["calls"] < HARD_CAP:
        if phase == "ordinary":
            if trace["calls"] >= ORDINARY_CAP:
                break
            resp = await _call(client, model, max_tokens, system, messages, ordinary_tools)
            count("ordinary")
            if resp.stop_reason != "tool_use":
                final = resp
                break
            blocks = [b for b in resp.content if b.type == "tool_use"]
            begin = [b for b in blocks if b.name == "begin_evaluation"]
            if begin:
                others = [b for b in blocks if b.name != "begin_evaluation"]
                # The call that entered is the entry call, not an ordinary one.
                trace["phase_calls"]["ordinary"] -= 1
                if not trace["phase_calls"]["ordinary"]:
                    del trace["phase_calls"]["ordinary"]
                trace["phase_calls"]["entry"] = 1
                enter(trace["calls"])
                trace["entry"]["alone"] = not others
                trace["entry"]["deferred_calls"] = len(others)
                pairs = [(b, {"started": True, "phase": "research", "research_calls": research_left,
                              "tools": [t["name"] for t in research_tools]}) for b in begin[:1]]
                pairs += [(b, {"_is_error": True, "message": "begin_evaluation is the only call that ran; "
                               "evaluation started, so make this call again during research"}) for b in begin[1:]]
                pairs += [(b, {"_is_error": True, "message": "deferred: evaluation started, redo in research"})
                          for b in others]
                if research_left == 0:
                    append(resp, pairs, "Research budget is spent: submit your assessment now.")
                else:
                    append(resp, pairs)
                continue
            if any(b.name in MARKET_TOOLS for b in blocks):
                trace["market_seen_before_assessment"] = True
            outs = await run_tools(blocks)
            append(resp, list(zip(blocks, outs)))
            continue

        if phase == "research":
            if research_left > 0:
                resp = await _call(client, model, max_tokens, system, messages, research_tools)
                count("research")
                research_left -= 1
            else:
                trace["forced"].append("assessment_forced")
                resp = await _call(client, model, max_tokens, system, messages, [SUBMIT_ASSESSMENT_TOOL],
                                   {"type": "tool", "name": "submit_assessment"})
                count("assessment")
            if resp.stop_reason != "tool_use":
                # Text before any assessment: the evaluation skipped its own step.
                trace["forced"].append("text_before_assessment")
                final = resp
                break
            blocks = [b for b in resp.content if b.type == "tool_use"]
            subs = [b for b in blocks if b.name == "submit_assessment"]
            if subs and len(blocks) == 1:
                if "assessment" not in trace["phase_calls"]:
                    # Submitted voluntarily inside a research call: count it as the assessment.
                    trace["phase_calls"]["research"] -= 1
                    trace["phase_calls"]["assessment"] = 1
                    if not trace["phase_calls"]["research"]:
                        del trace["phase_calls"]["research"]
                phase = "assess"
                pending = (resp, subs[0])
            else:
                pairs = []
                rest = [b for b in blocks if b.name != "submit_assessment"]
                outs = await run_tools([b for b in rest if b.name in {t["name"] for t in research_tools}],
                                       transform=strip_market, alias=RESEARCH_ALIASES)
                it = iter(outs)
                for b in blocks:
                    if b.name == "submit_assessment":
                        pairs.append((b, {"_is_error": True,
                                          "message": "not accepted: call submit_assessment alone, after reading results"}))
                    elif b.name in {t["name"] for t in research_tools}:
                        pairs.append((b, next(it)))
                    else:
                        pairs.append((b, {"_is_error": True, "message": "market tools come after the assessment"}))
                append(resp, pairs, "Research budget is spent: submit your assessment now." if research_left == 0
                       else None)
                continue

        if phase == "assess":
            resp, sub = pending
            a = sub.input if isinstance(sub.input, dict) else {}
            fails = validate_assessment(a, results, user_roster_ids, calls=calls_meta, user_owner=user_owner)
            players = [p for p in (a.get("players") or []) if isinstance(p, dict)]
            trace["players"] = len(players)
            trace["outlook_drivers"] = sum(len(p.get("outlook_drivers") or []) for p in players)
            trace["calculations"] = len(a.get("calculations") or [])
            trace["untraced_numbers"] = untraced_numbers(a, results)
            trace["limits_stated"] = bool(a.get("limits"))
            trace["partner_evidenced"] = bool(isinstance(a.get("partner"), dict) and a["partner"].get("evidence_refs"))
            trace["secondary_share"] = (round(sum(p.get("weight") == "secondary" for p in players) / len(players), 2)
                                        if players else None)
            if not repaired:
                trace["validation_failures"] = [f["code"] for f in fails]
            else:
                trace["validation_failures_after_repair"] = [f["code"] for f in fails]
            room_for_repair = HARD_CAP - trace["calls"] >= 2
            if fails and not repaired and room_for_repair:
                repaired = True
                append(resp, [(sub, {"_is_error": True, "message": "Validation failed; fix these and submit again: "
                                     + "; ".join(f["detail"] for f in fails)})])
                resp = await _call(client, model, max_tokens, system, messages, [SUBMIT_ASSESSMENT_TOOL],
                                   {"type": "tool", "name": "submit_assessment"})
                count("repair")
                subs = [b for b in resp.content if b.type == "tool_use" and b.name == "submit_assessment"]
                if subs:
                    pending = (resp, subs[0])
                    continue
                trace["forced"].append("repair_returned_no_assessment")
                final = resp
                break
            if fails and repaired is False:
                trace["forced"].append("no_room_for_repair")
            trace["assessment_valid"] = not fails
            note = start_judgment(FAILED_NOTE.format(items="; ".join(f["detail"] for f in fails)) if fails else "")
            append(resp, [(sub, {"accepted": True, "valid": not fails})], note)
            continue

        if phase == "judgment":
            last = judgment_left == 1 or trace["calls"] == HARD_CAP - 1
            if last:
                trace["forced"].append("judgment_final_text")
            resp = await _call(client, model, max_tokens, system, messages, judgment_tools,
                               {"type": "none"} if last else None)
            count("judgment")
            judgment_left -= 1
            if resp.stop_reason != "tool_use" or last:
                final = resp
                break
            blocks = [b for b in resp.content if b.type == "tool_use"]
            known = [b for b in blocks if b.name in by_name]
            outs = iter(await run_tools(known))
            append(resp, [(b, next(outs) if b.name in by_name else
                           {"_is_error": True, "message": f"unknown tool {b.name}"}) for b in blocks])
            continue

    if trace["workflow"] == "ordinary" and player_names is not None:
        trace["likely_missed_evaluation"] = looks_like_evaluation(latest, player_names)
    if final is None:
        return {"error": "Tool-calling loop reached maximum rounds without a final text response.", "workflow": trace}
    payload = final.model_dump()
    if not any(b.get("type") == "text" and (b.get("text") or "").strip() for b in payload.get("content") or []):
        payload["error"] = f"The model returned no text (stop_reason: {payload.get('stop_reason')})."
    payload["workflow"] = trace
    return payload
