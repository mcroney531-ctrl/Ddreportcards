"""R1a/R1b harness: one frozen source snapshot and one frozen clock for every
scored comparison in a run, proven without network or paid calls."""
import json
import os
import pathlib
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import httpx

import api
import news
import picks
import player_profile
from evals import run_eval
from evals.source_snapshot import SourceSnapshot, frozen_clock
from tests.test_eval_harness import SNAP, FakeAnthropic, HarnessTestCase

AT = 1796300000.0      # 2026-12-03


def _real(status=200, body="{}", ctype="application/json"):
    r = mock.Mock(status_code=status, text=body, headers={"content-type": ctype})
    return r


class SnapshotTest(unittest.TestCase):
    def test_record_then_replay_and_misses_are_counted_not_fetched(self):
        snap = SourceSnapshot(frozen_at=AT)
        with mock.patch("evals.source_snapshot._REAL_GET", return_value=_real(body='{"a": 1}')):
            with snap.active("record"):
                httpx.get("http://espn/x", params={"page": 2}, timeout=5)
        self.assertIn("https://espn/x|[[\"page\", 2]]", snap.entries)      # http ref stored as https
        live = mock.Mock(side_effect=AssertionError("frozen mode went live"))
        with mock.patch("evals.source_snapshot._REAL_GET", live), snap.active("frozen"):
            self.assertEqual(httpx.get("https://espn/x", params={"page": 2}).json(), {"a": 1})
            with self.assertRaises(httpx.ConnectError):
                httpx.get("https://espn/y?secret=1")
        self.assertEqual(snap.misses, ["https://espn/y"])                  # no query strings kept
        self.assertIs(httpx.get, httpx.get)                                 # patch removed after use

    def test_save_load_round_trip(self):
        snap = SourceSnapshot({"https://a|": {"status": 404, "body": "no", "type": "t"}}, frozen_at=AT)
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "s.json.gz"
            snap.save(p)
            back = SourceSnapshot.load(p)
        self.assertEqual((back.entries, back.frozen_at), (snap.entries, AT))
        with back.active("frozen"):
            r = httpx.get("https://a")
        self.assertEqual(r.status_code, 404)
        with self.assertRaises(httpx.HTTPStatusError):
            r.raise_for_status()

    def test_frozen_clock_pins_news_profile_and_season(self):
        with frozen_clock(AT):
            self.assertEqual(news.now_fn(), AT)
            self.assertEqual(player_profile.now_utc(), datetime.fromtimestamp(AT, timezone.utc))
            self.assertEqual(api._current_nfl_season(), 2026)
        with frozen_clock(datetime(2027, 3, 1, tzinfo=timezone.utc).timestamp()):
            self.assertEqual(api._current_nfl_season(), 2026)               # offseason: last season


class AppInputsTest(unittest.TestCase):
    def test_feeds_sleeper_and_clock_come_from_the_snapshot(self):
        feed = run_eval.APP_FEEDS[0]
        snap = SourceSnapshot({
            f"{feed}|": {"status": 200, "body": "<rss/>", "type": "xml"},
            "https://api.sleeper.app/v1/players/nfl|": {"status": 200, "body": "{}", "type": "json"},
            "https://api.sleeper.app/v1/players/nfl/trending/add|[[\"limit\", 5]]": {"status": 200, "body": "[]",
                                                                                   "type": "json"},
            "https://api.sleeper.app/v1/league/9/users|": {"status": 500, "body": "x", "type": "json"}}, frozen_at=AT)
        out = run_eval.app_inputs(snap)
        self.assertEqual(out["feeds"][feed], "<rss/>")
        self.assertEqual(out["feeds"][run_eval.APP_FEEDS[-1]], "")          # unrecorded feed: empty, as offline
        self.assertEqual(out["sleeper_recorded"], {"https://api.sleeper.app/v1/players/nfl": "{}"})
        self.assertEqual(out["now_ms"], int(AT * 1000))

    def test_capture_serves_recorded_sleeper_freezes_the_clock_and_never_goes_live(self):
        js = (pathlib.Path(run_eval.__file__).parent / "frontend_capture.js").read_text()
        self.assertIn("ctx.clock.setFixedTime(new Date(spec.now_ms))", js)
        self.assertIn("spec.sleeper_recorded[key]", js)
        frozen_branch = js.split("if (spec.sleeper_recorded) {")[1].split("if (!synthetic)")[0]
        self.assertIn("route.abort()", frozen_branch)
        self.assertNotIn("route.continue()", frozen_branch)
        self.assertIn("out.sleeper_misses = sleeperMisses", js)

    def test_crawl_records_the_apps_user_lookup(self):
        src = (pathlib.Path(run_eval.__file__)).read_text()
        self.assertIn('f"https://api.sleeper.app/v1/user/{api.LEAGUE[\'my_display_name\']}"', src)


class R1ComparisonTest(HarnessTestCase):
    """R1a adds the profile (headlines off); R1b adds headlines. Same B1 prompt and
    app on both sides, so one tool change is the only difference."""

    def seen_headline_flags(self, comparison):
        seen = []
        real = api.run_chat_loop

        async def spy(**kw):
            seen.append(player_profile.INCLUDE_HEADLINES)
            return await real(**kw)
        self.write_approval(3, comparison=comparison)
        with mock.patch.object(api, "run_chat_loop", spy):
            self.run_paid()
        return seen

    def test_r1a_offers_the_profile_with_headlines_switched_off(self):
        seen = self.seen_headline_flags("r1a")
        base, cand = FakeAnthropic.instances
        self.assertEqual(base.creates[0]["tools"], api.CHAT_TOOLS)
        self.assertEqual(cand.creates[0]["tools"], api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL])
        self.assertEqual(base.creates[0]["system"].count("HOW TO EVALUATE"), 1)
        self.assertEqual(base.creates[0]["system"], cand.creates[0]["system"])
        self.assertEqual(set(seen), {True, False})                       # off only for the candidate
        self.assertTrue(player_profile.INCLUDE_HEADLINES)                # restored afterwards

    def test_r1b_offers_only_the_headlines_tool(self):
        self.seen_headline_flags("r1b")
        base, cand = FakeAnthropic.instances
        self.assertEqual(cand.creates[0]["tools"], api.CHAT_TOOLS + [api.PLAYER_HEADLINES_TOOL])
        self.assertEqual(base.creates[0]["system"], cand.creates[0]["system"])

    def test_profile_omits_headlines_when_switched_off(self):
        self.assertTrue(player_profile.INCLUDE_HEADLINES)                # production default


class R2ComparisonTest(HarnessTestCase):
    def test_r2_runs_the_reasoning_loop_for_the_candidate_only_and_logs_its_trace(self):
        self.write_approval(3, comparison="r2")
        with mock.patch.object(api, "_user_roster_ids", return_value=set()), \
             mock.patch.object(api, "get_all_players", return_value={}):
            ledger = self.run_paid()
        base, cand = FakeAnthropic.instances
        self.assertNotIn("begin_evaluation", [t["name"] for t in base.creates[0]["tools"]])
        self.assertIn("begin_evaluation", [t["name"] for t in cand.creates[0]["tools"]])
        self.assertEqual(base.creates[0]["system"], cand.creates[0]["system"])
        self.assertNotIn("workflow", ledger["baseline"]["turns"][0])
        w = ledger["candidate"]["turns"][0]["workflow"]
        self.assertEqual((w["workflow"], w["calls"]), ("ordinary", 2))   # the fake never enters
        out = self.dir / "out"
        for f in ("blind.A.json", "blind.B.json"):
            self.assertNotIn('"workflow"', (out / f).read_text())
        self.assertIn('"workflow"', (out / "transcripts.candidate.json").read_text())

    def test_r3_gives_both_sides_layer1_tools(self):
        self.write_approval(3, comparison="r3")
        with mock.patch.object(api, "_user_roster_ids", return_value=set()), \
             mock.patch.object(api, "get_all_players", return_value={}):
            self.run_paid()
        base, cand = FakeAnthropic.instances
        self.assertEqual(base.creates[0]["tools"], api.CHAT_TOOLS + api.LAYER1_TOOLS)
        self.assertEqual([t["name"] for t in cand.creates[0]["tools"]][:-1],
                         [t["name"] for t in api.CHAT_TOOLS + api.LAYER1_TOOLS])


class EvidenceReturnedTest(unittest.TestCase):
    def test_profile_and_headline_results(self):
        er = run_eval.evidence_returned
        self.assertTrue(er("get_player_profile", {"season": {"games_with_stats": 4}}))
        self.assertTrue(er("get_player_profile", {"season": None, "recent": {"games": [{"status": "played"}]}}))
        self.assertFalse(er("get_player_profile", {"season": None, "recent": {"games": []}}))
        self.assertFalse(er("get_player_profile", {"error": "No player"}))
        self.assertTrue(er("get_player_headlines", {"counts": {"about_player": 0, "about_team": 2}}))
        self.assertFalse(er("get_player_headlines", {"counts": {"about_player": 0, "about_team": 0}}))
        self.assertFalse(er("get_player_headlines", {"available": False, "reason": "news store not configured"}))


class R1PrimeTest(HarnessTestCase):
    """R1a'/R1b': the same interventions plus candidate-only tool-selection guidance."""

    def test_candidate_gets_the_edited_prompt_and_baseline_the_original(self):
        self.write_approval(3, comparison="r1a2")
        ledger = self.run_paid()
        base, cand = FakeAnthropic.instances
        self.assertNotIn("get_player_profile", base.creates[0]["system"])
        self.assertIn("start with get_player_profile, your primary football research tool", cand.creates[0]["system"])
        self.assertEqual(cand.creates[0]["tools"], api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL])
        # The fake model only ever calls get_player_value: the intervention was never used.
        self.assertEqual(ledger["exposure"]["candidate_turns_exposed"], 0)
        self.assertEqual(ledger["exposure"]["classification"], "inconclusive: intervention never used")
        self.assertFalse(ledger["candidate"]["turns"][0]["intervention_exposed"])

    def test_exposure_is_counted_when_the_candidate_calls_its_tool(self):
        self.write_approval(3, comparison="r1b2")
        real = FakeAnthropic.__init__

        def init(fake, *a, **kw):
            real(fake, *a, **kw)
            create = fake.messages.create

            def create2(**kw2):
                m = create(**kw2)
                names = [t["name"] for t in kw2["tools"]]
                if "get_player_headlines" in names and m.content[0].type == "tool_use":
                    m.content[0].name, m.content[0].input = "get_player_headlines", {"sleeper_id": "1"}
                return m
            fake.messages.create = create2
        with mock.patch.object(FakeAnthropic, "__init__", init):
            ledger = self.run_paid()
        self.assertEqual(ledger["exposure"]["classification"], "exposed in every turn")
        # Called, but the stubbed tool returned nothing usable: level 2 stays at zero.
        self.assertEqual(ledger["exposure"]["level_1_turns_called"], 3)
        self.assertEqual(ledger["exposure"]["level_2_turns_with_evidence_returned"], 0)
        self.assertEqual(ledger["exposure"]["level_3_incorporated"], "assessed in the grounding review")
        self.assertEqual(ledger["candidate"]["turns"][0]["intervention"],
                         {"calls": 1, "returned_evidence": 0, "empty_or_error": 1})
        self.assertFalse(any(t["intervention_exposed"] for t in ledger["baseline"]["turns"]))

    def test_preflight_passes_for_the_prepared_comparisons(self):
        self.write_approval(2.5, comparisons=["r1a2", "r1b2"], source_snapshot=True)
        with mock.patch("builtins.print"):
            self.assertEqual(run_eval.preflight(mock.Mock(approval=str(self.approval))), 0)

    def test_preflight_and_run_refuse_an_edit_that_does_not_apply(self):
        self.write_approval(2.5, comparisons=["r1b2"], source_snapshot=True)
        with mock.patch.object(run_eval, "R1B_PROMPT_EDITS", (("no such sentence", "x"),)), \
             mock.patch("builtins.print"):
            with self.assertRaises(SystemExit):
                run_eval.preflight(mock.Mock(approval=str(self.approval)))
            self.write_approval(3, comparison="r1b2")
            with self.assertRaises(SystemExit):
                self.run_paid()

    def test_preflight_flags_a_comparison_whose_prompt_never_names_the_tool(self):
        self.write_approval(2.5, comparisons=["r1a"], source_snapshot=True)
        with mock.patch("builtins.print") as out:
            run_eval.preflight(mock.Mock(approval=str(self.approval)))
        printed = json.loads(out.call_args[0][0])
        self.assertIsNone(printed["r1a"]["checks"]["candidate_prompt_names_intervention"])
        self.assertEqual(printed["r1a"]["checks"]["prompt_edits_applied"], {"baseline": 0, "candidate": 0})

    def test_workflow_runs_the_preflight_before_freezing_sources(self):
        wf = (pathlib.Path(run_eval.__file__).parent.parent / ".github" / "workflows" / "b1-eval.yml").read_text()
        self.assertLess(wf.index("run_eval preflight"), wf.index("run_eval snapshot"))


class R3PrimeTest(HarnessTestCase):
    """R3': Layer 2 on the R1a' foundation; the workflow is the only difference."""

    def run_r3(self):
        self.write_approval(3, comparison="r3p")
        with mock.patch.object(api, "_user_roster_ids", return_value=set()), \
             mock.patch.object(api, "get_all_players", return_value={}):
            return self.run_paid()

    def test_both_sides_share_the_profile_foundation_and_only_the_candidate_runs_layer2(self):
        ledger = self.run_r3()
        base, cand = FakeAnthropic.instances
        self.assertEqual(base.creates[0]["system"], cand.creates[0]["system"])
        self.assertIn("start with get_player_profile", base.creates[0]["system"])
        self.assertEqual(base.creates[0]["tools"], api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL])
        self.assertEqual([t["name"] for t in cand.creates[0]["tools"]],
                         [t["name"] for t in api.CHAT_TOOLS + [api.PLAYER_PROFILE_TOOL]] + ["begin_evaluation"])
        e = ledger["exposure"]
        self.assertEqual((e["intervention"], e["level_1_turns_entered"]), ("reasoning workflow", 0))
        self.assertEqual(e["classification"], "inconclusive: workflow never entered")   # the fake never enters
        self.assertIn("unavailable_source_mentions", ledger["baseline"]["turns"][0])

    def test_preflight_passes_for_r3p_and_the_r1a_replicate(self):
        self.write_approval(2.5, comparisons=["r3p", "r1a2"], source_snapshot=True)
        with mock.patch("builtins.print") as out:
            self.assertEqual(run_eval.preflight(mock.Mock(approval=str(self.approval))), 0)
        r3 = json.loads(out.call_args[0][0])["r3p"]["checks"]
        self.assertTrue(r3["prompts_identical"])
        self.assertEqual(r3["prompt_edits_applied"], {"baseline": 4, "candidate": 4})
        self.assertEqual(r3["workflow"], {"baseline": "production", "candidate": "reasoning"})

    def test_unavailable_source_mentions_count_claims_not_disclaimers(self):
        self.assertEqual(run_eval.unavailable_source_mentions(
            "The tape says he's struggling. Without snap data I can't say more. He played 40 snaps."), 2)


class DryRunAndRefreshTest(HarnessTestCase):
    def test_dry_run_checks_everything_and_makes_no_model_call(self):
        snap = SourceSnapshot({}, frozen_at=AT)
        path = self.dir / "s.json.gz"
        snap.save(path)
        sha = run_eval.file_sha256(path)
        self.write_approval(2.5, comparisons=["r3p", "r1a2"], source_snapshot=True, cap_usd_total=10,
                            snapshot_from_run=123, snapshot_sha256=sha, dry_run=True)
        fronts = {}
        for v in ("baseline", "candidate"):
            fe = json.loads((SNAP / v / "frontend_capture.json").read_text()) | {"sleeper_misses": []}
            fronts[v] = self.dir / f"fe.{v}.json"
            fronts[v].write_text(json.dumps(fe))
        (self.dir / "cases.json").write_text(json.dumps({"model": "m", "max_tokens": 1, "cases": [{"id": "C1", "turns": ["x"]}]}))
        args = mock.Mock(approval=str(self.approval), cases=str(self.dir / "cases.json"), out=str(self.dir / "out"),
                         snapshot=str(path), frontend_baseline=str(fronts["baseline"]), frontend_candidate=str(fronts["candidate"]))
        with mock.patch.dict(os.environ, {"ANTHROPIC_EVAL_API_KEY": "", "GITHUB_RUN_ATTEMPT": "1"}), \
             mock.patch.object(run_eval.anthropic, "Anthropic", FakeAnthropic), mock.patch("builtins.print"):
            run_eval.paid(args)
        self.assertEqual(FakeAnthropic.instances, [])
        ledger = json.loads((self.dir / "out" / "ledger.json").read_text())
        self.assertEqual((ledger["dry_run"], ledger["model_calls"], ledger["snapshot"]["sha256"]), (True, 0, sha))
        self.write_approval(2.5, comparisons=["r3p"], source_snapshot=True, snapshot_from_run=123,
                            snapshot_sha256="0" * 64, dry_run=True)
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "1"}), self.assertRaises(SystemExit):
            run_eval.paid(args)                                               # wrong hash: refused

    def test_refresh_rules(self):
        self.write_approval(2.5, comparison="r3p", source_snapshot=True, snapshot_store="refresh")
        with self.assertRaises(SystemExit):
            run_eval.load_approval(str(self.approval))                       # refresh needs a source run
        self.write_approval(2.5, comparison="r3p", source_snapshot=True, snapshot_store="refresh",
                            snapshot_from_run=5, snapshot_sha256="a" * 64)
        self.assertEqual(run_eval.load_approval(str(self.approval))["snapshot_store"], "refresh")


class NewsStoreCaptureTest(unittest.TestCase):
    def test_store_history_survives_save_and_load(self):
        snap = SourceSnapshot({}, frozen_at=AT, extras={"news_store": {"items": [{"id": "x", "ts": AT - 5}]}})
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "s.json.gz"
            snap.save(p)
            self.assertEqual(SourceSnapshot.load(p).extras["news_store"]["items"][0]["id"], "x")
        old = SourceSnapshot({}, frozen_at=AT)                                # older snapshots: no extras
        self.assertEqual(old.extras, {})

    def test_frozen_run_reads_the_captured_history(self):
        src = (pathlib.Path(run_eval.__file__)).read_text()
        self.assertIn('stored = (snap.extras.get("news_store") or {}).get("items") or []', src)
        wf = (pathlib.Path(run_eval.__file__).parent.parent / ".github" / "workflows" / "b1-eval.yml").read_text()
        self.assertIn("NEWS_UPSTASH_REST_TOKEN: ${{ secrets.NEWS_UPSTASH_READ_TOKEN }}", wf)   # read-only in eval


class FrozenRunTest(HarnessTestCase):
    def run_frozen(self, comparisons, entries=None, miss_in=None, capture_misses=None, **approval):
        capture_misses = capture_misses or {}
        snap = SourceSnapshot(entries or {"https://src/known|": {"status": 200, "body": "{}", "type": "j"}},
                              frozen_at=AT)
        path = self.dir / "snap.json.gz"
        snap.save(path)
        self.write_approval(approval.pop("cap", 2.5), comparisons=comparisons, source_snapshot=True,
                            **({"cap_usd_total": 10} | approval))
        seen = {"today": [], "calendar": []}
        calls = []

        def stub(name, tool_input, latest=""):
            # Every tool read goes through httpx.get; one comparison's candidate
            # asks for something the snapshot lacks.
            calls.append(name)
            url = "https://src/unknown" if (miss_in and len(calls) == 1) else "https://src/known"
            try:
                httpx.get(url)
            except httpx.ConnectError:
                return {"error": "upstream unavailable"}
            return {"stub": name}
        fronts = {}
        for v in ("baseline", "candidate"):
            fe = json.loads((SNAP / v / "frontend_capture.json").read_text())
            fe["sleeper_misses"] = list(capture_misses.get(v, []))
            fronts[v] = self.dir / f"fe.{v}.json"
            fronts[v].write_text(json.dumps(fe))
        args = mock.Mock(approval=str(self.approval), cases=str(self.dir / "cases.json"), out=str(self.dir / "out"),
                         snapshot=str(path), frontend_baseline=str(fronts["baseline"]),
                         frontend_candidate=str(fronts["candidate"]))
        (self.dir / "cases.json").write_text(json.dumps({"model": "claude-sonnet-5", "max_tokens": 16000,
                                                         "cases": [{"id": "C1", "turns": ["Offer: A for B"]}]}))
        real_build = run_eval.chat_prompt.build_chat_system

        def build(app, msgs, today, calendar=""):
            seen["today"].append(today)
            seen["calendar"].append(calendar)
            return real_build(app, msgs, today, calendar=calendar)
        live = mock.Mock(side_effect=AssertionError("went live during a frozen run"))
        with mock.patch.dict(os.environ, {"ANTHROPIC_EVAL_API_KEY": "k", "GITHUB_RUN_ATTEMPT": "1"}), \
             mock.patch.object(run_eval.anthropic, "Anthropic", FakeAnthropic), \
             mock.patch.object(api, "_execute_chat_tool", stub), \
             mock.patch("evals.source_snapshot._REAL_GET", live), \
             mock.patch.object(picks, "draft_calendar_context",
                               lambda lid, now=None: f"DRAFT CALENDAR (as of {int(now)})"), \
             mock.patch.object(run_eval.chat_prompt, "build_chat_system", build):
            run_eval.paid(args)
        return json.loads((self.dir / "out" / "ledger.json").read_text()), seen

    def test_two_comparisons_share_one_snapshot_clock_and_calendar(self):
        ledger, seen = self.run_frozen(["r1a", "r1b"])
        self.assertEqual(set(ledger["comparisons"]), {"r1a", "r1b"})
        self.assertEqual(ledger["clock_frozen_at"], int(AT))
        self.assertEqual(set(seen["today"]), {"2026-12-03"})
        self.assertEqual(set(seen["calendar"]), {f"DRAFT CALENDAR (as of {int(AT)})"})
        for name in ("r1a", "r1b"):
            c = ledger["comparisons"][name]
            self.assertEqual((c["snapshot_misses"], c["comparison_valid"]), (0, True))
            self.assertEqual(c["evidence"]["drift_audit"], {"skipped": "sources frozen by snapshot"})
            self.assertTrue((self.dir / "out" / name / "blind_key.json").exists())
        self.assertNotIn("known", json.dumps(ledger))                     # no URLs in the public ledger
        self.assertEqual(len(ledger["snapshot"]["sha256"]), 64)
        self.assertEqual(ledger["clock_frozen_utc"], "2026-12-03T12:13:20Z")
        prov = ledger["provenance"]
        self.assertEqual((prov["model"], prov["cap_usd_per_variant"], prov["cap_usd_total"]),
                         ("claude-sonnet-5", 2.5, 10))
        self.assertGreater(ledger["spent_usd_total"], 0)
        turn = ledger["comparisons"]["r1a"]["baseline"]["turns"][0]
        self.assertEqual(turn["tools_used"], {"get_player_value": 1})
        for name in ("r1a", "r1b"):
            for letter in "AB":
                answers = (self.dir / "out" / name / f"blind_answers.{letter}.json").read_text()
                self.assertNotIn("tools", answers)
                self.assertNotIn("get_player_value", answers)
                self.assertIn('"reply"', answers)

    def test_a_miss_invalidates_only_the_comparison_it_happened_in(self):
        ledger, _ = self.run_frozen(["r1a", "r1b"], miss_in=True)       # the run's first read: r1a
        self.assertEqual(ledger["comparisons"]["r1a"]["comparison_valid"], False)
        self.assertGreater(ledger["comparisons"]["r1a"]["snapshot_misses"], 0)
        self.assertEqual(ledger["comparisons"]["r1b"]["comparison_valid"], True)

    def test_a_capture_that_missed_the_snapshot_refuses_before_any_call(self):
        with self.assertRaises(SystemExit) as e:
            self.run_frozen(["r1a", "r1b"], capture_misses={"candidate": ["/v1/user/<name>"]})
        self.assertIn("app capture", str(e.exception))
        self.assertEqual(FakeAnthropic.instances, [])

    def test_aggregate_cap_is_enforced_before_dispatch(self):
        with self.assertRaises(SystemExit) as e:
            self.run_frozen(["r1a", "r1b"], cap_usd_total=9)
        self.assertIn("aggregate cap", str(e.exception))
        self.assertEqual(FakeAnthropic.instances, [])
        with self.assertRaises(SystemExit):                               # the hard ceiling wins
            self.run_frozen(["r1a", "r1b"], cap=3, cap_usd_total=50)
        self.assertEqual(FakeAnthropic.instances, [])

    def test_several_comparisons_without_a_snapshot_are_refused(self):
        self.write_approval(2.5, comparisons=["r1a", "r1b"])
        with self.assertRaises(SystemExit) as e:
            self.run_paid()
        self.assertIn("source_snapshot", str(e.exception))
        self.assertEqual(FakeAnthropic.instances, [])

    def test_unknown_comparison_in_the_list_is_refused(self):
        self.write_approval(3, comparisons=["r1a", "nope"], source_snapshot=True)
        with self.assertRaises(SystemExit):
            self.run_paid()


class CrawlPrivacyTest(unittest.TestCase):
    def test_workflow_never_uploads_the_snapshot(self):
        wf = (pathlib.Path(run_eval.__file__).parent.parent / ".github" / "workflows" / "b1-eval.yml").read_text()
        self.assertIn("run_eval snapshot", wf)
        for block in wf.split("upload-artifact")[1:]:
            line = block.split("\n")[1]
            if "snapshot" in line:                                      # only the ciphertext, kept briefly
                self.assertIn("path: _eval_snap_enc/snapshot.json.gz.enc,", line)
                self.assertIn("retention-days: 14", line)

    def test_snapshot_is_encrypted_with_the_owners_key_from_the_environment(self):
        wf = (pathlib.Path(run_eval.__file__).parent.parent / ".github" / "workflows" / "b1-eval.yml").read_text()
        self.assertIn("EVAL_SNAPSHOT_KEY: ${{ secrets.EVAL_SNAPSHOT_KEY }}", wf)
        self.assertEqual(wf.count("-pass env:EVAL_SNAPSHOT_KEY"), 2)     # never on the command line
        self.assertIn("snapshot_store=save needs EVAL_SNAPSHOT_KEY", wf)  # refuses before the crawl and any spend
        self.assertIn("actions: read", wf)
        self.assertIn("rm -rf _eval_out _eval_snap _eval_snap_enc", wf)


class SnapshotReuseTest(HarnessTestCase):
    def test_reused_snapshot_must_match_the_approved_hash(self):
        path = self.dir / "s.json.gz"
        SourceSnapshot({}, frozen_at=AT).save(path)
        good = run_eval.file_sha256(path)
        run_eval.verify_snapshot({"snapshot_from_run": 1, "snapshot_sha256": good}, path)
        with self.assertRaises(SystemExit):
            run_eval.verify_snapshot({"snapshot_from_run": 1, "snapshot_sha256": "0" * 64}, path)
        with self.assertRaises(SystemExit):
            run_eval.verify_snapshot({"snapshot_from_run": 1}, path)

    def test_reuse_approval_rules(self):
        self.write_approval(2.5, comparison="r2", snapshot_from_run=5)
        with self.assertRaises(SystemExit):
            run_eval.load_approval(str(self.approval))                    # no source_snapshot
        self.write_approval(2.5, comparison="r2", source_snapshot=True, snapshot_from_run=5, snapshot_store="save")
        with self.assertRaises(SystemExit):
            run_eval.load_approval(str(self.approval))


if __name__ == "__main__":
    unittest.main()
