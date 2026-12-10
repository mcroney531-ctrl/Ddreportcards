"""news.py: dated, relevant headlines from the existing feeds, with failure isolation."""
import json
import os
import time
import unittest
from unittest import mock

import news

NOW = 1796300000.0  # 2026-12-03


def rss(*items):
    body = "".join(
        f"<item><title>{t}</title><description><![CDATA[{d}]]></description>"
        f"<pubDate>{p}</pubDate><link>https://x/{i}</link></item>"
        for i, (t, d, p) in enumerate(items))
    return f'<?xml version="1.0"?><rss><channel>{body}</channel></rss>'.encode()


def item(title, summary="", ts=NOW - 3600, source="ESPN"):
    return {"id": news._item_id(title), "title": title, "summary": summary, "link": "l", "source": source,
            "published": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ts)), "ts": ts,
            **news.classify(title, summary)}


class ParseTest(unittest.TestCase):
    def test_dates_html_and_rotowire_boilerplate_cleaned(self):
        out = news.parse_feed(rss(("RJ Harvey: Logs full practice Wednesday",
                                   "<p>Harvey (knee) practiced fully Wednesday.</p> Visit RotoWire.com for more "
                                   "analysis on this update.", "Wed, 02 Dec 2026 03:50:00 GMT")), "Rotowire")
        self.assertEqual(out[0]["summary"], "Harvey (knee) practiced fully Wednesday.")
        self.assertEqual(out[0]["published"], "2026-12-02T03:50Z")
        self.assertEqual(out[0]["source"], "Rotowire")

    def test_undated_items_skipped_and_null_summary_dropped(self):
        out = news.parse_feed(rss(("No date", "x", "not a date"), ("Dated", "null", "Wed, 02 Dec 2026 03:50:00 GMT")),
                              "ESPN")
        self.assertEqual([i["title"] for i in out], ["Dated"])
        self.assertEqual(out[0]["summary"], "")

    def test_same_story_from_two_sources_is_one_id(self):
        self.assertEqual(news._item_id("Cowboys waive Von Miller"), news._item_id("Cowboys waive Von Miller!"))


class ClassifyTest(unittest.TestCase):
    def test_opinion_vs_report(self):
        for title in ("NFL Week 13 QB Power Rankings: Why Joe Burrow reclaims No. 1 spot",
                      "Seven things Solak thinks in Week 13: Mendoza could be great",
                      "Should Seattle pivot from Sam Darnold?"):
            with self.subTest(title):
                self.assertEqual(news.classify(title, "")["kind"], "opinion")
        self.assertEqual(news.classify("RJ Harvey: Logs full practice Wednesday", "")["kind"], "report")

    def test_topics(self):
        self.assertIn("injury", news.classify("Boston: Sidelined for Wednesday's practice", "quadriceps")["topics"])
        self.assertIn("transaction", news.classify("Giants claim Miller off waivers", "")["topics"])
        self.assertIn("contract", news.classify("Watson's dead cap hit", "")["topics"])


class MatchTest(unittest.TestCase):
    def test_full_name_and_split_names(self):
        self.assertTrue(news.mentions_player("Bo Nix suffers the steepest fall", "Bo Nix"))
        self.assertTrue(news.mentions_player("Nix, Bo: limited", "Bo Nix"))
        self.assertTrue(news.mentions_player("KC Concepcion catches two TDs", "KC Concepcion Jr."))

    def test_bare_last_name_only_when_unique_and_capitalised(self):
        text = "Solak thinks Mendoza could be great"
        self.assertFalse(news.mentions_player(text, "Fernando Mendoza"))
        self.assertTrue(news.mentions_player(text, "Fernando Mendoza", last_name_alone=True))
        self.assertFalse(news.mentions_player("a nix on that", "Bo Nix", last_name_alone=True))   # too short
        self.assertFalse(news.mentions_player("mendoza line", "Fernando Mendoza", last_name_alone=True))

    def test_team_nickname(self):
        self.assertTrue(news.mentions_team("The Browns listed Boston", "CLE"))
        self.assertFalse(news.mentions_team("Cleveland weather", "CLE"))


class HeadlinesTest(unittest.TestCase):
    ITEMS = [
        item("RJ Harvey: Logs full practice Wednesday", "Harvey (knee) practiced fully."),
        item("Denzel Boston: Sidelined for Wednesday's practice", "The Browns listed Boston (quadriceps)."),
        item("Watson's expensive exit from the Browns", "Deshaun Watson's knee injury ends his season."),
        item("Cowboys' Jones commits to Schottenheimer", "backed the head coach for the rest of the season."),
        item("Broncos tribute to Cain", "defensive line coach Jamar Cain"),
        item("Worry meter for AFC contenders: Broncos have big concerns", ""),
        item("Cowboys waive pass rusher Von Miller", ""),
        item("Old Harvey note", "RJ Harvey", ts=NOW - 30 * 86400),
    ]

    def h(self, name, team, related=(), **kw):
        return news.player_headlines(name, team, now=NOW, items=self.ITEMS, related_names=related, **kw)

    def test_direct_mentions_newest_first_within_window(self):
        out = self.h("RJ Harvey", "DEN")
        self.assertEqual([i["title"] for i in out["about_player"]], ["RJ Harvey: Logs full practice Wednesday"])
        self.assertEqual(out["about_player"][0]["source"], "ESPN")
        self.assertEqual(out["window_days"], 21)

    def test_team_items_need_a_related_player_or_leadership(self):
        cle = self.h("KC Concepcion Jr.", "CLE", related=["Denzel Boston", "Jerry Jeudy", "Deshaun Watson"])
        self.assertEqual(sorted(i["title"] for i in cle["about_team"]),
                         ["Denzel Boston: Sidelined for Wednesday's practice", "Watson's expensive exit from the Browns"])
        dal = self.h("George Pickens", "DAL", related=["CeeDee Lamb", "Dak Prescott"])
        self.assertEqual([i["title"] for i in dal["about_team"]], ["Cowboys' Jones commits to Schottenheimer"])
        den = self.h("Bo Nix", "DEN", related=["Jarrett Stidham"])
        self.assertEqual(den["about_team"], [])          # a position coach's story and a ranking don't qualify

    def test_days_narrows_the_window(self):
        self.assertEqual(self.h("RJ Harvey", "DEN", days=1)["counts"]["about_player"], 1)
        self.assertEqual(news.player_headlines("RJ Harvey", "DEN", now=NOW, items=self.ITEMS, days=99)["window_days"], 21)

    def test_unavailable_without_a_store(self):
        news._set_store_for_tests(None)
        with mock.patch.dict(os.environ, {"GM_UPSTASH_REST_URL": "", "GM_UPSTASH_REST_TOKEN": ""}):
            out = news.player_headlines("RJ Harvey", "DEN", now=NOW)
        self.assertEqual(out, {"available": False, "reason": "news store not configured"})


class StoreAndCollectTest(unittest.TestCase):
    def test_memory_store_dedupes_and_prunes_to_21_days(self):
        s = news.MemoryNewsStore()
        self.assertEqual(s.add([item("A"), item("A"), item("Old", ts=NOW - 22 * 86400)], NOW), 2)
        self.assertEqual([i["title"] for i in s.recent(NOW - 21 * 86400)], ["A"])

    def test_one_broken_feed_never_stops_the_rest_or_raises(self):
        s = news.MemoryNewsStore()
        good = rss(("Bo Nix suffers the steepest fall", "", "Wed, 02 Dec 2026 13:23:00 GMT"))

        def fetch(url):
            if "bad" in url:
                raise ConnectionError("down")
            return good
        out = news.collect(s, feeds=[("Bad", "https://bad"), ("CBS", "https://good")], fetch=fetch, now=NOW)
        self.assertEqual({k: out["Bad"][k] for k in ("ok", "items", "new", "error", "consecutive_failures")},
                         {"ok": False, "items": None, "new": None, "error": "ConnectionError", "consecutive_failures": 1})
        self.assertTrue(out["CBS"]["ok"])
        self.assertEqual(len(s.items), 1)
        self.assertFalse(s.get_health()["Bad"]["ok"])

    def test_collections_never_overlap(self):
        import threading
        started, release = threading.Event(), threading.Event()

        def slow_fetch(url):
            started.set()
            release.wait(5)
            return rss()
        th = threading.Thread(target=news.collect, args=(news.MemoryNewsStore(),),
                              kwargs={"feeds": [("CBS", "https://slow")], "fetch": slow_fetch, "now": NOW})
        th.start()
        started.wait(5)
        try:
            self.assertEqual(news.collect(news.MemoryNewsStore(), feeds=[("CBS", "x")], fetch=lambda u: rss(), now=NOW),
                             {"skipped": "collection already running"})
        finally:
            release.set()
            th.join(5)
        self.assertNotIn("skipped", news.collect(news.MemoryNewsStore(), feeds=[("CBS", "x")],
                                                 fetch=lambda u: rss(), now=NOW))

    def test_collect_skips_without_a_store(self):
        news._set_store_for_tests(None)
        with mock.patch.dict(os.environ, {"NEWS_UPSTASH_REST_URL": "", "NEWS_UPSTASH_REST_TOKEN": ""}):
            self.assertEqual(news.collect(), {"skipped": "store not configured"})

    def test_collector_is_opt_in(self):
        news._set_store_for_tests(news.MemoryNewsStore())
        try:
            with mock.patch.dict(os.environ, {"GM_NEWS_COLLECTOR": ""}):
                self.assertFalse(news.collector_enabled())
            with mock.patch.dict(os.environ, {"GM_NEWS_COLLECTOR": "1"}):
                self.assertTrue(news.collector_enabled())
        finally:
            news._set_store_for_tests(None)

    def test_reader_serves_stale_cache_when_the_store_fails(self):
        class Flaky(news.MemoryNewsStore):
            fail = False

            def recent(self, since):
                if self.fail:
                    raise ConnectionError("x")
                return super().recent(since)
        s = Flaky()
        s.add([item("RJ Harvey: Logs full practice Wednesday")], NOW)
        news._set_store_for_tests(s)
        try:
            self.assertEqual(len(news._recent_items(NOW)[0]), 1)
            s.fail = True
            self.assertEqual(len(news._recent_items(NOW + news.READ_CACHE_SECONDS + 1)[0]), 1)
            news._set_store_for_tests(s)                                    # clears the cache
            items, reason = news._recent_items(NOW)
            self.assertIsNone(items)
            self.assertIn("unavailable", reason)
        finally:
            news._set_store_for_tests(None)


class CollectorSafeguardsTest(unittest.TestCase):
    """Dedicated database, new-only writes, a command budget, no overlap,
    and fetch health kept apart from publication freshness and gaps."""

    def setUp(self):
        from tests import _local_redis
        if not _local_redis.REDIS_BIN:
            self.skipTest("redis-server not installed")
        self.redis = _local_redis.LocalRedis()
        self.calls = []

        def counted(*args):
            self.calls.append(args[0])
            return self.redis(*args)
        self.s = news.RedisNewsStore(counted)

    def tearDown(self):
        self.redis.close()

    def feed(self, *titles, age_hours=1):
        def fetch(url):
            return rss(*[(t, "", time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(NOW - age_hours * 3600)))
                         for t in titles])
        return fetch

    def test_a_repeat_run_writes_only_new_items(self):
        news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed(*[f"Item {i}" for i in range(40)]), now=NOW)
        self.calls.clear()
        news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed(*[f"Item {i}" for i in range(41)]),
                     now=NOW + 1800)
        self.assertEqual(self.calls.count("SET"), 1)                        # the lock
        self.assertEqual(self.calls.count("EVAL"), 2)                       # the one new item, the release
        self.assertNotIn("ZADD", self.calls)                                # indexing is inside the atomic write
        self.assertLess(len(self.calls), 15)

    def indexed_and_stored(self):
        idx = set(self.redis("ZRANGE", f"{news.PREFIX}index", 0, -1) or [])
        keys = {k.split("item:")[1] for k in self.redis("KEYS", f"{news.PREFIX}item:*") or []}
        return idx, keys

    def test_command_budget_stops_writes_reports_it_and_never_orphans(self):
        out = news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed(*[f"I{i}" for i in range(50)]),
                           now=NOW, max_commands=20)
        self.assertEqual(out["CBS"]["store_error"], "command budget exhausted")
        self.assertTrue(out["CBS"]["ok"])                                    # the fetch itself was fine
        self.assertLessEqual(len(self.calls), 20)                            # hard ceiling, everything counted
        self.assertEqual(out[news.RUN_KEY]["bookkeeping_errors"], [])        # reserve kept health/prune/release
        self.assertIsNone(self.redis("GET", f"{news.PREFIX}lock"))
        idx, keys = self.indexed_and_stored()
        self.assertEqual(idx, keys)                                          # nothing stored without its index entry

    def test_initial_backlog_drains_across_runs_under_the_cap(self):
        titles = [f"Story {i}" for i in range(200)]
        first = news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed(*titles), now=NOW)
        n1 = first["CBS"]["new"] or len(self.indexed_and_stored()[0])
        self.assertLess(n1, 200)
        for k in range(1, 4):
            news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed(*titles), now=NOW + k * 1800)
        idx, keys = self.indexed_and_stored()
        self.assertEqual(len(idx), 200)
        self.assertEqual(idx, keys)

    def test_an_item_stored_without_its_index_entry_is_repaired(self):
        it = news.parse_feed(self.feed("Orphan")("x"), "CBS")[0]
        self.redis("SET", f"{news.PREFIX}item:{it['id']}", json.dumps(it), "EX", 3600)   # the old failure mode
        news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed("Orphan"), now=NOW)
        self.assertIn(it["id"], self.indexed_and_stored()[0])

    def test_lock_release_only_removes_this_runs_lock(self):
        self.assertTrue(self.s.begin_run(NOW, reserve=3))
        self.redis("SET", f"{news.PREFIX}lock", "someone-else", "EX", 60)   # e.g. ours expired and was retaken
        self.assertEqual(self.s.end_run(NOW), [])
        self.assertEqual(self.redis("GET", f"{news.PREFIX}lock"), "someone-else")

    def test_bookkeeping_failures_are_visible(self):
        class BadHealth(news.RedisNewsStore):
            def set_health(self, feed, record):
                raise ConnectionError("x")
        out = news.collect(BadHealth(self.redis), feeds=[("CBS", "https://c")], fetch=self.feed("A"), now=NOW)
        errs = out[news.RUN_KEY]["bookkeeping_errors"]
        self.assertTrue(any(e.startswith("health write") for e in errs))
        self.assertTrue(any(e.startswith("run record") for e in errs))

    def test_runs_never_overlap_across_processes(self):
        self.redis("SET", f"{news.PREFIX}lock", "someone-else", "EX", 60)
        out = news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed("A"), now=NOW)
        self.assertEqual(out, {"skipped": "another collection holds the store lock"})
        self.redis("DEL", f"{news.PREFIX}lock")
        self.assertIn("CBS", news.collect(self.s, feeds=[("CBS", "https://c")], fetch=self.feed("A"), now=NOW))
        self.assertIsNone(self.redis("GET", f"{news.PREFIX}lock"))           # released after the run

    def test_fetch_failures_freshness_and_gaps_are_separate(self):
        quiet = self.feed("Old story", age_hours=60)                         # reads fine, nothing new for 60h
        def broken(url):
            raise ConnectionError("down")
        feeds = [("CBS", "https://c"), ("PFT", "https://p")]
        fetch = lambda u: quiet(u) if "c" in u.split("//")[1] else broken(u)
        for k in range(3):
            out = news.collect(self.s, feeds=feeds, fetch=fetch, now=NOW + k * 1800)
        self.assertTrue(out["CBS"]["ok"])
        self.assertTrue(out["CBS"]["publication_stale"])
        self.assertFalse(out["CBS"]["persistent_failure"])
        self.assertEqual(out["PFT"]["consecutive_failures"], 3)
        self.assertTrue(out["PFT"]["persistent_failure"])
        self.assertFalse(out[news.RUN_KEY]["gap_detected"])
        late = news.collect(self.s, feeds=feeds, fetch=fetch, now=NOW + 3 * 3600 + 2 * 1800)
        self.assertTrue(late[news.RUN_KEY]["gap_detected"])
        self.assertEqual(len(self.s.get_health()[news.RUN_KEY]["recent_gaps"]), 1)


class DedicatedDatabaseTest(unittest.TestCase):
    def test_news_never_falls_back_to_the_production_database(self):
        news._set_store_for_tests(None)
        try:
            with mock.patch.dict(os.environ, {"GM_UPSTASH_REST_URL": "https://prod", "GM_UPSTASH_REST_TOKEN": "t",
                                              "NEWS_UPSTASH_REST_URL": "", "NEWS_UPSTASH_REST_TOKEN": ""}):
                self.assertIsNone(news.store())
        finally:
            news._set_store_for_tests(None)


class ScheduledJobTest(unittest.TestCase):
    ROOT = __import__("pathlib").Path(__file__).parent.parent

    def test_workflow_is_gated_isolated_and_non_overlapping(self):
        wf = (self.ROOT / ".github" / "workflows" / "news-collector.yml").read_text()
        self.assertIn("if: vars.NEWS_COLLECTOR_ENABLED == 'true'", wf)
        self.assertIn("group: news-collector", wf)
        self.assertIn("cancel-in-progress: false", wf)
        self.assertIn("secrets.NEWS_UPSTASH_REST_URL", wf)
        for forbidden in ("ANTHROPIC", "GM_UPSTASH", "GM_CHAT_SECRET", "upload-artifact"):
            self.assertNotIn(forbidden, wf)
        self.assertIn('pip install "httpx==0.28.1"', wf)                    # no model SDK installed

    def test_script_makes_no_model_calls(self):
        src = (self.ROOT / "scripts" / "collect_news.py").read_text()
        imports = [l for l in src.splitlines() if l.startswith(("import ", "from "))]
        self.assertEqual(sorted(imports), ["from __future__ import annotations", "import json", "import news  # noqa: E402",
                                           "import os", "import sys"])
        for forbidden in ("anthropic", "run_chat_loop"):
            self.assertNotIn(forbidden, src)
        self.assertNotIn("anthropic", (self.ROOT / "news.py").read_text())

    def test_script_exit_codes(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("collect_news", self.ROOT / "scripts" / "collect_news.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env = {"NEWS_UPSTASH_REST_URL": "https://x", "NEWS_UPSTASH_REST_TOKEN": "t"}
        with mock.patch.dict(os.environ, {"NEWS_UPSTASH_REST_URL": ""}), mock.patch("builtins.print"):
            self.assertEqual(mod.main(), 2)
        ok = {"CBS": {"ok": True, "persistent_failure": False}, news.RUN_KEY: {"gap_detected": True}}
        bad = {"CBS": {"ok": False, "persistent_failure": True}, news.RUN_KEY: {}}
        books = {"CBS": {"ok": True}, news.RUN_KEY: {"bookkeeping_errors": ["lock release: ConnectError"]}}
        with mock.patch.dict(os.environ, env), mock.patch("builtins.print"):
            with mock.patch.object(news, "collect", return_value=ok):
                self.assertEqual(mod.main(), 0)                              # a gap is a warning
            with mock.patch.object(news, "collect", return_value=bad):
                self.assertEqual(mod.main(), 1)                              # persistent failure fails the job
            with mock.patch.object(news, "collect", return_value=books):
                self.assertEqual(mod.main(), 1)                              # so does a bookkeeping failure
            with mock.patch.object(news, "collect", return_value={"skipped": "store unavailable (ConnectError)"}):
                self.assertEqual(mod.main(), 1)


class RedisStoreTest(unittest.TestCase):
    def setUp(self):
        from tests import _local_redis
        if not _local_redis.REDIS_BIN:
            self.skipTest("redis-server not installed")
        self.redis = _local_redis.LocalRedis()
        self.s = news.RedisNewsStore(self.redis)

    def tearDown(self):
        self.redis.close()

    def test_add_is_idempotent_prunes_and_reads_back(self):
        self.assertEqual(self.s.add([item("A"), item("Old", ts=NOW - 22 * 86400)], NOW), 1)   # too old: skipped
        self.assertEqual(self.s.add([item("A")], NOW), 0)
        self.assertEqual([i["title"] for i in self.s.recent(NOW - 21 * 86400)], ["A"])
        self.s.set_health("ESPN", {"ok": True})
        self.assertEqual(self.s.get_health(), {"ESPN": {"ok": True}})

    def test_keys_stay_in_the_news_namespace(self):
        self.s.add([item("A")], NOW)
        keys = self.redis("KEYS", "*")
        self.assertTrue(keys and all(k.startswith("gm:news:v1:") for k in keys))


if __name__ == "__main__":
    unittest.main()
