"""get_player_profile: deterministic football facts, every game kept, no market data."""
import json
import unittest
from unittest import mock

import api
import news
import player_profile as pp
from dynasty_core import espn


def _cat(name, **stats):
    return {"name": name, "stats": [{"name": k, "value": v} for k, v in stats.items()]}


QB_SEASON = {"splits": {"categories": [
    _cat("general", gamesPlayed=4.0),
    _cat("passing", passingAttempts=89.0, completions=52.0, passingYards=632.0, passingTouchdowns=4.0,
         interceptions=1.0, sacks=17.0, QBR=31.99),
    _cat("rushing", rushingAttempts=9.0, rushingYards=57.0),
    _cat("defensive", sacks=0.0), _cat("defensiveInterceptions", interceptions=0.0),
]}}
# Event id -> (date, matchup, his entry). Entry: a stat dict (played), "nostats"
# (on the game record without stats) or None (no record: not in his log).
GAMES = {
    "101": ("2026-10-11", "LV @ NE", {"passingAttempts": 8.0, "completions": 5.0, "passingYards": 48.0}),
    "102": ("2026-10-18", "LV @ KC", "nostats"),
    "103": ("2026-10-25", "DEN @ LV", {"passingAttempts": 0.0}),
    "104": ("2026-11-01", "LV @ NYJ", None),
    "105": ("2026-11-15", "SEA @ LV", {"passingAttempts": 29.0, "completions": 17.0, "passingYards": 143.0, "sacks": 6.0}),
    "106": ("2026-11-22", "LV @ DEN", {"passingAttempts": 37.0, "completions": 18.0, "passingYards": 267.0,
                                       "passingTouchdowns": 3.0, "interceptions": 1.0, "sacks": 5.0}),
    "107": ("2026-11-30", "LV @ CLE", {"passingAttempts": 15.0, "completions": 11.0, "passingYards": 174.0,
                                       "passingTouchdowns": 1.0, "sacks": 6.0}),
    "108": ("2099-01-01", "LV @ KC", None),                     # future: not in the window
}
EV = "http://sports.core.api.espn.com/v2/sports/football/leagues/nfl/events/{}?lang=en"
LOG = {"events": {"items": [
    {"played": isinstance(v[2], dict), "event": {"$ref": EV.format(k)},
     **({"statistics": {"$ref": EV.format(k) + "/stats"}} if isinstance(v[2], dict) else {})}
    for k, v in GAMES.items() if v[2] is not None]}}


def detail(url):
    assert url.startswith("https://"), "ESPN $refs must be fetched over https"
    key = url.split("/events/")[1].split("?")[0]
    date, name, stats = GAMES[key]
    if url.endswith("/stats"):
        return {"splits": {"categories": [_cat("passing", **stats)]}}
    return {"date": date + "T20:00Z", "shortName": name, "week": {"$ref": "x/weeks/10/"}}


def http_get(url, params=None, timeout=None):
    r = mock.Mock()
    if "/teams/" in url and url.endswith("/events"):
        r.json.return_value = {"items": [{"$ref": EV.format(k)} for k in GAMES]}
    else:
        r.json.return_value = {"draft": {"year": 2026, "round": 1, "selection": 1}, "experience": {"years": 0}}
    return r


META = {"13269": {"full_name": "Fernando Mendoza", "position": "QB", "team": "LV", "age": 23, "years_exp": 0,
                  "depth_chart_order": 1, "status": "Active", "injury_status": None},
        "x2": {"full_name": "Aidan O'Connell", "position": "QB", "team": "LV", "depth_chart_order": 3}}


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch.object(api, "get_all_players", return_value=META),
            mock.patch.object(api, "_espn_athlete_id", side_effect=lambda sid, m=None: "999" if sid == "13269" else None),
            mock.patch.object(api, "_current_nfl_season", return_value=2026),
            mock.patch.object(espn, "get_season_statistics", return_value=QB_SEASON),
            mock.patch.object(espn, "get_event_log", return_value=LOG),
            mock.patch.object(espn, "get_injury_detail", side_effect=detail),
            mock.patch.object(pp.httpx, "get", side_effect=http_get),
            mock.patch.object(news, "player_headlines", return_value={"available": False, "reason": "test"}),
        ]
        for p in self.patches:
            p.start()
        self.p = pp.player_profile("13269")

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_rates_with_stated_denominators(self):
        s = self.p["season"]
        self.assertEqual(s["per_game_denominator"], "games with a recorded ESPN stat line (gamesPlayed)")
        self.assertEqual(s["games_with_stats"], 4)
        self.assertEqual(s["yards_per_attempt"], 7.1)
        self.assertEqual(s["completion_pct"], 58.4)
        self.assertEqual(s["sack_rate_pct"], 16.0)          # 17 / (89 + 17)
        self.assertEqual(s["interceptions"], 1)              # passing, not the defensive zero
        self.assertEqual(s["qbr_espn"], 32.0)

    def test_window_is_the_teams_last_completed_games_with_his_status_in_each(self):
        r = self.p["recent"]
        self.assertEqual(r["window_source"], "team schedule")
        self.assertEqual([g["date"] for g in r["games"]],
                         ["2026-10-18", "2026-10-25", "2026-11-01", "2026-11-15", "2026-11-22", "2026-11-30"])
        self.assertEqual([g["status"] for g in r["games"]],
                         ["no_stats", "played", "no_record", "played", "played", "played"])
        self.assertEqual(r["summary"], {"games_in_window": 6, "played": 4, "involved": 3, "played_not_involved": 1,
                                        "no_stats": 1, "no_record": 1})
        zero = r["games"][1]
        self.assertEqual((zero["involved"], zero["line"]["passingAttempts"]), (False, 0.0))   # kept, not filtered
        self.assertIn("Not evidence about his role", r["status_meaning"]["no_record"])

    def test_form_is_dated_and_compares_efficiency_not_just_volume(self):
        f = self.p["form"]
        self.assertEqual(f["last_n_appearances"], 4)
        self.assertEqual((f["window"]["from"], f["window"]["to"]), ("2026-10-25", "2026-11-30"))
        self.assertIsInstance(f["window"]["days_since_latest_appearance"], int)
        self.assertEqual(f["per_game"]["passingAttempts"], {"last_n": 20.2, "season": 22.2})
        # Weighted by totals: 46 completions / 81 attempts; 17 sacks / (81 + 17).
        self.assertEqual(f["efficiency"]["completion_pct"]["last_n"], 56.8)
        self.assertEqual(f["efficiency"]["sack_rate_pct"]["last_n"], 17.3)
        self.assertEqual(f["efficiency"]["yards_per_attempt"], {"last_n": 7.21, "season": 7.1})
        self.assertTrue(f["samples_identical"])           # 4 appearances = his 4 games with stats
        self.assertIn("cannot establish a trajectory", f["note"])

    def test_no_stats_is_not_called_inactivity(self):
        meaning = self.p["recent"]["status_meaning"]["no_stats"]
        self.assertIn("does NOT establish", meaning)
        self.assertNotIn("(inactive or did not play)", meaning)

    def test_identity_role_and_health(self):
        self.assertEqual(self.p["identity"]["draft"], {"year": 2026, "round": 1, "overall_pick": 1})
        self.assertIn("a listing, not proof", self.p["role"]["note"])
        mate = self.p["role"]["position_group"][0]
        self.assertEqual(mate["name"], "Aidan O'Connell")
        # No ESPN id: usage is unknown, not zero.
        self.assertEqual((mate["passingAttempts_per_game"], mate["usage_status"]), (None, "unknown: no ESPN athlete id"))
        self.assertEqual(self.p["missing"], [])

    def test_no_market_data_anywhere(self):
        text = json.dumps(self.p).lower()
        for leak in ("dynasty_value", "trend", "fantasycalc", "pos_rank", "redraft_value", "market"):
            with self.subTest(leak):
                self.assertNotIn(leak, text.replace("no labels, grades or market data", ""))

    def test_missing_espn_id_is_reported_not_guessed(self):
        with mock.patch.object(api, "_espn_athlete_id", return_value=None):
            p = pp.player_profile("13269")
        self.assertIsNone(p["season"])
        self.assertTrue(any("no athlete id" in m for m in p["missing"]))


class FormSampleTest(unittest.TestCase):
    def test_distinct_samples_are_not_flagged(self):
        games = [{"status": "played", "date": f"2026-11-0{i}", "line": {"receivingTargets": 5.0}} for i in range(1, 5)]
        f = pp.form(games, {"gamesPlayed": 11.0, "receivingTargets": 37.0}, "TE", "2026-12-03")
        self.assertFalse(f["samples_identical"])
        self.assertNotIn("note", f)


class RateMathTest(unittest.TestCase):
    def test_receiver_and_back_rates(self):
        wr = pp.season_rates({"gamesPlayed": 11.0, "receivingTargets": 98.0, "receptions": 62.0,
                              "receivingYards": 847.0, "receivingTouchdowns": 6.0, "yardsPerRouteRun": 2.4}, "WR")
        self.assertEqual((wr["targets_per_game"], wr["catch_rate_pct"], wr["yards_per_route_run_espn"]),
                         (8.9, 63.3, 2.4))
        rb = pp.season_rates({"gamesPlayed": 6.0, "rushingAttempts": 24.0, "rushingYards": 87.0,
                              "receivingTargets": 28.0, "receptions": 25.0, "receivingYards": 217.0}, "RB")
        self.assertEqual((rb["catch_rate_pct"], rb["scrimmage_yards_per_game"]), (89.3, 50.7))

    def test_missing_values_stay_null(self):
        self.assertIsNone(pp.season_rates({"gamesPlayed": 3.0}, "WR")["yards_per_route_run_espn"])


class UniqueLastNameTest(unittest.TestCase):
    def test_counts_only_rostered_players(self):
        players = {"a": {"full_name": "Fernando Mendoza", "team": "LV"},
                   "b": {"full_name": "Old Mendoza", "team": None},
                   "c": {"full_name": "RJ Harvey", "team": "DEN"}, "d": {"full_name": "Marvin Harvey", "team": "SEA"}}
        self.assertTrue(pp.unique_last_name(players, players["a"]))
        self.assertFalse(pp.unique_last_name(players, players["c"]))


class ProductionToolsUnchangedTest(unittest.TestCase):
    def test_layer1_tools_are_not_offered_in_production_yet(self):
        names = {t["name"] for t in api.CHAT_TOOLS}
        self.assertNotIn("get_player_profile", names)
        self.assertNotIn("get_player_headlines", names)
        self.assertEqual({t["name"] for t in api.LAYER1_TOOLS}, {"get_player_profile", "get_player_headlines"})

    def test_profile_tool_description_points_market_questions_elsewhere(self):
        d = api.PLAYER_PROFILE_TOOL["description"]
        self.assertIn("no market values", d)
        self.assertIn("including games where he barely played or didn't play", d)


if __name__ == "__main__":
    unittest.main()
