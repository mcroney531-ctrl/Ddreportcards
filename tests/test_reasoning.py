"""Layer 2 (reasoning.py): entry, market deferral, assessment validation,
repair, judgment and the 8-call cap, with a scripted model and no network."""
import asyncio
import copy
import json
import unittest
from unittest import mock

from anthropic.types import Message

import api
import budget
import reasoning as r


def msg(*blocks, stop=None):
    content = []
    for i, b in enumerate(blocks):
        if isinstance(b, str):
            content.append({"type": "text", "text": b})
        else:
            name, inp, bid = b
            content.append({"type": "tool_use", "id": bid, "name": name, "input": inp})
    stop = stop or ("tool_use" if any(c["type"] == "tool_use" for c in content) else "end_turn")
    return Message.model_validate({"id": "m", "type": "message", "role": "assistant", "model": "m",
                                   "content": content, "stop_reason": stop, "stop_sequence": None,
                                   "usage": {"input_tokens": 10, "output_tokens": 5}})


PROFILE = {"identity": {"name": "QB One"}, "season": {"yards_per_attempt": 7.1, "sack_rate_pct": 16.0,
                                                      "passingYards": 632},
           "recent": {"games": [{"line": {"passingYards": 267.0}}]}}
ROSTER = {"owner": "me", "players": [{"player_id": "1", "name": "QB One", "dynasty_value": 4439,
                                      "dynasty_pos_rank": 9}], "draft_picks": [{"label": "2027 1st", "value": 3000}],
          "total_pick_value": 3000}

GOOD = {"players": [
    {"name": "QB One", "sleeper_id": "1", "side": "user_gives", "weight": "deciding",
     "evidence_refs": [{"call": "p1", "path": "season"}],
     "outlook": "7.1 yards per attempt with a 16% sack rate and 632 yards.", "trajectory": "mixed",
     "outlook_drivers": [{"driver": "Efficient when protected, but sacked too often", "direction": "unclear",
                          "evidence_refs": [{"call": "p1", "path": "season.sack_rate_pct"}]}]},
    {"name": "WR Two", "sleeper_id": "2", "side": "user_gets", "weight": "secondary",
     "evidence_refs": [{"call": "p1", "path": "recent.games[0].line.passingYards"}],
     "why_secondary": "A depth piece; the QB's 267-yard game is what moves this."}]}


class Script:
    """A fake Anthropic client that plays back responses and records each call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        outer = self

        class M:
            def count_tokens(self, **kw):
                return mock.Mock(input_tokens=100)

            def create(self, **kw):
                outer.calls.append(copy.deepcopy(kw))                     # the loop mutates messages
                return outer.responses.pop(0) if outer.responses else msg(("get_player_stats", {"sleeper_id": "1"},
                                                                           f"x{len(outer.calls)}"))
        self.messages = M()

    def tool_names(self, i):
        return [t["name"] for t in self.calls[i]["tools"]]


class LoopCase(unittest.TestCase):
    def setUp(self):
        self.executed = []
        self.reserves = 0
        p1 = mock.patch.object(budget, "reserve", side_effect=self._reserve)
        p2 = mock.patch.object(budget, "settle")
        p1.start(), p2.start()
        self.addCleanup(p1.stop), self.addCleanup(p2.stop)

    def _reserve(self, *a):
        self.reserves += 1
        return object()

    def execute(self, name, inp, latest=""):
        self.executed.append(name)
        if name == "get_player_profile":
            return PROFILE
        if name == "get_roster":
            return ROSTER
        return {"tool": name}

    def run_loop(self, client, text="Offer: QB One for WR Two?", history=(), **kw):
        msgs = list(history) + [{"role": "user", "content": text}]
        return asyncio.run(r.run_reasoning_loop(model="claude-sonnet-5", max_tokens=1000, system="s",
                                                messages=msgs, client=client, execute_tool=self.execute,
                                                tools=api.CHAT_TOOLS + api.LAYER1_TOOLS, **kw))


class EntryTest(LoopCase):
    def test_ordinary_turn_is_one_call_and_offers_begin_evaluation(self):
        c = Script(msg("Hi."))
        out = self.run_loop(c, "hello")
        self.assertEqual(out["workflow"]["workflow"], "ordinary")
        self.assertEqual(out["workflow"]["calls"], 1)
        self.assertIn("begin_evaluation", c.tool_names(0))

    def test_full_evaluation_defers_market_until_after_the_assessment(self):
        c = Script(msg(("begin_evaluation", {"players": ["QB One", "WR Two"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1"), ("get_roster_football", {"owner": "me"}, "f1")),
                   msg(("submit_assessment", GOOD, "s1")),
                   msg(("evaluate_trade", {"team_a_sends": ["1"], "team_b_sends": ["2"]}, "e1")),
                   msg("Verdict."))
        out = self.run_loop(c, user_roster_ids={"1"})
        w = out["workflow"]
        self.assertEqual(w["workflow"], "evaluation")
        self.assertEqual(w["entry"], {"call": 1, "late": False, "alone": True, "deferred_calls": 0})
        self.assertEqual(w["entry_overhead_calls"], 1)
        self.assertEqual(w["phase_calls"], {"entry": 1, "research": 1, "assessment": 1, "judgment": 2})
        self.assertTrue(w["assessment_valid"])
        self.assertEqual((w["players"], w["secondary_share"]), (2, 0.5))
        research = c.tool_names(1)
        self.assertFalse(r.MARKET_TOOLS & set(research))
        self.assertIn("find_player", research)
        self.assertIn("get_player_profile", research)
        # The football roster view went through get_roster but reached the model without values or picks.
        seen = json.dumps(c.calls[2]["messages"][-1]["content"])
        for leak in ("dynasty_value", "dynasty_pos_rank", "draft_picks", "total_pick_value", "4439"):
            self.assertNotIn(leak, seen)
        self.assertIn("evaluate_trade", c.tool_names(3))                 # judgment has the market tools
        self.assertEqual(c.calls[4]["tool_choice"], {"type": "none"})     # last judgment call forced to text
        self.assertEqual(self.executed, ["get_player_profile", "get_roster", "evaluate_trade"])
        self.assertEqual(out["content"][0]["text"], "Verdict.")
        self.assertEqual(self.reserves, w["calls"])                       # every call metered

    def test_begin_alongside_other_calls_runs_only_begin(self):
        c = Script(msg(("begin_evaluation", {"players": ["A"], "kind": "trade"}, "b1"),
                       ("get_player_value", {"player_name": "A"}, "v1")),
                   msg(("submit_assessment", {"players": []}, "s1")), msg(("submit_assessment", GOOD, "s2")),
                   msg("ok"))
        out = self.run_loop(c)
        self.assertNotIn("get_player_value", self.executed)
        results = c.calls[1]["messages"][-1]["content"]
        deferred = [x for x in results if x.get("tool_use_id") == "v1"][0]
        self.assertTrue(deferred["is_error"])
        self.assertIn("deferred: evaluation started", deferred["content"])
        self.assertEqual(out["workflow"]["entry"]["deferred_calls"], 1)
        self.assertFalse(out["workflow"]["entry"]["alone"])
        self.assertFalse(out["workflow"]["market_seen_before_assessment"])

    def test_late_entry_is_explicit_and_records_market_seen_first(self):
        c = Script(msg(("get_player_value", {"player_name": "A"}, "v1")),
                   msg(("begin_evaluation", {"players": ["A"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1b")),
                   msg(("submit_assessment", GOOD, "s1")), msg("Verdict."))
        out = self.run_loop(c)
        w = out["workflow"]
        self.assertEqual(w["entry"]["call"], 2)
        self.assertTrue(w["entry"]["late"])
        self.assertTrue(w["market_seen_before_assessment"])
        # Entry at call 2 leaves 6: research shrinks to 2 to keep assessment, repair and judgment.
        self.assertIn("research_budget_2_after_late_entry", w["forced"])
        self.assertEqual(w["phase_calls"]["research"], 2)
        self.assertIn("assessment_forced", w["forced"])
        self.assertEqual(c.calls[4]["tool_choice"], {"type": "tool", "name": "submit_assessment"})
        self.assertLessEqual(w["calls"], r.HARD_CAP)

    def test_market_quoted_earlier_in_the_conversation_is_recorded(self):
        c = Script(msg("ok"))
        out = self.run_loop(c, history=[{"role": "user", "content": "x"},
                                        {"role": "assistant", "content": "FantasyCalc has him at 4,000."}])
        self.assertTrue(out["workflow"]["market_seen_earlier_in_conversation"])


class PartnerInLoopTest(LoopCase):
    def test_partner_evidence_from_research_validates_in_the_loop(self):
        a = {"players": GOOD["players"][:1],
             "partner": {"read": "Deep at WR", "evidence_refs": [{"call": "f1", "path": "players"}]}}
        c = Script(msg(("begin_evaluation", {"players": ["QB One"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1"),
                       ("get_roster_football", {"owner": "Dale"}, "f1")),
                   msg(("submit_assessment", a, "s1")), msg("Verdict."))
        w = self.run_loop(c, user_owner="me")["workflow"]
        self.assertTrue(w["assessment_valid"])
        self.assertTrue(w["partner_evidenced"])

    def test_own_roster_is_not_partner_evidence_in_the_loop(self):
        a = {"players": GOOD["players"][:1],
             "partner": {"read": "Deep at WR", "evidence_refs": [{"call": "f1", "path": "players"}]}}
        c = Script(msg(("begin_evaluation", {"players": ["QB One"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1"),
                       ("get_roster_football", {"owner": "me"}, "f1")),
                   msg(("submit_assessment", a, "s1")), msg(("submit_assessment", a, "s2")), msg("Verdict."))
        w = self.run_loop(c, user_owner="me")["workflow"]
        self.assertIn("partner_evidence_is_own_roster", w["validation_failures"])


class BudgetTest(LoopCase):
    def test_never_more_than_eight_calls_and_the_last_is_forced_text(self):
        # A model that never stops calling research tools.
        c = Script(msg(("begin_evaluation", {"players": ["A"], "kind": "trade"}, "b1")),
                   *[msg(("get_player_profile", {"sleeper_id": "1"}, f"p{i}")) for i in range(3)],
                   msg(("submit_assessment", GOOD | {"players": GOOD["players"][:1]}, "s1")),
                   *[msg(("get_player_value", {"player_name": "A"}, f"v{i}")) for i in range(5)])
        out = self.run_loop(c)
        w = out["workflow"]
        self.assertEqual(len(c.calls), w["calls"])
        self.assertLessEqual(w["calls"], 8)
        self.assertEqual(w["phase_calls"], {"entry": 1, "research": 3, "assessment": 1, "judgment": 2})
        self.assertEqual(c.calls[-1]["tool_choice"], {"type": "none"})
        self.assertIn("judgment_final_text", w["forced"])

    def test_ordinary_turns_keep_five_calls(self):
        c = Script()                                                      # tools forever, never enters
        out = self.run_loop(c, "hello")
        self.assertEqual(len(c.calls), 5)
        self.assertIn("maximum rounds", out["error"])


class RepairTest(LoopCase):
    def test_one_repair_then_failures_are_surfaced_to_judgment(self):
        bad = {"players": [{"name": "QB One", "weight": "deciding", "evidence_refs": [{"call": "zz", "path": "a"}],
                            "outlook": "8.4 YPA on tape", "trajectory": "stable"}]}
        c = Script(msg(("begin_evaluation", {"players": ["QB One"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1")),
                   msg(("submit_assessment", bad, "s1")),
                   msg(("submit_assessment", bad, "s2")),
                   msg("Verdict with caveats."))
        out = self.run_loop(c)
        w = out["workflow"]
        self.assertEqual(c.calls[3]["tool_choice"], {"type": "tool", "name": "submit_assessment"})
        codes = ["unknown_call", "missing_outlook_driver", "unavailable_source_cited"]
        self.assertEqual(w["validation_failures"], codes)
        self.assertEqual(w["validation_failures_after_repair"], codes)
        self.assertFalse(w["assessment_valid"])
        note = c.calls[4]["messages"][-1]["content"][-1]["text"]
        self.assertIn("did not pass validation", note)
        self.assertIn("Do not present the assessment as verified", note)
        self.assertEqual(w["phase_calls"]["repair"], 1)

    def test_a_repaired_assessment_is_valid(self):
        bad = {"players": [GOOD["players"][0] | {"outlook_drivers": []}]}
        c = Script(msg(("begin_evaluation", {"players": ["QB One"], "kind": "trade"}, "b1")),
                   msg(("get_player_profile", {"sleeper_id": "1"}, "p1")),
                   msg(("submit_assessment", bad, "s1")),
                   msg(("submit_assessment", {"players": GOOD["players"][:1]}, "s2")), msg("ok"))
        w = self.run_loop(c)["workflow"]
        self.assertEqual(w["validation_failures"], ["missing_outlook_driver"])
        self.assertEqual(w["validation_failures_after_repair"], [])
        self.assertTrue(w["assessment_valid"])


class ValidateTest(unittest.TestCase):
    RES = {"p1": PROFILE}

    def codes(self, a, ids=None):
        return [f["code"] for f in r.validate_assessment(a, self.RES, ids)]

    def test_good_assessment_passes(self):
        self.assertEqual(self.codes(GOOD, {"1"}), [])

    def test_structure(self):
        self.assertEqual(self.codes({"players": []}), ["no_players"])
        sec = {"players": [{"name": "A", "weight": "secondary", "evidence_refs": []}]}
        self.assertEqual(self.codes(sec), ["no_deciding_player", "missing_why_secondary", "secondary_without_evidence"])
        dec = {"players": [{"name": "A", "weight": "deciding", "evidence_refs": []}]}
        self.assertEqual(self.codes(dec), ["missing_outlook", "missing_trajectory", "missing_evidence",
                                           "missing_outlook_driver"])
        bad_driver = GOOD["players"][0] | {"outlook_drivers": [{"driver": "x", "direction": "up", "evidence_refs": []}]}
        self.assertEqual(self.codes({"players": [bad_driver]}), ["malformed_driver", "driver_without_evidence"])

    def test_refs_must_resolve_in_this_turns_results(self):
        p = GOOD["players"][0]
        self.assertEqual(self.codes({"players": [p | {"evidence_refs": [{"call": "p9", "path": "season"}]}]}),
                         ["unknown_call"])
        self.assertIn("bad_path", self.codes({"players": [p | {"evidence_refs": [{"call": "p1", "path": "season.qbr"}]}]}))
        self.assertEqual(r.resolve_path(PROFILE, "recent.games[0].line.passingYards"), 267.0)
        self.assertEqual(r.resolve_path(PROFILE, "$.season.yards_per_attempt"), 7.1)
        with self.assertRaises(KeyError):
            r.resolve_path(PROFILE, "recent.games[5]")

    def test_prose_numbers_are_not_policed_but_counted(self):
        p = GOOD["players"][0] | {"outlook": "Roughly 8.4 a throw since week 10, a 21% sack rate."}
        self.assertEqual(self.codes({"players": [p]}), [])                 # reasoning with numbers is fine
        self.assertEqual(r.untraced_numbers({"players": [p]}, self.RES), 2)  # instrumentation only

    PROF = dict(PROFILE, season=dict(PROFILE["season"], games_with_stats=4.0, nan_field=float("nan"),
                                       null_field=None, flag=True))

    def calc_codes(self, calcs):
        return [f["code"] for f in r.validate_assessment({"players": GOOD["players"][:1], "calculations": calcs},
                                                          {"p1": self.PROF})]

    def test_calculations_are_checked_by_recomputing(self):
        ypg = {"label": "yards per game", "operation": "ratio",
               "operands": [{"call": "p1", "path": "season.passingYards"}, {"call": "p1", "path": "season.games_with_stats"}],
               "result": 158.0}
        share = {"label": "share", "operation": "percent",
                 "operands": [{"call": "p1", "path": "recent.games[0].line.passingYards"},
                              {"call": "p1", "path": "season.passingYards"}], "result": 42.2}
        gap = {"label": "gap", "operation": "difference",
               "operands": [{"call": "p1", "path": "season.passingYards"},
                            {"call": "p1", "path": "recent.games[0].line.passingYards"}], "result": 365}
        self.assertEqual(self.calc_codes([ypg, share, gap]), [])
        self.assertEqual(self.calc_codes([ypg | {"result": 170.0}]), ["calculation_mismatch"])
        # A derived figure in prose that a calculation backs is traced.
        p = GOOD["players"][0] | {"outlook": "about 158.0 yards a game"}
        self.assertEqual(r.untraced_numbers({"players": [p], "calculations": [ypg]}, {"p1": self.PROF}), 0)

    def test_null_nonfinite_and_boolean_operands_fail(self):
        base = {"label": "x", "operation": "ratio", "result": 1.0}
        for path, why in (("season.null_field", "null"), ("season.nan_field", "nan"), ("season.flag", "bool"),
                          ("recent.games[0].line", "object")):
            with self.subTest(why):
                calc = base | {"operands": [{"call": "p1", "path": path}, {"constant": 1, "why": "unit"}]}
                self.assertEqual(self.calc_codes([calc]), ["operand_not_numeric"])
        self.assertEqual(self.calc_codes([base | {"operands": [{"constant": float("inf"), "why": "x"}]}]), ["bad_operand"])
        inf_result = base | {"operands": [{"call": "p1", "path": "season.passingYards"}, {"constant": 1, "why": "u"}],
                             "result": float("inf")}
        self.assertEqual(self.calc_codes([inf_result]), ["bad_calculation"])

    def test_empty_and_malformed_calculations_fail(self):
        self.assertEqual(self.calc_codes([{"label": "e", "operation": "sum", "operands": [], "result": 0}]),
                         ["bad_calculation"])
        self.assertEqual(self.calc_codes([{"label": "e", "operation": "sum", "result": 0}]), ["bad_calculation"])
        self.assertEqual(self.calc_codes(["not an object"]), ["bad_calculation"])
        self.assertEqual(self.calc_codes([{"label": "e", "operation": "sum", "operands": ["x"], "result": 0}]),
                         ["bad_operand"])
        self.assertEqual([f["code"] for f in r.validate_assessment(
            {"players": GOOD["players"][:1], "calculations": "nope"}, {"p1": self.PROF})], ["bad_calculation"])

    def test_statistical_inputs_cannot_be_typed_in_but_unit_constants_can(self):
        typed = {"label": "sack rate", "operation": "percent",
                 "operands": [{"constant": 17, "why": "sacks"}, {"constant": 98, "why": "dropbacks"}], "result": 17.3}
        self.assertEqual(self.calc_codes([typed]), ["statistical_input_as_constant"])
        games = {"label": "ypg", "operation": "ratio",
                 "operands": [{"call": "p1", "path": "season.passingYards"}, {"constant": 4, "why": "games"}],
                 "result": 158.0}
        self.assertEqual(self.calc_codes([games]), ["statistical_input_as_constant"])
        no_why = {"label": "pct", "operation": "ratio",
                  "operands": [{"call": "p1", "path": "season.sack_rate_pct"}, {"constant": 100}], "result": 0.16}
        self.assertEqual(self.calc_codes([no_why]), ["bad_operand"])
        self.assertEqual(self.calc_codes([no_why | {"operands": no_why["operands"][:1] +
                                                   [{"constant": 100, "why": "percent to fraction"}]}]), [])

    def test_calculations_can_build_on_earlier_ones(self):
        total = {"label": "yards", "operation": "sum",
                 "operands": [{"call": "p1", "path": "season.passingYards"}, {"constant": 1000, "why": "unit check"}],
                 "result": 1632}
        chained = {"label": "per game", "operation": "ratio",
                   "operands": [{"calc": "yards"}, {"call": "p1", "path": "season.games_with_stats"}], "result": 408}
        self.assertEqual(self.calc_codes([total, chained]), [])
        self.assertEqual(self.calc_codes([chained]), ["bad_operand"])                  # unknown earlier calc
        self.assertEqual(self.calc_codes([total | {"result": 1}, chained]),
                         ["calculation_mismatch", "bad_operand"])                     # can't build on a failed one

    def test_a_return_from_injury_can_be_named_as_a_driver(self):
        harvey = {"season": {"targets_per_game": 4.7, "catch_rate_pct": 90.9},
                  "recent": {"games": [{"status": "played"}, {"status": "no_record"}, {"status": "no_record"},
                                       {"status": "played", "line": {"receptions": 5.0, "receivingYards": 49.0}}]},
                  "health": {"injury_status": None}}
        a = {"players": [{"name": "RB", "weight": "deciding", "outlook": "Back from IR with his receiving role intact.",
                          "trajectory": "improving", "evidence_refs": [{"call": "h1", "path": "season"}],
                          "outlook_drivers": [{"driver": "Returned from IR and caught all 5 targets in his first game back",
                                               "direction": "raises",
                                               "evidence_refs": [{"call": "h1", "path": "recent.games[3].line"},
                                                                 {"call": "h1", "path": "health"}]}]}]}
        self.assertEqual([f["code"] for f in r.validate_assessment(a, {"h1": harvey})], [])

    def test_film_and_snaps_cannot_be_cited_but_their_absence_can_be_stated(self):
        cited = GOOD["players"][0] | {"outlook": "The tape shows a struggling rookie."}
        self.assertIn("unavailable_source_cited", self.codes({"players": [cited]}))
        snaps = GOOD["players"][0] | {"outlook": "He played 40 snaps."}
        self.assertIn("unavailable_source_cited", self.codes({"players": [snaps]}))
        absent = GOOD["players"][0] | {"outlook": "Without film or snap data, the box score is all we have."}
        self.assertEqual(self.codes({"players": [absent]}), [])
        self.assertEqual(self.codes({"players": GOOD["players"][:1], "limits": ["No film or snap counts."]}), [])

    def partner_codes(self, partner, present=True):
        res = {"p1": PROFILE, "rf": {"owner": "dale", "players": [{"position": "QB"}]},
               "mine": {"owner": "me", "players": []}}
        calls = {"p1": ("get_player_profile", {"sleeper_id": "1"}), "rf": ("get_roster_football", {"owner": "Dale"}),
                 "mine": ("get_roster_football", {"owner": "Me"})}
        a = {"players": GOOD["players"][:1]} | ({"partner": partner} if present else {})
        return [f["code"] for f in r.validate_assessment(a, res, calls=calls, user_owner="me")]

    def test_partner_is_none_or_a_structured_read_citing_his_roster(self):
        self.assertEqual(self.partner_codes(None, present=False), [])
        self.assertEqual(self.partner_codes("none"), [])
        ok = {"read": "Thin at QB, so a starter matters to him", "evidence_refs": [{"call": "rf", "path": "players"}]}
        self.assertEqual(self.partner_codes(ok), [])

    def test_partner_bypasses_are_closed(self):
        self.assertEqual(self.partner_codes("He is contending and needs a QB"), ["partner_unstructured"])
        self.assertEqual(self.partner_codes({"read": "none"}), ["partner_unstructured"])
        self.assertEqual(self.partner_codes({"read": "Needs a QB"}), ["partner_without_evidence"])
        self.assertEqual(self.partner_codes({"read": "Needs a QB", "evidence_refs": [{"call": "p1", "path": "season"}]}),
                         ["partner_evidence_not_roster", "partner_without_roster"])          # a profile isn't his roster
        self.assertEqual(self.partner_codes({"read": "Needs a QB", "evidence_refs": [{"call": "mine", "path": "players"}]}),
                         ["partner_evidence_is_own_roster", "partner_without_roster"])
        self.assertEqual(self.partner_codes({"read": "Needs a QB", "evidence_refs": [{"call": "zz", "path": "x"}]}),
                         ["unknown_call", "partner_without_roster"])
        self.assertEqual(self.partner_codes(["list"]), ["partner_unstructured"])

    def test_partner_schema_only_accepts_none_or_the_structured_form(self):
        sch = r.SUBMIT_ASSESSMENT_TOOL["input_schema"]["properties"]["partner"]["anyOf"]
        self.assertEqual(sch[0], {"type": "string", "enum": ["none"]})
        self.assertEqual(sch[1]["required"], ["read", "evidence_refs"])
        self.assertFalse(sch[1]["additionalProperties"])


class HelpersTest(unittest.TestCase):
    def test_strip_market_is_recursive(self):
        self.assertEqual(r.strip_market(ROSTER), {"owner": "me", "players": [{"player_id": "1", "name": "QB One"}]})

    def test_missed_evaluation_detector_is_instrumentation(self):
        names = ["George Pickens", "KC Concepcion"]
        self.assertTrue(r.looks_like_evaluation("George Pickens for KC Concepcion?", names))
        self.assertFalse(r.looks_like_evaluation("How's George Pickens doing?", names))

    def test_production_chat_does_not_use_the_reasoning_loop(self):
        import inspect
        self.assertNotIn("import reasoning", inspect.getsource(api))
        self.assertNotIn("run_reasoning_loop", inspect.getsource(api))


if __name__ == "__main__":
    unittest.main()
