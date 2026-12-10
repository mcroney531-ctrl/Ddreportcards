"""
The Phase A evaluation harness keeps its promises, proven without paid calls.

A fake Anthropic client stands in for the model; tools are stubbed. Checked:
  * no run without an approval file and the evaluation key;
  * the SDK client is built with max_retries=0;
  * baseline and candidate send identical model, max_tokens, tools and
    messages; only the system prompt differs, and each matches its variant;
  * tool responses are shared: a call made by one variant replays for the
    other, and each distinct call reaches the tool once;
  * the spend cap stops a variant before actual spend can exceed it, counting
    every round, and an approval above the hard cap is clamped to $3;
  * the cap can't reset mid-run (fixed budget key);
  * outputs containing anything credential-shaped are refused.
"""
import hashlib
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from anthropic.types import Message

import api
import budget
import chat_prompt
from evals import baseline_chat_prompt, run_eval

SNAP = pathlib.Path(__file__).parent / "fixtures" / "prompt_snapshots"


def _msg(content, stop, in_tok, out_tok):
    return Message.model_validate({"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5",
                                   "content": content, "stop_reason": stop, "stop_sequence": None,
                                   "usage": {"input_tokens": in_tok, "output_tokens": out_tok}})


class FakeAnthropic:
    """One tool round, then a text reply, for every turn."""
    instances = []

    def __init__(self, api_key=None, max_retries=None):
        self.api_key, self.max_retries = api_key, max_retries
        self.creates = []
        FakeAnthropic.instances.append(self)
        fake = self

        class _M:
            def count_tokens(self, **kw):
                return mock.Mock(input_tokens=1000)

            def create(self, **kw):
                fake.creates.append(kw)
                last = kw["messages"][-1]
                if isinstance(last.get("content"), list):          # tool results came back
                    return _msg([{"type": "text", "text": "reply"}], "end_turn", fake.in_tok, fake.out_tok)
                return _msg([{"type": "tool_use", "id": f"t{len(fake.creates)}", "name": "get_player_value",
                              "input": {"player_name": "Aaron Jones"}}], "tool_use", fake.in_tok, fake.out_tok)
        self.messages = _M()
        self.in_tok, self.out_tok = 1000, 50


class HarnessTestCase(unittest.TestCase):
    def setUp(self):
        FakeAnthropic.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.tool_calls = []
        self.approval = self.dir / "approval.json"
        self.write_approval(3)

    def tearDown(self):
        self.tmp.cleanup()

    def write_approval(self, cap, **extra):
        self.approval.write_text(json.dumps({"run_id": "t1", "approved_by": "test", "approved_on": "test",
                                             "cap_usd_per_variant": cap, "variants": ["baseline", "candidate"],
                                             **extra}))

    def run_paid(self, cases=None, env_key="not-a-real-key"):
        cases_path = self.dir / "cases.json"
        cases_path.write_text(json.dumps(cases or {"model": "claude-sonnet-5", "max_tokens": 16000, "cases": [
            {"id": "C1", "turns": ["Offer: I give Aaron Jones for Germie Bernard.", "I like 3rds"]},
            {"id": "C2", "branch_from": {"case": "C1", "after_turns": 1}, "turns": ["Draft a counter"]}]}))

        def stub(name, tool_input, latest=""):
            self.tool_calls.append((name, json.dumps(tool_input, sort_keys=True), latest))
            return {"stub": name}

        args = mock.Mock(approval=str(self.approval), cases=str(cases_path), out=str(self.dir / "out"),
                         frontend_baseline=str(SNAP / "baseline" / "frontend_capture.json"),
                         frontend_candidate=str(SNAP / "candidate" / "frontend_capture.json"))
        env = {"ANTHROPIC_EVAL_API_KEY": env_key} if env_key else {}
        env["GITHUB_RUN_ATTEMPT"] = getattr(self, "run_attempt", "1")
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(run_eval.anthropic, "Anthropic", FakeAnthropic), \
             mock.patch.object(api, "_execute_chat_tool", stub):
            if not env_key:
                os.environ.pop("ANTHROPIC_EVAL_API_KEY", None)
            run_eval.paid(args)
        return json.loads((self.dir / "out" / "ledger.json").read_text())


class RefusalTest(HarnessTestCase):
    def test_consumed_approval_no_run(self):
        for run_id in ("phase-a-1", "phase-a-2"):
            with self.subTest(run_id):
                self.approval.write_text(json.dumps({"run_id": run_id, "approved_by": "t", "approved_on": "t",
                                                     "cap_usd_per_variant": 3, "variants": ["baseline", "candidate"]}))
                with self.assertRaises(SystemExit):
                    self.run_paid()
        self.assertEqual(FakeAnthropic.instances, [])

    def test_used_approvals_are_recorded_as_consumed(self):
        # At most one approval may be outstanding: the one whose push starts
        # the run. It is added to consumed_runs.json once its run finishes, so
        # a second unconsumed approval means a finished run was never recorded.
        root = pathlib.Path(run_eval.__file__).parent
        consumed = json.loads((root / "consumed_runs.json").read_text())["consumed"]
        for rid in ("phase-a-1", "phase-a-2"):
            self.assertIn(rid, consumed)
        pending = [json.loads(f.read_text())["run_id"] for f in (root / "runs").glob("*.json")
                   if json.loads(f.read_text())["run_id"] not in consumed]
        self.assertLessEqual(len(pending), 1, pending)

    def test_workflow_rerun_no_run(self):
        self.run_attempt = "2"
        with self.assertRaises(SystemExit):
            self.run_paid()
        self.assertEqual(FakeAnthropic.instances, [])

    def test_workflow_spends_only_on_first_attempt_of_a_newly_added_approval(self):
        wf = (pathlib.Path(run_eval.__file__).parent.parent / ".github" / "workflows" / "phase-a-eval.yml").read_text()
        self.assertIn("github.run_attempt == 1", wf)
        self.assertIn("--diff-filter=A ", wf)
        self.assertNotIn("--diff-filter=AM", wf)

    def test_no_key_no_run(self):
        with self.assertRaises(SystemExit):
            self.run_paid(env_key="")
        self.assertEqual(FakeAnthropic.instances, [])

    def test_incomplete_approval_no_run(self):
        self.approval.write_text(json.dumps({"run_id": "x"}))
        with self.assertRaises(SystemExit):
            self.run_paid()
        self.assertEqual(FakeAnthropic.instances, [])


class SameExecutionPathTest(HarnessTestCase):
    def test_only_the_system_prompt_differs(self):
        self.run_paid()
        base, cand = FakeAnthropic.instances
        self.assertEqual((base.max_retries, cand.max_retries), (0, 0))
        self.assertEqual(len(base.creates), len(cand.creates))
        for b, c in zip(base.creates, cand.creates):
            for k in ("model", "max_tokens", "messages"):
                self.assertEqual(b[k], c[k])
            # The phase-a comparison runs both variants on the tool definitions
            # as deployed through Phase A (B1 has its own comparison).
            self.assertEqual(hashlib.sha256(json.dumps(b["tools"], sort_keys=True).encode()).hexdigest(),
                             hashlib.sha256(json.dumps(run_eval.PRE_B1_TOOLS, sort_keys=True).encode()).hexdigest())
            self.assertEqual(b["tools"], c["tools"])
            self.assertNotEqual(b["system"], c["system"])
        today = base.creates[0]["system"].split("Today's date is ")[1][:10]
        self.assertTrue(base.creates[0]["system"].startswith(baseline_chat_prompt.CHAT_SYSTEM_PROMPT.format(today=today)))
        from evals import b1_baseline_chat_prompt as phase_a_deployed
        self.assertTrue(cand.creates[0]["system"].startswith(phase_a_deployed.CHAT_SYSTEM_PROMPT.format(today=today)))

    def test_branch_cases_continue_from_the_variants_own_reply(self):
        self.run_paid()
        out = json.loads((self.dir / "out" / "transcripts.candidate.json").read_text())
        self.assertEqual(out["C2"]["history"][:2], out["C1"]["history"][:2])


class SharedEvidenceTest(HarnessTestCase):
    def test_each_distinct_tool_call_runs_once_and_replays_for_the_other_variant(self):
        # The post-run drift audit deliberately re-fetches everything; leave it out here.
        with mock.patch.object(run_eval, "audit_drift", lambda cache: {}):
            self.run_paid()
        self.assertEqual(len(self.tool_calls), len(set(self.tool_calls)))
        cand = json.loads((self.dir / "out" / "transcripts.candidate.json").read_text())
        sources = [t["source"] for turn in cand["C1"]["turns"] for t in turn["tools"]]
        self.assertTrue(sources and all(s == "replay" for s in sources))


class SpendCapTest(HarnessTestCase):
    def test_cap_stops_before_actual_spend_exceeds_it(self):
        self.write_approval(0.30)
        orig_init = FakeAnthropic.__init__

        def heavy_init(self, *a, **k):
            orig_init(self, *a, **k)
            self.in_tok, self.out_tok = 50_000, 2_000          # $0.12 per call at $2/$10
        with mock.patch.object(FakeAnthropic, "__init__", heavy_init):
            ledger = self.run_paid()
        for v in ("baseline", "candidate"):
            self.assertLessEqual(ledger[v]["usd"], 0.30)
            self.assertEqual(ledger[v]["model_calls"], 2)         # 3rd reservation (0.24 + 0.162) refused
        # The first refusal stops the whole run, with equal coverage.
        self.assertEqual(ledger["run_stopped"]["reason"], "budget")
        self.assertEqual(ledger["completed_turns"], {"baseline": 1, "candidate": 1})

    def test_approval_above_hard_cap_is_clamped(self):
        self.write_approval(50)
        ledger = self.run_paid()
        self.assertEqual(ledger["baseline"]["cap_usd"], run_eval.HARD_CAP_USD)
        self.assertEqual(run_eval.HARD_CAP_USD, 3.00)

    def test_pricing_comes_from_the_production_table(self):
        self.assertEqual(budget.price_of("claude-sonnet-5"), {"input": 2 * budget.USD, "output": 10 * budget.USD})


class FailFastTest(HarnessTestCase):
    def test_first_api_error_stops_the_whole_run(self):
        calls = {"n": 0}
        orig_init = FakeAnthropic.__init__

        def failing_init(self, *a, **k):
            orig_init(self, *a, **k)
            real = self.messages.create

            def create(**kw):
                calls["n"] += 1
                if calls["n"] > 2:   # baseline turn 1 ok (2 calls), then the account runs dry
                    raise RuntimeError("Error code: 400 - {'type': 'error', 'error': {'type': "
                                       "'invalid_request_error', 'message': 'Your credit balance is too low ROSTER'}}")
                return real(**kw)
            self.messages.create = create
        with mock.patch.object(FakeAnthropic, "__init__", failing_init):
            ledger = self.run_paid()
        self.assertEqual(calls["n"], 3)                                  # nothing sent after the first error
        self.assertEqual(ledger["run_stopped"]["reason"], "api_error")
        self.assertEqual(ledger["run_stopped"]["detail"],
                         {"status": 400, "type": "invalid_request_error", "kind": "credit_balance"})
        self.assertNotIn("ROSTER", json.dumps(ledger))
        self.assertEqual(ledger["completed_turns"], {"baseline": 1, "candidate": 0})

    def test_turns_alternate_between_variants(self):
        self.run_paid()
        base, cand = FakeAnthropic.instances
        # every turn: tool round + text round, baseline then candidate
        self.assertEqual(len(base.creates), len(cand.creates))
        ledger = json.loads((self.dir / "out" / "ledger.json").read_text())
        self.assertIsNone(ledger["run_stopped"])
        self.assertEqual(ledger["completed_turns"]["baseline"], ledger["completed_turns"]["candidate"])


class CredentialScanTest(unittest.TestCase):
    def test_key_shaped_output_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "x.json").write_text('{"k": "sk-ant-api03-abcdefghijklmnop"}')
            with self.assertRaises(SystemExit):
                run_eval.scan_for_credentials(pathlib.Path(d))
            pathlib.Path(d, "x.json").write_text('{"ok": true}')
            run_eval.scan_for_credentials(pathlib.Path(d))



class PublicArtifactSafetyTest(unittest.TestCase):
    """The repo is public: paid outputs leave the runner only sealed."""
    ROOT = pathlib.Path(__file__).resolve().parent.parent

    def _keys(self, d, names):
        import subprocess
        (d / "evals" / "keys").mkdir(parents=True)
        for n in names:
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                            "-out", str(d / f"{n}.pem")], check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", str(d / f"{n}.pem"), "-pubout",
                            "-out", str(d / "evals" / "keys" / f"{n}.pub.pem")], check=True, capture_output=True)

    def test_roundtrip_any_recipient_key_opens_it_and_plaintext_is_deleted(self):
        import shutil
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "evals").mkdir()
            for f in ("seal_results.sh", "unseal_results.sh"):
                shutil.copy(self.ROOT / "evals" / f, d / "evals" / f)
            self._keys(d, ["review", "recovery"])
            subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                            "-out", str(d / "stranger.pem")], check=True, capture_output=True)
            plain = d / "paid"
            plain.mkdir()
            (plain / "transcripts.candidate.json").write_text('{"reply": "ROSTER-SECRET-MARKER"}')
            (plain / "ledger.json").write_text('{"candidate": {"usd": 1.23}}')
            subprocess.run(["bash", str(d / "evals" / "seal_results.sh"), str(plain), str(d / "up")],
                           check=True, capture_output=True)
            self.assertFalse(plain.exists())
            self.assertEqual(sorted(p.name for p in (d / "up").iterdir()),
                             ["ledger.json", "recipients.json", "results.key.recovery.enc", "results.key.review.enc",
                              "results.tgz.enc"])
            for p in (d / "up").iterdir():
                self.assertNotIn(b"ROSTER-SECRET-MARKER", p.read_bytes())
            for n in ("review", "recovery"):
                with self.subTest(n):
                    subprocess.run(["bash", str(d / "evals" / "unseal_results.sh"), str(d / f"{n}.pem"), str(d / "up"),
                                    str(d / f"out-{n}")], check=True, capture_output=True)
                    self.assertIn("ROSTER-SECRET-MARKER", (d / f"out-{n}" / "transcripts.candidate.json").read_text())
            bad = subprocess.run(["bash", str(d / "evals" / "unseal_results.sh"), str(d / "stranger.pem"),
                                  str(d / "up"), str(d / "out-x")], capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("not a recipient", bad.stderr)

    def test_only_public_keys_are_committed_and_documented(self):
        import subprocess
        pubs = sorted((self.ROOT / "evals" / "keys").glob("*.pub.pem"))
        self.assertEqual([p.name for p in pubs], ["recovery.pub.pem", "review.pub.pem"])
        doc = (self.ROOT / "evals" / "KEYS.md").read_text()
        for p in pubs:
            self.assertIn("BEGIN PUBLIC KEY", p.read_text())
            der = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(p), "-outform", "DER"],
                                 check=True, capture_output=True).stdout
            self.assertIn(hashlib.sha256(der).hexdigest(), doc)              # fingerprint documented
        self.assertFalse((self.ROOT / "evals" / "results_pubkey.pem").exists())   # the lost key's pair is retired
        for p in self.ROOT.rglob("*"):
            if p.is_file() and ".git" not in p.parts and p.suffix in (".pem", ".key", ".txt", ".json", ".py", ".sh",
                                                                       ".yml", ".md"):
                with self.subTest(str(p.relative_to(self.ROOT))):
                    self.assertNotIn("PRIVATE " + "KEY-----", p.read_text(errors="ignore"))

    def test_workflow_uploads_only_sealed_results_and_smoke_status(self):
        wf = (self.ROOT / ".github" / "workflows" / "phase-a-eval.yml").read_text()
        uploads = [l for l in wf.splitlines() if "upload-artifact" in l or "path:" in l and "name:" in l]
        paths = [l.split("path:")[1].split(",")[0].strip() for l in wf.splitlines() if "path: _eval" in l]
        self.assertEqual(sorted(paths), ["_eval_out/smoke", "_eval_upload"])
        self.assertIn("bash evals/seal_results.sh _eval_out/paid _eval_upload", wf)
        self.assertLess(wf.index("seal_results.sh"), wf.index("name: eval-results-sealed"))
        self.assertTrue(uploads)


class EvidenceChecksTest(unittest.TestCase):
    def test_drift_audit_reports_changed_responses_by_tool_name_only(self):
        with tempfile.TemporaryDirectory() as d:
            cache = run_eval.ToolCache(pathlib.Path(d, "c.json"))
            cache.entries = {
                "a": {"name": "get_player_stats", "input": {"sleeper_id": "1"}, "latest_user_text": "x",
                      "result": {"ypc": 4.0}},
                "b": {"name": "get_roster", "input": {"owner": "o"}, "latest_user_text": "x",
                      "result": {"players": ["P1"]}},
            }
            live = {"get_player_stats": {"ypc": 4.4}, "get_roster": {"players": ["P1"]}}
            with mock.patch.object(api, "_execute_chat_tool", lambda n, i, t="": live[n]):
                out = run_eval.audit_drift(cache)
        self.assertEqual(out, {"rechecked": 2, "changed": 1, "changed_tools": ["get_player_stats"], "errors": 0})

    def test_frontend_parity_allows_only_the_approved_app_edits(self):
        cap = {v: json.loads((SNAP / v / "frontend_capture.json").read_text())
               for v in ("baseline", "production", "candidate")}
        key = "identical_except_approved_edits"
        phase_a = {"baseline": cap["baseline"], "candidate": cap["production"]}
        b1 = {"baseline": cap["production"], "candidate": cap["candidate"]}
        self.assertTrue(run_eval.frontend_parity(phase_a, run_eval.COMPARISONS["phase-a"]["app_edits"])[key])
        self.assertTrue(run_eval.frontend_parity(b1, run_eval.COMPARISONS["b1"]["app_edits"])[key])
        # Each comparison allows only its own edits.
        self.assertFalse(run_eval.frontend_parity(b1, run_eval.COMPARISONS["phase-a"]["app_edits"])[key])
        drifted = json.loads(json.dumps(cap["candidate"]))
        drifted["liveSystemPrompt"] = drifted["liveSystemPrompt"].replace("Kyle Williams", "Someone Else")
        self.assertFalse(run_eval.frontend_parity({"baseline": cap["production"], "candidate": drifted},
                                                  run_eval.COMPARISONS["b1"]["app_edits"])[key])


class LedgerIsPublicSafeTest(HarnessTestCase):
    def test_ledger_holds_numbers_and_tool_names_only(self):
        self.run_paid()
        text = (self.dir / "out" / "ledger.json").read_text()
        for leak in ("Offer: I give", "I like 3rds", "reply", "Aaron Jones", "stub"):
            with self.subTest(leak):
                self.assertNotIn(leak, text)
        ledger = json.loads(text)
        self.assertIn("drift_audit", ledger["evidence"])
        self.assertIn("frontend_parity", ledger["evidence"])

    def test_unexpected_failure_reports_type_only(self):
        with mock.patch.object(run_eval, "paid", side_effect=ValueError("ROSTER-SECRET-MARKER")), \
             mock.patch("sys.argv", ["run_eval", "paid", "--out", str(self.dir / "o")]), \
             mock.patch("sys.stderr") as err:
            (self.dir / "o").mkdir()
            self.assertEqual(run_eval.main(), 1)
        written = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("ValueError", written)
        self.assertNotIn("ROSTER-SECRET-MARKER", written)

if __name__ == "__main__":
    unittest.main()


class B1ComparisonTest(HarnessTestCase):
    """B1 compares the deployed Phase A prompt and tool definitions with B1's."""

    def test_each_variant_gets_its_own_prompt_and_tool_definitions(self):
        self.write_approval(3, comparison="b1")
        self.run_paid()
        base, cand = FakeAnthropic.instances
        self.assertEqual(base.creates[0]["tools"], run_eval.PRE_B1_TOOLS)
        self.assertEqual(cand.creates[0]["tools"], api.CHAT_TOOLS)
        self.assertNotIn("HOW TO EVALUATE", base.creates[0]["system"])
        self.assertIn("HOW TO EVALUATE", cand.creates[0]["system"])
        self.assertIn("HOW TO READ HIS MESSAGE", base.creates[0]["system"])   # deployed Phase A, not pre-A

    def test_phase_a_comparison_is_unchanged_by_b1(self):
        self.run_paid()                                    # no comparison field: phase-a
        base, cand = FakeAnthropic.instances
        self.assertNotIn("HOW TO READ HIS MESSAGE", base.creates[0]["system"])
        self.assertIn("HOW TO READ HIS MESSAGE", cand.creates[0]["system"])
        self.assertNotIn("HOW TO EVALUATE", cand.creates[0]["system"])
        self.assertEqual(cand.creates[0]["tools"], run_eval.PRE_B1_TOOLS)

    def test_unknown_comparison_refused(self):
        self.write_approval(3, comparison="nope")
        with self.assertRaises(SystemExit):
            self.run_paid()
        self.assertEqual(FakeAnthropic.instances, [])

    def test_per_turn_rounds_cost_and_latency_are_recorded(self):
        self.write_approval(3, comparison="b1")
        ledger = self.run_paid()
        self.assertEqual(ledger["comparison"], "b1")
        for v in ("baseline", "candidate"):
            turns = ledger[v]["turns"]
            self.assertEqual([(t["case"], t["turn"]) for t in turns], [("C1", 1), ("C1", 2), ("C2", 1)])
            for t in turns:
                with self.subTest(variant=v, turn=t):
                    self.assertEqual((t["status"], t["model_rounds"], t["tool_calls"]), ("ok", 2, 1))
                    self.assertFalse(t["rounds_exhausted"])
                    self.assertFalse(t["no_final_text"])
                    self.assertGreaterEqual(t["seconds"], 0)
                    self.assertGreater(t["usd"], 0)


class CaseSelectionTest(HarnessTestCase):
    def test_case_ids_narrow_the_run(self):
        self.write_approval(3, case_ids=["C1"])
        ledger = self.run_paid()
        self.assertEqual({t["case"] for t in ledger["baseline"]["turns"]}, {"C1"})

    def test_max_turns_runs_only_the_first_turns(self):
        self.write_approval(3, case_ids=["C1"], max_turns=1)
        ledger = self.run_paid()
        for v in ("baseline", "candidate"):
            self.assertEqual([(t["case"], t["turn"]) for t in ledger[v]["turns"]], [("C1", 1)])
        self.assertEqual(len(FakeAnthropic.instances[0].creates), 2)     # one turn: tool round + reply

    def test_unknown_case_id_refused(self):
        self.write_approval(3, case_ids=["C9"])
        with self.assertRaises(SystemExit):
            self.run_paid()
        self.assertEqual(FakeAnthropic.instances, [])


class HeldOutTest(HarnessTestCase):
    SECRET_TEXT = "Held-out secret trade text"

    def run_with(self, value):
        env = {run_eval.HELDOUT_ENV: value} if value is not None else {}
        with mock.patch.dict(os.environ, env, clear=False):
            if value is None:
                os.environ.pop(run_eval.HELDOUT_ENV, None)
            return self.run_paid()

    def test_included_only_from_the_environment(self):
        self.write_approval(3, include_heldout=True)
        ledger = self.run_with(json.dumps({"cases": [{"id": "H1", "turns": [self.SECRET_TEXT]}]}))
        self.assertIn("H1", {t["case"] for t in ledger["candidate"]["turns"]})
        self.assertNotIn(self.SECRET_TEXT, (self.dir / "out" / "ledger.json").read_text())

    def test_missing_held_out_refuses_before_any_call(self):
        self.write_approval(3, include_heldout=True)
        with self.assertRaises(SystemExit):
            self.run_with(None)
        self.assertEqual(FakeAnthropic.instances, [])

    def test_malformed_held_out_refuses_without_echoing_it(self):
        self.write_approval(3, include_heldout=True)
        for bad in ("not json " + self.SECRET_TEXT, json.dumps({"cases": [{"id": "C5", "turns": [self.SECRET_TEXT]}]})):
            with self.subTest(bad=bad[:12]):
                with self.assertRaises(SystemExit) as cm:
                    self.run_with(bad)
                self.assertNotIn(self.SECRET_TEXT, str(cm.exception))
        self.assertEqual(FakeAnthropic.instances, [])



class B1WorkflowTest(unittest.TestCase):
    WF = (pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "b1-eval.yml").read_text()

    def test_same_spend_guards_as_phase_a(self):
        self.assertIn("branches: [claude/b1-football-reasoning, claude/b1-layer1]", self.WF)
        self.assertIn("github.run_attempt == 1", self.WF)
        self.assertIn("--diff-filter=A ", self.WF)
        self.assertNotIn("pull_request", self.WF)

    def test_only_sealed_results_and_smoke_status_are_uploaded(self):
        # Sealed results, smoke status, and the source snapshot as ciphertext only (kept or re-kept).
        self.assertEqual(self.WF.count("actions/upload-artifact"), 4)
        self.assertEqual(self.WF.count("path: _eval_snap_enc/snapshot.json.gz.enc, retention-days: 14,"), 2)
        self.assertIn("{ name: source-snapshot-enc, path: _eval_snap_enc/snapshot.json.gz.enc, retention-days: 14,",
                      self.WF)
        self.assertIn("{ name: eval-results-sealed, path: _eval_upload,", self.WF)
        self.assertIn("{ name: smoke, path: _eval_out/smoke,", self.WF)
        self.assertIn("rm -rf _eval_out", self.WF)

    def test_held_out_secret_reaches_only_the_two_paid_steps(self):
        self.assertEqual(self.WF.count("secrets.EVAL_HELDOUT_CASES"), 2)
        checks = self.WF[self.WF.index("  checks:"):self.WF.index("  paid:")]
        self.assertNotIn("EVAL_HELDOUT_CASES", checks)

    def test_baseline_app_is_production_main(self):
        self.assertIn("GM_PRODUCTION_REF: dbbe7019e63d7c9f07e5fcee6559c5b2485a2dee", self.WF)
        paid = self.WF[self.WF.index("  paid:"):]
        self.assertIn('ref: "${{ env.GM_PRODUCTION_REF }}", path: _gm_baseline', paid)


class CaptureSpecTest(unittest.TestCase):
    def test_spec_carries_selected_and_held_out_turns_and_the_approvals_intel(self):
        with tempfile.TemporaryDirectory() as td:
            ap = pathlib.Path(td, "a.json")
            ap.write_text(json.dumps({"run_id": "s1", "approved_by": "t", "approved_on": "t", "cap_usd_per_variant": 1,
                                      "variants": ["baseline", "candidate"], "comparison": "b1",
                                      "cases_file": "evals/cases_b1.json", "case_ids": ["T1"],
                                      "intel_file": "evals/eval_intel_b1.json", "include_heldout": True}))
            out = pathlib.Path(td, "spec.json")
            held = json.dumps({"cases": [{"id": "H1", "turns": ["held-out turn"]}]})
            with mock.patch.dict(os.environ, {run_eval.HELDOUT_ENV: held}):
                run_eval.capture_spec(mock.Mock(approval=str(ap), cases=str(run_eval.HERE / "cases.json"), out=str(out)))
            spec = json.loads(out.read_text())
        t1 = json.loads((run_eval.HERE / "cases_b1.json").read_text())["cases"][0]["turns"]
        self.assertEqual(spec["messages"], t1 + ["held-out turn"])
        self.assertEqual(list(spec["intel"]), ["914199171593240576"])
        self.assertEqual(spec["intel"]["914199171593240576"]["name"], "Dale")

    def test_b1_cases_never_name_the_real_partner(self):
        text = (run_eval.HERE / "cases_b1.json").read_text() + (run_eval.HERE / "eval_intel_b1.json").read_text()
        self.assertNotIn("Cole", text)
