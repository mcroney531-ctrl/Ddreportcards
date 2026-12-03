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
  recent         his TEAM's last completed games from ESPN's team schedule,
                 one line each, with his status in each: played (stat line,
                 "involved" flag under stated thresholds), on the game record
                 with no stats, or no record at all (injured reserve,
                 inactive, not yet with the team). His own ESPN event log
                 stops when he stops playing, so a player on IR for six
                 weeks would otherwise show six-week-old games as recent.
  form           his last 4 appearances (dated, with days since the latest)
                 against the season: volume per game AND efficiency
                 (QB: YPA, completion %, sack rate; RB: YPC, catch rate;
                 WR/TE: catch rate, yards per target), totals-weighted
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

import re
from datetime import datetime, timezone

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
# The R1a experiment switches headlines off to isolate the profile's evidence
# shaping from news access (R1b). Production keeps them on.
INCLUDE_HEADLINES = True
USAGE_FIELD = {"QB": "passingAttempts", "RB": "rushingAttempts", "WR": "receivingTargets", "TE": "receivingTargets"}


def now_utc() -> datetime:
    """The clock. The evaluation harness pins it to a source snapshot's time."""
    return datetime.now(timezone.utc)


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


def _event_id(ref: str) -> str | None:
    m = re.search(r"/events/(\d+)", ref or "")
    return m.group(1) if m else None


def team_completed_games(team: str, season: int, now_iso: str) -> list[dict]:
    """His team's regular-season games that kicked off before now, oldest
    first: [{"event_id", "date", "game", "week"}]."""
    tid = espn.team_espn_id(team) if team else None
    if not tid:
        return []
    r = httpx.get(f"{espn.BASE_URL}/seasons/{season}/types/2/teams/{tid}/events", params={"limit": 50}, timeout=15)
    r.raise_for_status()
    refs = [i["$ref"] for i in r.json().get("items", [])]

    def one(ref):
        ev = _get(ref)
        return {"event_id": _event_id(ref) or str(ev.get("id")), "date": (ev.get("date") or "")[:10],
                "kickoff": ev.get("date") or "", "game": ev.get("shortName") or ev.get("name"),
                "week": espn._week_number(ev)}

    with ThreadPoolExecutor(max_workers=8) as ex:
        games = list(ex.map(one, refs))
    return sorted((g for g in games if g["kickoff"] and g["kickoff"] < now_iso), key=lambda g: g["kickoff"])


def recent_games(espn_id: str, pos: str, team: str | None, season: int, now_iso: str) -> list[dict]:
    """His team's last WINDOW_GAMES completed games, oldest first, with his
    status in each, taken from his ESPN event log:
      played       a stat line exists (plus the involved flag)
      no_stats     he's on the game record but recorded no statistics (that
                 is not proof he was inactive: snaps aren't visible)
      no_record    the game isn't in his log at all: injured reserve,
                   inactive, or not with this team yet
    Falls back to his own log's last entries, and says so, if the team
    schedule can't be read."""
    log = espn.get_event_log(espn_id)
    entries = {_event_id((i.get("event") or {}).get("$ref", "")): i
               for i in ((log.get("events") or {}).get("items") or [])}
    involved_rule = INVOLVED_RULE.get(pos, (None, lambda s: True))[1]
    try:
        window = team_completed_games(team, season, now_iso)[-WINDOW_GAMES:]
        source = "team schedule"
    except Exception:  # noqa: BLE001
        window, source = [], None
    if not window:
        source = "his own ESPN event log (team schedule unavailable)"
        window = [{"event_id": eid, "date": None, "game": None, "week": None}
                  for eid in list(entries)[-WINDOW_GAMES:]]

    def one(g):
        out = {k: g.get(k) for k in ("date", "game", "week")}
        item = entries.get(g["event_id"])
        if item is None:
            out["status"] = "no_record"
            return out
        if out["date"] is None and (item.get("event") or {}).get("$ref"):
            try:
                ev = _get(item["event"]["$ref"])
                out.update(date=(ev.get("date") or "")[:10], game=ev.get("shortName") or ev.get("name"),
                           week=espn._week_number(ev))
            except Exception:  # noqa: BLE001
                pass
        if not item.get("played"):
            out["status"] = "no_stats"
            return out
        out["status"] = "played"
        st_ref = (item.get("statistics") or {}).get("$ref")
        try:
            flat = espn.flatten_statistics(_get(st_ref), pos) if st_ref else {}
            out["line"] = {k: flat.get(k, 0) for k in LINE_FIELDS.get(pos, [])}
            out["involved"] = bool(involved_rule(flat))
        except Exception:  # noqa: BLE001
            out["line"], out["involved"] = None, None
        return out

    with ThreadPoolExecutor(max_workers=8) as ex:
        games = list(ex.map(one, window))
    return [dict(g, window_source=source) if i == 0 else g for i, g in enumerate(games)]


def _efficiency(t: dict, pos: str) -> dict:
    """Totals-weighted efficiency from summed counts (so one 2-attempt game
    can't dominate). The same function serves the last-N sum and the season."""
    g = lambda k: t.get(k) or 0  # noqa: E731
    if pos == "QB":
        att, sk = g("passingAttempts"), g("sacks")
        return {"yards_per_attempt": _div(g("passingYards"), att), "completion_pct": _div(g("completions") * 100, att, 1),
                "sack_rate_pct": _div(sk * 100, att + sk, 1), "td_rate_pct": _div(g("passingTouchdowns") * 100, att, 1),
                "int_rate_pct": _div(g("interceptions") * 100, att, 1)}
    if pos == "RB":
        return {"yards_per_carry": _div(g("rushingYards"), g("rushingAttempts")),
                "catch_rate_pct": _div(g("receptions") * 100, g("receivingTargets"), 1),
                "yards_per_target": _div(g("receivingYards"), g("receivingTargets"))}
    if pos in ("WR", "TE"):
        return {"catch_rate_pct": _div(g("receptions") * 100, g("receivingTargets"), 1),
                "yards_per_target": _div(g("receivingYards"), g("receivingTargets")),
                "yards_per_reception": _div(g("receivingYards"), g("receptions"), 1)}
    return {}


def last_appearances(espn_id: str, pos: str) -> list[dict]:
    """His last FORM_GAMES games WITH a stat line, from his own event log,
    wherever they fall in the calendar, so form exists even for a player
    back from injury (the dates say how stale it is)."""
    log = espn.get_event_log(espn_id)
    played = [i for i in ((log.get("events") or {}).get("items") or []) if i.get("played")][-FORM_GAMES:]

    def one(item):
        out = {"status": "played"}
        try:
            ev = _get(item["event"]["$ref"])
            out.update(date=(ev.get("date") or "")[:10], game=ev.get("shortName"))
        except Exception:  # noqa: BLE001
            out["date"] = None
        try:
            flat = espn.flatten_statistics(_get(item["statistics"]["$ref"]), pos)
            out["line"] = {k: flat.get(k, 0) for k in LINE_FIELDS.get(pos, [])}
        except Exception:  # noqa: BLE001
            out["line"] = None
        return out

    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(one, played))


def form(games: list[dict], totals: dict, pos: str, today: str) -> dict:
    """Last FORM_GAMES appearances against the season, for volume and for
    efficiency, with the dates they span: for a player back from injury his
    'recent' appearances may be weeks old."""
    from datetime import date
    played = [g for g in games if g.get("status") == "played" and g.get("line")]
    last = played[-FORM_GAMES:]
    gp = totals.get("gamesPlayed")
    out = {"last_n_appearances": len(last), "season_games_with_stats": _r(gp, 0),
           "window": None, "per_game": {}, "efficiency": {}}
    if last:
        first_d, last_d = last[0].get("date"), last[-1].get("date")
        days = None
        try:
            days = (date.fromisoformat(today) - date.fromisoformat(last_d)).days
        except Exception:  # noqa: BLE001
            pass
        out["window"] = {"from": first_d, "to": last_d, "days_since_latest_appearance": days}
    summed = {}
    for g in last:
        for k, v in g["line"].items():
            summed[k] = summed.get(k, 0) + (v or 0)
    for f in FORM_FIELDS.get(pos, []):
        out["per_game"][f] = {"last_n": _div(summed.get(f), len(last), 1) if last else None,
                              "season": _div(totals.get(f), gp, 1)}
    recent_eff, season_eff = _efficiency(summed, pos) if last else {}, _efficiency(totals, pos)
    for k in season_eff:
        out["efficiency"][k] = {"last_n": recent_eff.get(k) if last else None, "season": season_eff[k]}
    # When the recent appearances ARE the whole season (a rookie with four
    # games, say), the two columns are the same sample and can't show a trend.
    identical = bool(last) and gp is not None and len(last) >= gp
    out["samples_identical"] = identical
    if identical:
        out["note"] = (f"The last {len(last)} appearances are all of his {int(gp)} games with stats this season: "
                       "recent and season figures are the same sample and cannot establish a trajectory.")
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
            field = f"{USAGE_FIELD.get(pos, 'usage')}_per_game"
            if not eid:
                row.update({field: None, "usage_status": "unknown: no ESPN athlete id"})
            else:
                try:
                    tot = _season_totals(eid, season, pos)
                    g = tot.get("gamesPlayed")
                    if not g:
                        row.update({field: None, "usage_status": "no stat line this season"})
                    else:
                        row.update({"games_with_stats": _r(g, 0), field: _div(tot.get(USAGE_FIELD.get(pos, ""), 0), g, 1),
                                    "usage_status": "measured"})
                except Exception as exc:  # noqa: BLE001
                    row.update({field: None, "usage_status": f"unknown: lookup failed ({type(exc).__name__})"})
            out.append(row)
        return out

    jobs = {"teammates": teammates}
    if espn_id:
        now_iso = now_utc().strftime("%Y-%m-%dT%H:%MZ")
        jobs.update({"athlete": athlete, "totals": lambda: _season_totals(espn_id, season, pos),
                     "games": lambda: recent_games(espn_id, pos, team, season, now_iso),
                     "form_games": lambda: last_appearances(espn_id, pos)})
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
    games_for_form = results.get("form_games") or []
    rule = INVOLVED_RULE.get(pos, ("any appearance", None))[0]
    source = games[0].pop("window_source", None) if games else None
    profile["recent"] = {
        "window": f"his team's last {WINDOW_GAMES} completed regular-season games, oldest first",
        "window_source": source,
        "involved_rule": rule,
        "status_meaning": {"played": "a stat line exists for him in that game",
                           "no_stats": "on the game record with no recorded statistics. This does NOT establish "
                                       "that he was inactive or didn't play: a player can take snaps without "
                                       "recording a statistic. Snap participation isn't available.",
                           "no_record": "not in his game log at all: injured reserve, inactive, or not yet "
                                        "with this team. Not evidence about his role."},
        "summary": {"games_in_window": len(games),
                    "played": sum(1 for g in games if g.get("status") == "played"),
                    "involved": sum(1 for g in games if g.get("involved")),
                    "played_not_involved": sum(1 for g in games if g.get("status") == "played" and g.get("involved") is False),
                    "no_stats": sum(1 for g in games if g.get("status") == "no_stats"),
                    "no_record": sum(1 for g in games if g.get("status") == "no_record")},
        "games": games,
    }
    today = now_utc().strftime("%Y-%m-%d")
    profile["form"] = form(games_for_form, totals, pos, today) if games_for_form and totals else None
    related = [t.get("name") for t in api._positional_depth_chart(all_p, team, pos)] + \
        [q.get("name") for q in api._team_quarterbacks(all_p, team)]
    if INCLUDE_HEADLINES:
        profile["headlines"] = news.player_headlines(meta.get("full_name") or "", team, related_names=related,
                                                     last_name_alone=unique_last_name(all_p, meta))
    profile["missing"] = missing
    profile["note"] = ("Facts and rates only, with no labels, grades or market data. Season rates divide by "
                       "games with a stat line; 'recent' shows every game in the window, including low and "
                       "zero involvement and games he didn't play.")
    return profile
