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
GAMES = {  # event ref -> (date, name, stats or None if didn't play)
    "e1": ("2026-10-11", "LV @ NE", {"passingAttempts": 8.0, "passingYards": 48.0}),
    "e2": ("2026-10-18", "LV @ KC", None),
    "e3": ("2026-10-25", "DEN @ LV", {"passingAttempts": 0.0}),
    "e4": ("2026-11-15", "SEA @ LV", {"passingAttempts": 29.0, "passingYards": 143.0, "sacks": 6.0}),
    "e5": ("2026-11-22", "LV @ DEN", {"passingAttempts": 37.0, "passingYards": 267.0, "passingTouchdowns": 3.0}),
    "e6": ("2026-11-30", "LV @ CLE", {"passingAttempts": 15.0, "passingYards": 174.0, "passingTouchdowns": 1.0}),
}
LOG = {"events": {"items": [
    {"played": GAMES[k][2] is not None, "event": {"$ref": f"http://x/{k}"},
     **({"statistics": {"$ref": f"http://x/{k}/stats"}} if GAMES[k][2] is not None else {})} for k in GAMES]}}


def detail(url):
    assert url.startswith("https://"), "ESPN $refs must be fetched over https"
    key = url.split("/")[3]
    date, name, stats = GAMES[key]
    if url.endswith("/stats"):
        return {"splits": {"categories": [_cat("passing", **stats)]}}
    return {"date": date + "T20:00Z", "shortName": name, "week": {"$ref": "x/weeks/10/"}}


META = {"13269": {"full_name": "Fernando Mendoza", "position": "QB", "team": "LV", "age": 23, "years_exp": 0,
                  "depth_chart_order": 1, "status": "Active", "injury_status": None},
        "x2": {"full_name": "Aidan O'Connell", "position": "QB", "team": "LV", "depth_chart_order": 3}}


class ProfileTest(unittest.TestCase):
    def setUp(self):
        athlete = mock.Mock()
        athlete.json.return_value = {"draft": {"year": 2026, "round": 1, "selection": 1}, "experience": {"years": 0}}
        self.patches = [
            mock.patch.object(api, "get_all_players", return_value=META),
            mock.patch.object(api, "_espn_athlete_id", side_effect=lambda sid, m=None: "999" if sid == "13269" else None),
            mock.patch.object(api, "_current_nfl_season", return_value=2026),
            mock.patch.object(espn, "get_season_statistics", return_value=QB_SEASON),
            mock.patch.object(espn, "get_event_log", return_value=LOG),
            mock.patch.object(espn, "get_injury_detail", side_effect=detail),
            mock.patch.object(pp.httpx, "get", return_value=athlete),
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

    def test_every_game_in_the_window_is_kept(self):
        r = self.p["recent"]
        self.assertEqual(len(r["games"]), 6)
        self.assertEqual(r["summary"], {"games_in_window": 6, "played": 5, "involved": 3,
                                        "played_not_involved": 2, "did_not_play": 1})
        self.assertEqual(r["involved_rule"], "passingAttempts >= 10 or rushingAttempts >= 5")
        zero = next(g for g in r["games"] if g.get("date") == "2026-10-25")
        self.assertEqual((zero["played"], zero["involved"], zero["line"]["passingAttempts"]), (True, False, 0.0))
        dnp = next(g for g in r["games"] if g.get("date") == "2026-10-18")
        self.assertEqual(dnp, {"played": False, "date": "2026-10-18", "game": "LV @ KC", "week": 10})

    def test_form_compares_last_appearances_with_season(self):
        f = self.p["form"]
        self.assertEqual(f["last_n_appearances"], 4)
        self.assertEqual(f["per_game"]["passingAttempts"], {"last_n": 20.2, "season": 22.2})

    def test_identity_role_and_health(self):
        self.assertEqual(self.p["identity"]["draft"], {"year": 2026, "round": 1, "overall_pick": 1})
        self.assertIn("a listing, not proof", self.p["role"]["note"])
        self.assertEqual(self.p["role"]["position_group"][0]["name"], "Aidan O'Connell")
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
