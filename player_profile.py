"""get_player_profile: one deterministic football profile per player, no market data.

What exists today makes the model assemble a player's football picture
itself. It has to make one lookup for value and role, one for Sleeper status
and one for about 50 raw ESPN fields. In run b1-1 it fetched a rookie QB's
stats and then described him by his 30-day market trend, the one clean number
it had. This profile puts the football evidence in one place, already shaped
to be read:

  identity       age, experience, draft year/round/overall pick (ESPN)
  role           LISTED depth-chart slot (a listing, not proof of who plays),
                 the position group with each teammate's season usage, the
                 team's QB room
  health         Sleeper status, injury, body part, practice participation
  season         totals and per-game rates by position, with the denominator
                 stated
  recent         the team's last games, one line each, INCLUDING games where
                 he barely played or didn't play, with an "involved" flag
                 under stated thresholds
  form           last-4-appearance averages next to season averages, same
                 metrics, with n
  headlines      dated items about him and material reporting about his team
                 (news.py)
  missing        every field that couldn't be filled, and why

Facts, rates and comparisons only. No labels like "improving", "elite" or
"bust": interpreting the numbers is the model's job. No FantasyCalc value,
rank or trend appears anywhere in the profile. Market data stays in the
market tools.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx
from dynasty_core import espn

import news

WINDOW_GAMES = 6
FORM_GAMES = 4
TEAMMATES_MAX = 4

# A game counts as "involved" at or above these. Every game in the window is
# shown either way; low and zero games are evidence too.
INVOLVED_RULE = {
    "QB": ("passingAttempts >= 10 or rushingAttempts >= 5",
           lambda s: s.get("passingAttempts", 0) >= 10 or s.get("rushingAttempts", 0) >= 5),
    "RB": ("rushingAttempts + receivingTargets >= 5",
           lambda s: s.get("rushingAttempts", 0) + s.get("receivingTargets", 0) >= 5),
    "WR": ("receivingTargets >= 3", lambda s: s.get("receivingTargets", 0) >= 3),
    "TE": ("receivingTargets >= 3", lambda s: s.get("receivingTargets", 0) >= 3),
}
LINE_FIELDS = {
    "QB": ["passingAttempts", "completions", "passingYards", "passingTouchdowns", "interceptions", "sacks",
           "rushingAttempts", "rushingYards", "rushingTouchdowns", "QBR"],
    "RB": ["rushingAttempts", "rushingYards", "rushingTouchdowns", "receivingTargets", "receptions",
           "receivingYards", "receivingTouchdowns"],
    "WR": ["receivingTargets", "receptions", "receivingYards", "receivingTouchdowns", "rushingAttempts",
           "rushingYards"],
    "TE": ["receivingTargets", "receptions", "receivingYards", "receivingTouchdowns"],
}
FORM_FIELDS = {
    "QB": ["passingAttempts", "passingYards", "passingTouchdowns", "interceptions", "sacks", "rushingYards"],
    "RB": ["rushingAttempts", "rushingYards", "receivingTargets", "receptions", "receivingYards"],
    "WR": ["receivingTargets", "receptions", "receivingYards"],
    "TE": ["receivingTargets", "receptions", "receivingYards"],
}
USAGE_FIELD = {"QB": "passingAttempts", "RB": "rushingAttempts", "WR": "receivingTargets", "TE": "receivingTargets"}


def _r(x, nd=2):
    return None if x is None else round(float(x), nd)


def _div(a, b, nd=2):
    return None if a is None or not b else round(a / b, nd)


def _https(url: str) -> str:
    # ESPN's $ref links are http://; some networks only allow https.
    return url.replace("http://", "https://", 1) if url else url


def _get(url: str) -> dict:
    return espn.get_injury_detail(_https(url))


def season_rates(totals: dict, pos: str) -> dict:
    """Per-game rates from ESPN season totals. Denominator: games with a
    recorded stat line (ESPN gamesPlayed), stated in the output."""
    g = totals.get("gamesPlayed")
    t = lambda k: totals.get(k)  # noqa: E731
    out = {"games_with_stats": _r(g, 0)}
    if pos == "QB":
        att, sk = t("passingAttempts"), t("sacks")
        out.update({
            "attempts_per_game": _div(att, g, 1), "completion_pct": _div((t("completions") or 0) * 100, att, 1),
            "yards_per_attempt": _div(t("passingYards"), att), "passing_yards_per_game": _div(t("passingYards"), g, 1),
            "passing_tds": _r(t("passingTouchdowns"), 0), "interceptions": _r(t("interceptions"), 0),
            "td_rate_pct": _div((t("passingTouchdowns") or 0) * 100, att, 1),
            "int_rate_pct": _div((t("interceptions") or 0) * 100, att, 1),
            "sacks": _r(sk, 0),
            "sack_rate_pct": _div((sk or 0) * 100, (att or 0) + (sk or 0), 1) if att is not None else None,
            "qbr_espn": _r(t("QBR"), 1), "rushing_yards_per_game": _div(t("rushingYards"), g, 1),
            "rushing_tds": _r(t("rushingTouchdowns"), 0),
        })
    elif pos == "RB":
        car, tg, rec = t("rushingAttempts"), t("receivingTargets"), t("receptions")
        out.update({
            "carries_per_game": _div(car, g, 1), "yards_per_carry": _div(t("rushingYards"), car),
            "targets_per_game": _div(tg, g, 1), "receptions_per_game": _div(rec, g, 1),
            "catch_rate_pct": _div((rec or 0) * 100, tg, 1),
            "scrimmage_yards_per_game": _div((t("rushingYards") or 0) + (t("receivingYards") or 0), g, 1),
            "rushing_tds": _r(t("rushingTouchdowns"), 0), "receiving_tds": _r(t("receivingTouchdowns"), 0),
        })
    elif pos in ("WR", "TE"):
        tg, rec = t("receivingTargets"), t("receptions")
        out.update({
            "targets_per_game": _div(tg, g, 1), "receptions_per_game": _div(rec, g, 1),
            "catch_rate_pct": _div((rec or 0) * 100, tg, 1), "yards_per_game": _div(t("receivingYards"), g, 1),
            "yards_per_reception": _div(t("receivingYards"), rec, 1),
            "receiving_tds": _r(t("receivingTouchdowns"), 0),
            "yards_per_route_run_espn": _r(t("yardsPerRouteRun")),
            "avg_depth_of_target_espn": _r(t("avgDepthOfTarget"), 1),
        })
    return out


def _season_totals(espn_id: str, season: int, pos: str) -> dict:
    raw = espn.get_season_statistics(espn_id, season)
    return espn.flatten_statistics(raw, pos)


def recent_games(espn_id: str, pos: str) -> list[dict]:
    """The team's last WINDOW_GAMES games for this player, oldest to newest,
    played or not, each with date, matchup and (if played) the stat line."""
    log = espn.get_event_log(espn_id)
    items = ((log.get("events") or {}).get("items") or [])[-WINDOW_GAMES:]
    involved_rule = INVOLVED_RULE.get(pos, (None, lambda s: True))[1]

    def one(item):
        g = {"played": bool(item.get("played"))}
        ev_ref = (item.get("event") or {}).get("$ref")
        if ev_ref:
            try:
                ev = _get(ev_ref)
                g["date"] = (ev.get("date") or "")[:10]
                g["game"] = ev.get("shortName") or ev.get("name")
                g["week"] = espn._week_number(ev)
            except Exception:  # noqa: BLE001
                pass
        if g["played"]:
            st_ref = (item.get("statistics") or {}).get("$ref")
            try:
                flat = espn.flatten_statistics(_get(st_ref), pos) if st_ref else {}
                g["line"] = {k: flat.get(k, 0) for k in LINE_FIELDS.get(pos, [])}
                g["involved"] = bool(involved_rule(flat))
            except Exception:  # noqa: BLE001
                g["line"], g["involved"] = None, None
        return g

    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(one, items))


def form(games: list[dict], totals: dict, pos: str) -> dict:
    played = [g for g in games if g.get("played") and g.get("line")]
    last = played[-FORM_GAMES:]
    gp = totals.get("gamesPlayed")
    out = {"last_n_appearances": len(last), "season_games_with_stats": _r(gp, 0), "per_game": {}}
    for f in FORM_FIELDS.get(pos, []):
        recent = _div(sum(g["line"].get(f, 0) for g in last), len(last), 1) if last else None
        out["per_game"][f] = {"last_n": recent, "season": _div(totals.get(f), gp, 1)}
    return out


def unique_last_name(all_players: dict, meta: dict) -> bool:
    """True when no other player currently on an NFL roster shares this last
    name, so a headline naming only the last name can't be about someone else."""
    _, last = news._name_parts(meta.get("full_name") or "")
    if not last:
        return False
    same = sum(1 for p in all_players.values()
               if p.get("team") and news._name_parts(p.get("full_name") or "")[1].lower() == last.lower())
    return same == 1


def player_profile(sleeper_id: str) -> dict:
    import api  # lazy: api imports this module for its tool dispatcher

    all_p = api.get_all_players()
    meta = all_p.get(sleeper_id)
    if not meta:
        return {"error": f"No player with id {sleeper_id!r}"}
    pos, team = meta.get("position"), meta.get("team")
    season = api._current_nfl_season()
    missing = []
    profile = {
        "player_id": sleeper_id, "name": meta.get("full_name"), "position": pos, "team": team, "season": season,
        "identity": {"age": meta.get("age"), "years_exp_sleeper": meta.get("years_exp")},
        "role": {"listed_depth_chart_order": meta.get("depth_chart_order"),
                 "note": "Listed depth chart from Sleeper: a listing, not proof of who starts or how he is used."},
        "health": {k: meta.get(k) for k in ("status", "injury_status", "injury_body_part", "injury_notes",
                                             "practice_status", "practice_description")},
    }
    espn_id = api._espn_athlete_id(sleeper_id, meta)
    if not espn_id:
        missing.append("ESPN: no athlete id from Sleeper or FantasyCalc, so no draft data, stats or game log")

    def athlete():
        return httpx.get(f"{espn.BASE_URL}/athletes/{espn_id}", timeout=15).json()

    def teammates():
        group = [t for t in api._positional_depth_chart(all_p, team, pos) if t["player_id"] != sleeper_id]
        out = []
        for t in group[:TEAMMATES_MAX]:
            row = {"name": t["name"], "listed_depth_chart_order": t["depth_chart_order"],
                   "injury_status": t["injury_status"]}
            eid = api._espn_athlete_id(t["player_id"], all_p.get(t["player_id"]))
            try:
                tot = _season_totals(eid, season, pos) if eid else {}
                g = tot.get("gamesPlayed")
                row.update({"games_with_stats": _r(g, 0), f"{USAGE_FIELD.get(pos, 'usage')}_per_game":
                            _div(tot.get(USAGE_FIELD.get(pos, "")), g, 1)})
            except Exception:  # noqa: BLE001
                row["usage"] = None
            out.append(row)
        return out

    jobs = {"teammates": teammates}
    if espn_id:
        jobs.update({"athlete": athlete, "totals": lambda: _season_totals(espn_id, season, pos),
                     "games": lambda: recent_games(espn_id, pos)})
    results = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {k: ex.submit(fn) for k, fn in jobs.items()}
        for k, fut in futs.items():
            try:
                results[k] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results[k] = None
                missing.append(f"{k}: lookup failed ({type(exc).__name__})")

    a = results.get("athlete") or {}
    draft = a.get("draft") or {}
    if draft:
        profile["identity"]["draft"] = {"year": draft.get("year"), "round": draft.get("round"),
                                        "overall_pick": draft.get("selection")}
    elif espn_id:
        missing.append("draft: ESPN has no draft record (undrafted or not on file)")
    if (a.get("experience") or {}).get("years") is not None:
        profile["identity"]["nfl_seasons_espn"] = a["experience"]["years"]
    profile["role"]["position_group"] = results.get("teammates") or []
    profile["role"]["team_qbs"] = api._team_quarterbacks(all_p, team) if pos != "QB" else []

    totals = results.get("totals") or {}
    if espn_id and not totals:
        missing.append(f"season: ESPN has no {season} stat line (likely hasn't played)")
    profile["season"] = {"per_game_denominator": "games with a recorded ESPN stat line (gamesPlayed)",
                         **season_rates(totals, pos)} if totals else None
    games = results.get("games") or []
    rule = INVOLVED_RULE.get(pos, ("any appearance", None))[0]
    profile["recent"] = {
        "window": f"his team's last {WINDOW_GAMES} games on ESPN's event log, oldest first",
        "involved_rule": rule,
        "summary": {"games_in_window": len(games), "played": sum(1 for g in games if g.get("played")),
                    "involved": sum(1 for g in games if g.get("involved")),
                    "played_not_involved": sum(1 for g in games if g.get("played") and g.get("involved") is False),
                    "did_not_play": sum(1 for g in games if not g.get("played"))},
        "games": games,
    }
    profile["form"] = form(games, totals, pos) if games and totals else None
    related = [t.get("name") for t in api._positional_depth_chart(all_p, team, pos)] + \
        [q.get("name") for q in api._team_quarterbacks(all_p, team)]
    hl = news.player_headlines(meta.get("full_name") or "", team, related_names=related,
                               last_name_alone=unique_last_name(all_p, meta))
    profile["headlines"] = hl
    profile["missing"] = missing
    profile["note"] = ("Facts and rates only, with no labels, grades or market data. Season rates divide by "
                       "games with a stat line; 'recent' shows every game in the window, including low and "
                       "zero involvement and games he didn't play.")
    return profile
