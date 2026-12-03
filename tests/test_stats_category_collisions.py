"""
The GM Assistant's stats tool reports a quarterback's own interceptions and
sacks, not the defensive zeros ESPN lists after them.

Before dynasty-core 6c4e758 the shared flattener let the last category win,
and ESPN's defensive categories come last: get_player_stats told the model a
QB with 7 interceptions and 15 sacks had 0 and none. This pins the fixed
behaviour at the tool boundary, for season totals and per-game lines.
"""
import unittest
from unittest import mock

import api
import dynasty_core.espn as espn


def _cat(name, **stats):
    return {"name": name, "stats": [{"name": k, "value": v} for k, v in stats.items()]}


SEASON = {"splits": {"categories": [
    _cat("general", gamesPlayed=11.0),
    _cat("passing", passingAttempts=362.0, completions=215.0, passingYards=2124.0,
         passingTouchdowns=12.0, interceptions=7.0, sacks=15.0),
    _cat("rushing", rushingAttempts=40.0, stuffs=6.0),
    _cat("defensive", sacks=0.0, stuffs=0.0),
    _cat("defensiveInterceptions", interceptions=0.0),
]}}
GAME = {"splits": {"categories": [
    _cat("passing", passingAttempts=40.0, interceptions=2.0, sacks=3.0),
    _cat("defensive", sacks=0.0),
    _cat("defensiveInterceptions", interceptions=0.0),
]}}
LOG = {"events": {"items": [{"played": True, "statistics": {"$ref": "game-stats"}}]}}


class QuarterbackStatsTest(unittest.TestCase):
    def setUp(self):
        meta = {"qb1": {"full_name": "Test Quarterback", "position": "QB", "team": "DEN"}}
        self.patches = [
            mock.patch.object(api, "get_all_players", return_value=meta),
            mock.patch.object(api, "_espn_athlete_id", return_value="999"),
            mock.patch.object(api, "get_season_statistics", return_value=SEASON),
            mock.patch.object(espn, "get_event_log", return_value=LOG),
            mock.patch.object(espn, "get_injury_detail", return_value=GAME),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_season_totals_keep_interceptions_thrown_and_sacks_taken(self):
        out = api._execute_chat_tool("get_player_stats", {"sleeper_id": "qb1", "games": 1})
        self.assertEqual(out["season_totals"]["interceptions"], 7.0)
        self.assertEqual(out["season_totals"]["sacks"], 15.0)
        self.assertEqual(out["season_totals"]["stuffs"], 6.0)

    def test_game_line_keeps_interceptions_thrown(self):
        out = api._execute_chat_tool("get_player_stats", {"sleeper_id": "qb1", "games": 1})
        self.assertEqual(out["recent_games"][0]["stats"]["interceptions"], 2.0)
        self.assertEqual(out["recent_games"][0]["stats"]["sacks"], 3.0)


if __name__ == "__main__":
    unittest.main()
