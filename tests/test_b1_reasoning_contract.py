"""
B1 (football reasoning): the backend prompt and tool-description contract.

Production Phase A (evals/b1_baseline_chat_prompt.py, deployed at f3ed767)
behaved like a trade calculator with commentary. None of its rules defined a
football evaluation. Rule 5 and the tool descriptions made FantasyCalc the
authority on "worth" and "fair". Stats were pulled only when the user made a
claim about play. B1, per the approved evaluation contract (r3), adds:

  * a HOW TO EVALUATE section: deciding questions found from the evidence,
    a football view formed independently of market value, the market as a
    reference (not a price), a verdict weighed across view, price, roster
    construction, window and risk, partner reasoning as labelled inference,
    statistics not film, and evidence that does work;
  * rule 1: evaluations pull stats for the deciding players;
  * rule 5: evaluate_trade is the market comparison, not who wins, and isn't
    re-run on follow-ups about the same trade;
  * rule 8: tenure is not ability;
  * rule 13: what the stats tool really returns (yards per route run and
    aDOT, cited as ESPN's), and partner reasoning allowed as a labelled read;
  * rule 17: no "long-term value" ambiguity; depth chart is a listed role;
  * rule 19: verify, don't delegate; batch lookups within five rounds;
  * tool descriptions reframed (market reference, listed role, appearances
    are not starts).

Everything else stays exactly as deployed.
"""
import json
import pathlib
import re
import subprocess
import unittest

import api
import chat_prompt
from evals import b1_baseline_chat_prompt as deployed

ROOT = pathlib.Path(__file__).resolve().parent.parent
TODAY = "2026-12-03"
NEW = chat_prompt.CHAT_SYSTEM_PROMPT.format(today=TODAY)
OLD = deployed.CHAT_SYSTEM_PROMPT.format(today=TODAY)
PRE_B1_TOOLS = json.loads((ROOT / "evals" / "b1_baseline_tools.json").read_text())
FOLLOW = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]


def rule(text: str, n: int) -> str:
    m = re.search(rf"(?m)^{n}\. (.*?)(?=^{n + 1}\. |\Z)", text, re.S)
    if not m:
        raise AssertionError(f"rule {n} not found")
    return m.group(1)


def section(text: str, start: str, end: str) -> str:
    return text[text.index(start):text.index(end)]


class BaselineIsWhatIsDeployedTest(unittest.TestCase):
    def test_pinned_copy_matches_f3ed767(self):
        src = subprocess.run(["git", "show", "f3ed767:chat_prompt.py"], capture_output=True, text=True, cwd=ROOT)
        if src.returncode != 0:
            self.skipTest("git history not available")
        ns = {}
        exec(compile(src.stdout, "deployed", "exec"), ns)
        self.assertEqual(deployed.CHAT_SYSTEM_PROMPT, ns["CHAT_SYSTEM_PROMPT"])
        self.assertEqual(deployed._conversation_stance(FOLLOW), ns["_conversation_stance"](FOLLOW))


class EvaluateSectionTest(unittest.TestCase):
    EVAL = section(NEW, "HOW TO EVALUATE.", "CRITICAL RULES")

    def test_placed_after_reading_intent_and_before_the_rules(self):
        self.assertLess(NEW.index("HOW TO READ HIS MESSAGE."), NEW.index("HOW TO EVALUATE."))
        self.assertLess(NEW.index("HOW TO EVALUATE."), NEW.index("CRITICAL RULES"))
        self.assertNotIn("HOW TO EVALUATE", OLD)

    def test_contract_principles_present(self):
        for s in (
            "a football analyst who has a trade calculator, not a calculator with commentary",
            "Let the evidence tell you which pieces matter",                       # not prescribed
            "Never hand a checkable question back to him",
            "independently of his market value, even though lookups return both together",
            "Age and experience are context, not a verdict",
            "Call a small sample small, and form the view anyway",
            "not film",                                                            # stats vs film
            "do not claim traits or technique",
            "Dynasty value is a market reference, not a price anyone has to pay or accept",
            "Any one of them can turn out to be decisive in a given trade, but none wins by default",
            "roster strategy or risk can outweigh a value gap, and a value gap can outweigh fit",
            "You may disagree with the market; say why when you do",
            "Judge rosters whole",
            "including how scarce quarterbacks are",
            "is a claim to test against that evidence, not a conclusion to adopt",
            "Evidence has to do work: change the read, firm it up, narrow the uncertainty or surface a risk",
        ):
            with self.subTest(s):
                self.assertIn(s, self.EVAL)

    def test_no_checklist_or_equation_wording(self):
        for s in ("before you look at his price", "Your verdict is the gap", "for every player", "for each player"):
            with self.subTest(s):
                self.assertNotIn(s, NEW)


class EditedRulesTest(unittest.TestCase):
    def test_rule_1_evaluations_pull_stats_for_deciding_players(self):
        self.assertIn("In an evaluation, the players the decision turns on are always among them", rule(NEW, 1))
        self.assertEqual(rule(NEW, 1).split(" In an evaluation,")[0], rule(OLD, 1).rstrip("\n").rstrip())

    def test_rule_5_market_comparison_not_winner_and_no_repeat_on_follow_ups(self):
        r5 = rule(NEW, 5)
        for s in ("When an evaluation needs the market comparison", "it does not tell you who wins",
                  "Do not re-run it on follow-ups about the same trade"):
            with self.subTest(s):
                self.assertIn(s, r5)
        self.assertNotIn("For any question about whether a trade is fair", r5)
        self.assertNotIn("For any trade, call evaluate_trade", NEW)
        # The completeness half of rule 5 is untouched.
        self.assertEqual(r5[r5.index("If the trade includes draft picks"):],
                         rule(OLD, 5)[rule(OLD, 5).index("If the trade includes draft picks"):])

    def test_rule_8_tenure_is_not_ability(self):
        self.assertIn("These labels describe tenure, not ability", rule(NEW, 8))

    def test_rule_13_states_what_the_stats_tool_returns(self):
        r13 = rule(NEW, 13)
        self.assertIn("ESPN's yards per route run and average depth of target", r13)
        self.assertIn("do not turn any of them into snap share, route participation or target share", r13)
        self.assertNotIn("but not snap or route participation", r13)

    def test_rule_13_partner_reasoning_as_a_labelled_read(self):
        self.assertIn("reason from those and present it as your read, never as fact", rule(NEW, 13))

    def test_rule_17_no_market_ambiguity_and_listed_role(self):
        r17 = rule(NEW, 17)
        self.assertNotIn("long-term value", r17)
        self.assertIn("future role and trajectory", r17)
        self.assertIn("depth_chart_order is a listed role, not proof of who starts", r17)
        self.assertIn("Call get_player_stats for the players an evaluation turns on", r17)

    def test_rule_19_verify_dont_delegate_and_batch(self):
        r19 = rule(NEW, 19)
        self.assertIn("never tell him he would need to verify it", r19)
        self.assertIn("request lookups that do not depend on each other together in the same round", r19)


class UntouchedTest(unittest.TestCase):
    def test_other_rules_byte_identical_to_deployed(self):
        for n in (2, 3, 4, 6, 7, 9, 10, 11, 12, 14, 15, 16):
            with self.subTest(rule=n):
                self.assertEqual(rule(NEW, n), rule(OLD, n))
        self.assertEqual(rule(NEW, 18).split("\n19. ")[0], rule(OLD, 18))

    def test_reading_intent_and_stance_unchanged(self):
        self.assertEqual(section(NEW, "HOW TO READ HIS MESSAGE.", "HOW TO EVALUATE."),
                         section(OLD, "HOW TO READ HIS MESSAGE.", "CRITICAL RULES"))
        self.assertEqual(chat_prompt._conversation_stance(FOLLOW), deployed._conversation_stance(FOLLOW))

    def test_size_growth_is_bounded(self):
        # The approved B1 wording adds about 4k characters (~1k tokens) to every
        # request: 27% over the deployed backend rules.
        self.assertLess(len(NEW), len(OLD) * 1.30)


class ToolDescriptionsTest(unittest.TestCase):
    NOW = {t["name"]: t for t in api.CHAT_TOOLS}
    BEFORE = {t["name"]: t for t in PRE_B1_TOOLS}

    def test_names_and_schemas_unchanged(self):
        self.assertEqual(list(self.NOW), list(self.BEFORE))
        for name in self.NOW:
            with self.subTest(name):
                self.assertEqual(self.NOW[name]["input_schema"], self.BEFORE[name]["input_schema"])

    def test_only_the_intended_descriptions_changed(self):
        changed = sorted(n for n in self.NOW if self.NOW[n]["description"] != self.BEFORE[n]["description"])
        self.assertEqual(changed, ["evaluate_trade", "get_player_news", "get_player_stats", "get_player_value",
                                   "get_team_roster"])

    def test_market_reference_not_worth_or_fairness_authority(self):
        pv, et = self.NOW["get_player_value"]["description"], self.NOW["evaluate_trade"]["description"]
        self.assertNotIn("Use for any question about what a player is worth", pv)
        self.assertIn("It is not a judgement of how good he is", pv)
        self.assertNotIn("ALWAYS use this for any trade-fairness question", et)
        self.assertIn("Compare how the market (FantasyCalc dynasty values) prices each side", et)

    def test_depth_chart_is_a_listed_role(self):
        for name in ("get_player_value", "get_team_roster", "get_player_news"):
            with self.subTest(name):
                d = self.NOW[name]["description"]
                self.assertIn("listed", d)
                self.assertNotIn("means the starter", d)
                self.assertNotIn("1=starter", d)

    def test_appearances_are_not_starts(self):
        self.assertIn("it is not starts, and nothing here returns starts", self.NOW["get_player_stats"]["description"])


if __name__ == "__main__":
    unittest.main()
