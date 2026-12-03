"""
The pick inventory lists only drafts that haven't happened yet.

Sleeper's traded_picks keeps entries for drafts that are already complete.
_future_seasons unioned every season found there, so during the 2026 season,
with the 2026 rookie draft finished, the inventory still reported "2026 1st"
picks as held. The assistant then offered a partner's "2026 1st" as a trade
target that no longer existed. A season whose draft is complete is now never
tradeable, and neither is any season before the league's current one. A
season's own draft counts as upcoming until Sleeper marks it complete. That
covers the offseason, when the league has rolled to the new season but its
rookie draft is still ahead.
"""
import unittest
from unittest import mock

import picks

LEAGUE = "L1"
ROSTERS = [{"roster_id": 1, "owner_id": "u1", "settings": {"wins": 4, "losses": 8, "fpts": 100}},
           {"roster_id": 2, "owner_id": "u2", "settings": {"wins": 7, "losses": 5, "fpts": 120}}]
USERS = [{"user_id": "u1", "display_name": "Me"}, {"user_id": "u2", "display_name": "Partner"}]
# The 2026 1st from roster 1 moved to roster 2 in a trade before the 2026 draft;
# the 2027 1st from roster 1 also moved to roster 2.
TRADED = [{"season": "2026", "round": 1, "roster_id": 1, "owner_id": 2},
          {"season": "2027", "round": 1, "roster_id": 1, "owner_id": 2}]


def inventory(league_season, drafts):
    with mock.patch.object(picks, "get_league_rosters", return_value=ROSTERS), \
         mock.patch.object(picks, "get_league_users", return_value=USERS), \
         mock.patch.object(picks, "get_traded_picks", return_value=TRADED), \
         mock.patch.object(picks, "get_dynasty_values", return_value=[]), \
         mock.patch.object(picks, "index_picks_by_label", return_value={}), \
         mock.patch.object(picks, "get_league_info", return_value={"season": league_season}), \
         mock.patch.object(picks, "get_league_drafts", return_value=drafts):
        return picks.build_pick_inventory(LEAGUE)


def labels(inv, owner):
    team = next(t for t in inv["teams"] if t["owner"] == owner)
    return sorted(p["label"] for p in team["picks"])


class InSeasonTest(unittest.TestCase):
    """2026 season, 2026 rookie draft complete: tradeable drafts are 2027-2029."""
    DRAFTS = [{"season": "2026", "status": "complete", "settings": {"rounds": 1}}]

    def test_completed_draft_season_is_not_listed(self):
        inv = inventory("2026", self.DRAFTS)
        self.assertEqual(inv["seasons"], ["2027", "2028", "2029"])
        self.assertNotIn("2026 1st", labels(inv, "Partner"))

    def test_upcoming_traded_pick_still_moves(self):
        inv = inventory("2026", self.DRAFTS)
        self.assertEqual(labels(inv, "Partner"), ["2027 1st", "2027 1st", "2028 1st", "2029 1st"])
        self.assertEqual(labels(inv, "Me"), ["2028 1st", "2029 1st"])

    def test_stale_trade_is_noted_not_listed(self):
        notes = " ".join(inventory("2026", self.DRAFTS)["notes"])
        self.assertIn("2026", notes)
        self.assertIn("not in the inventory", notes)


class OffseasonTest(unittest.TestCase):
    """League rolled to 2027, 2027 rookie draft not yet held: 2027 is upcoming."""

    def test_current_season_draft_counts_until_complete(self):
        drafts = [{"season": "2027", "status": "pre_draft", "settings": {"rounds": 1}},
                  {"season": "2026", "status": "complete", "settings": {"rounds": 1}}]
        inv = inventory("2027", drafts)
        self.assertIn("2027", inv["seasons"])
        self.assertNotIn("2026", inv["seasons"])
        self.assertIn("2027 1st", labels(inv, "Partner"))


class UnknownDraftStatusTest(unittest.TestCase):
    def test_drafts_unavailable_still_drops_past_seasons(self):
        with mock.patch.object(picks, "get_league_info", return_value={"season": "2026"}), \
             mock.patch.object(picks, "get_league_drafts", side_effect=RuntimeError("down")):
            seasons = picks._future_seasons(LEAGUE, [{"season": "2025"}, {"season": "2027"}])
        self.assertNotIn("2025", seasons)
        self.assertIn("2027", seasons)


if __name__ == "__main__":
    unittest.main()


class DraftCycleTest(unittest.TestCase):
    """The next rookie draft is stated outright, never left to the calendar."""

    def cycle(self, season, drafts):
        with mock.patch.object(picks, "get_league_info", return_value={"season": season}), \
             mock.patch.object(picks, "get_league_drafts", return_value=drafts):
            return picks.draft_cycle(LEAGUE)

    def test_in_season_next_draft_is_next_year(self):
        c = self.cycle("2026", [{"season": "2026", "status": "complete"}])
        self.assertEqual((c["next_rookie_draft"], c["completed_rookie_drafts"]), ("2027", ["2026"]))
        self.assertEqual(c["tradeable_draft_seasons"], ["2027", "2028", "2029"])

    def test_offseason_next_draft_is_the_current_season(self):
        c = self.cycle("2027", [{"season": "2027", "status": "pre_draft"}, {"season": "2026", "status": "complete"}])
        self.assertEqual(c["next_rookie_draft"], "2027")

    def test_inventory_and_league_info_carry_it(self):
        inv = inventory("2026", [{"season": "2026", "status": "complete", "settings": {"rounds": 1}}])
        self.assertEqual(inv["next_rookie_draft"], "2027")
        import api
        with mock.patch.object(picks, "get_league_info", return_value={"season": "2026"}), \
             mock.patch.object(picks, "get_league_drafts", return_value=[{"season": "2026", "status": "complete"}]):
            info = api._execute_chat_tool("get_league_info", {}, "")
        self.assertEqual(info["draft_cycle"]["next_rookie_draft"], "2027")
        self.assertNotIn("draft_cycle", api.league_info())      # the public /league endpoint is unchanged


class DraftCalendarContextTest(unittest.TestCase):
    """Every chat turn carries the draft calendar; unavailable is explicit."""

    def setUp(self):
        picks._reset_calendar_for_tests()

    def tearDown(self):
        picks._reset_calendar_for_tests()

    def ctx(self, now, info=None, drafts=None, fail=False):
        info_mock = mock.patch.object(picks, "get_league_info", side_effect=RuntimeError("down")) if fail else \
            mock.patch.object(picks, "get_league_info", return_value=info or {"season": "2026"})
        with info_mock, mock.patch.object(picks, "get_league_drafts",
                                          return_value=drafts or [{"season": "2026", "status": "complete"}]):
            return picks.draft_calendar_context(LEAGUE, now=now)

    def test_states_the_next_draft_outright(self):
        line = self.ctx(1_796_300_000)
        self.assertIn("the next rookie draft is the 2027 draft", line)
        self.assertIn("Completed rookie drafts: 2026", line)
        self.assertIn("as of 2026-12-0", line)

    def test_unavailable_never_guesses(self):
        line = self.ctx(1_796_300_000, fail=True)
        self.assertTrue(line.startswith("DRAFT CALENDAR: unavailable"))
        self.assertNotIn("2027", line)

    def test_stale_cache_is_dated_then_dropped(self):
        t0 = 1_796_300_000
        self.ctx(t0)
        self.assertIn("as of", self.ctx(t0 + 24 * 3600, fail=True))          # within 48h: dated cache
        self.assertIn("unavailable", self.ctx(t0 + 49 * 3600, fail=True))   # beyond: explicit unavailable

    def test_chat_puts_it_in_the_system_prompt_after_the_rules(self):
        import chat_prompt
        s = chat_prompt.build_chat_system("APP", [{"role": "user", "content": "x"}], "2026-12-03",
                                          calendar="DRAFT CALENDAR (x)")
        self.assertLess(s.index("CRITICAL RULES"), s.index("DRAFT CALENDAR (x)"))
        self.assertLess(s.index("DRAFT CALENDAR (x)"), s.index("APP"))
        import api, inspect
        self.assertIn("calendar=_draft_calendar_context()", inspect.getsource(api.chat))
