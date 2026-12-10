"""Dated NFL headlines for the GM Assistant, from the same public feeds the app reads.

Today headlines reach the model only through the app: a fenced block of up to
5 items about the user's roster plus up to 8 about players named in his
message, from feeds that cover about 2-3 days. The assistant can't ask for
news about a player. This module collects those feeds into a 21-day store and
answers "what's been reported about this player, and about his team".

Deterministic by design. Matching and classification are fixed rules. There
are no model calls and no summaries beyond what the feed itself says. Every
item keeps its date, source and link, and whether it reads as reporting or
as opinion.

Failure isolation. News is optional evidence:
  * the collector never raises; a broken feed is recorded in feed health and
    the others carry on;
  * readers get {"available": False, "reason": ...} when the store can't be
    read, and chat carries on without headlines;
  * collection runs only when GM_NEWS_COLLECTOR is "1" and the Upstash store is
    configured, so a deploy doesn't start it by surprise.

Storage (Upstash, a key space separate from budget and intel):
  gm:news:v1:index         zset, member = item id, score = published epoch
  gm:news:v1:item:<id>     JSON, expires after RETENTION_DAYS + 1 day
  gm:news:v1:health        hash, one JSON field per feed
Each collection writes new items with SET NX (idempotent, so overlapping
collectors are harmless) and prunes the index to RETENTION_DAYS.
"""
from __future__ import annotations

import email.utils
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import httpx

log = logging.getLogger("gm.news")

RETENTION_DAYS = 21
COLLECT_INTERVAL_SECONDS = 30 * 60
# Hard ceiling on store commands per collection, everything counted:
#   lock acquire (1) + known-ids read (1) + previous-health read (1)
#   + one atomic write-and-index per new item (1 each)
#   + one health write per feed + the run record (1) + index prune (1)
#   + ownership-checked lock release (1).
# Bookkeeping is reserved up front, so item writes stop early enough that
# the health records, prune and release always fit under the ceiling.
MAX_COMMANDS_PER_RUN = 150
LOCK_SECONDS = 5 * 60
# A feed that fails this many runs in a row is a persistent failure.
PERSISTENT_FAILURES = 3
# Publication freshness is separate from fetch health: a feed can be read
# fine and simply have published nothing new. Informational only.
STALE_PUBLICATION_HOURS = 48
# A gap between runs longer than this is recorded as a missed collection.
GAP_SECONDS = 2 * COLLECT_INTERVAL_SECONDS + 10 * 60
RUN_KEY = "_run"
READ_CACHE_SECONDS = 10 * 60
FETCH_TIMEOUT_SECONDS = 10.0
SUMMARY_MAX = 400
PREFIX = "gm:news:v1:"

# The app's feeds, minus PFF (its feed URL returns 404). PFT moved to
# nbcsports.com; the old URL only redirects there.
FEEDS = [
    ("Rotowire", "https://www.rotowire.com/rss/news.php?sport=NFL"),
    ("Rotowire", "https://www.rotowire.com/rss/news.php?sport=NFL&type=transactions"),
    ("ESPN", "https://www.espn.com/espn/rss/nfl/news"),
    ("PFT", "https://www.nbcsports.com/profootballtalk.rss"),
    ("CBS", "https://www.cbssports.com/rss/headlines/nfl/"),
]

# ── classification ──────────────────────────────────────────────────────────
TOPIC_RULES = {
    "injury": r"\b(injur\w*|ir\b|injured reserve|knee|ankle|hamstring|quad\w*|concussion|shoulder|groin|"
              r"foot|calf|surgery|season-ending|questionable|doubtful|ruled out|practic\w*|"
              r"non-participant|limited|activated|return(s|ed|ing)? from)",
    "role": r"\b(depth chart|starter|starting|start(s|ed)? at|named (the )?(starter|qb1)|benched|bench(ed)?|"
            r"backup|demoted|promoted|workload|snaps?|role|qb1|rb1|wr1|te1|lead back|committee)\b",
    "transaction": r"\b(sign(s|ed|ing)?|waive[ds]?|released?|claim(s|ed)?|trade[ds]?|traded|acquir\w+|"
                   r"placed on|activated|elevated|practice squad|cut)\b",
    "contract": r"\b(contract|extension|free agen\w+|franchise tag|tagged|cap hit|dead cap|restructur\w+|"
                r"holdout|option)\b",
    "coaching": r"\b(coach\w*|coordinator|play-?call\w*|fired|hired|staff|schottenheimer|mcdaniels)\b",
    "performance": r"\b(yards|touchdowns?|tds?|catches|receptions|completions?|interceptions?|sacks?|"
                   r"rushed for|threw for|passer rating|career-high|season-high|stat line)\b",
}
# Titles that read as columns, rankings or predictions rather than reporting.
OPINION_RULE = (r"\b(power rankings?|rankings?|predictions?|picks|best bets|betting|odds|buzz|thinks|"
                r"takeaways|overreactions?|mailbag|worry meter|mock draft|grades?|hot seat|winners and losers|"
                r"what to make of|things we learned|should|could|projections?)\b")


def classify(title: str, summary: str) -> dict:
    text = f"{title} {summary}".lower()
    topics = sorted(t for t, rx in TOPIC_RULES.items() if re.search(rx, text))
    opinion = bool(re.search(OPINION_RULE, title.lower())) or title.strip().endswith("?")
    return {"kind": "opinion" if opinion else "report", "topics": topics}


# ── matching ────────────────────────────────────────────────────────────────
_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\.?$", re.I)

TEAM_NAMES = {
    "ARI": "Cardinals", "ATL": "Falcons", "BAL": "Ravens", "BUF": "Bills", "CAR": "Panthers",
    "CHI": "Bears", "CIN": "Bengals", "CLE": "Browns", "DAL": "Cowboys", "DEN": "Broncos",
    "DET": "Lions", "GB": "Packers", "HOU": "Texans", "IND": "Colts", "JAX": "Jaguars",
    "KC": "Chiefs", "LAC": "Chargers", "LAR": "Rams", "LV": "Raiders", "MIA": "Dolphins",
    "MIN": "Vikings", "NE": "Patriots", "NO": "Saints", "NYG": "Giants", "NYJ": "Jets",
    "PHI": "Eagles", "PIT": "Steelers", "SEA": "Seahawks", "SF": "49ers", "TB": "Buccaneers",
    "TEN": "Titans", "WAS": "Commanders",
}


def _name_parts(full_name: str) -> tuple[str, str]:
    name = _SUFFIX.sub("", (full_name or "").strip()).strip().rstrip(",")
    parts = name.split()
    if len(parts) < 2:
        return "", name
    return parts[0], " ".join(parts[1:])


def mentions_player(text: str, full_name: str, last_name_alone: bool = False) -> bool:
    """The app's rule (newsItemMatchesPlayer), server-side: the full name as a
    phrase, or first and last name each as a whole word in the same item.
    A bare last name counts only when the caller has established it's unique
    among current NFL players (last_name_alone), and then only capitalised,
    as a whole word, at least 4 letters. Otherwise any 'Mitchell' or 'Allen'
    would match."""
    first, last = _name_parts(full_name)
    if not last:
        return False
    esc = re.escape
    if re.search(rf"\b{esc(first)}\s+{esc(last)}\b", text, re.I):
        return True
    if bool(first) and re.search(rf"\b{esc(first)}\b", text, re.I) and re.search(rf"\b{esc(last)}\b", text, re.I):
        return True
    return last_name_alone and len(last) >= 4 and bool(re.search(rf"\b{esc(last)}\b", text))


def mentions_team(text: str, team: str) -> bool:
    nick = TEAM_NAMES.get((team or "").upper())
    return bool(nick) and bool(re.search(rf"\b{re.escape(nick)}\b", text))


# ── parsing ─────────────────────────────────────────────────────────────────
def _clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"Visit RotoWire\.com for more analysis on this update\.?", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _item_id(title: str) -> str:
    # Dedupe across sources on the normalised title: the same story syndicated
    # twice is one item.
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return hashlib.sha1(norm.encode()).hexdigest()[:16]


def parse_feed(xml_bytes: bytes, source: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    out = []
    for it in root.iter("item"):
        title = _clean(it.findtext("title") or "")
        if not title:
            continue
        summary = _clean(it.findtext("description") or "")
        if summary.lower() == "null":
            summary = ""
        try:
            published = email.utils.parsedate_to_datetime((it.findtext("pubDate") or "").strip())
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            ts = published.timestamp()
        except Exception:  # noqa: BLE001 — an undated item can't be placed in time
            continue
        out.append({
            "id": _item_id(title), "title": title, "summary": summary[:SUMMARY_MAX],
            "link": (it.findtext("link") or "").strip(), "source": source,
            "published": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "ts": ts,
            **classify(title, summary),
        })
    return out


def fetch_feed(url: str) -> bytes:
    r = httpx.get(url, timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=True,
                  headers={"User-Agent": "Mozilla/5.0 (GM Command news collector)"})
    r.raise_for_status()
    return r.content


# ── storage ─────────────────────────────────────────────────────────────────
class MemoryNewsStore:
    """For tests and for the evaluation harness's recorded runs."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.health: dict[str, dict] = {}

    def add(self, items: list[dict], now: float) -> int:
        new = 0
        for i in items:
            if i["id"] not in self.items:
                self.items[i["id"]] = i
                new += 1
        cutoff = now - RETENTION_DAYS * 86400
        self.items = {k: v for k, v in self.items.items() if v["ts"] >= cutoff}
        return new

    def recent(self, since: float) -> list[dict]:
        return sorted((i for i in self.items.values() if i["ts"] >= since), key=lambda i: -i["ts"])

    def set_health(self, feed: str, record: dict) -> None:
        self.health[feed] = record

    def get_health(self) -> dict:
        return dict(self.health)

    # Same lifecycle as RedisNewsStore; nothing to lock or budget in memory.
    def begin_run(self, now: float, max_commands: int = MAX_COMMANDS_PER_RUN, reserve: int = 0) -> bool:
        return True

    def end_run(self, now: float) -> list[str]:
        return []

    def commands_used(self) -> int:
        return 0


class CommandBudgetExceeded(Exception):
    pass


# One atomic step per item: write it if absent, and index it either way. A
# run interrupted after the write can't leave an item unindexed, and an item
# an older version wrote without its index entry is repaired the next time
# it's seen in a feed.
_WRITE_AND_INDEX = (
    "local new = redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) "
    "redis.call('ZADD', KEYS[2], 'NX', ARGV[3], ARGV[4]) "
    "if new then return 1 else return 0 end")
# Release the lock only if this run still owns it, atomically.
_RELEASE_LOCK = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end")


class RedisNewsStore:
    """Upstash (or any Redis) through a cmd(*args) callable, like IntelStore."""

    def __init__(self, cmd) -> None:
        self._raw = cmd
        self._used = 0
        self._limit = None
        self._item_limit = None
        self._known = None
        self._lock_token = None

    def cmd(self, *args):
        if self._limit is not None and self._used >= self._limit:
            raise CommandBudgetExceeded(f"{self._limit} commands")
        self._used += 1
        return self._raw(*args)

    def commands_used(self) -> int:
        return self._used

    # A collection is begin_run / add per feed / end_run. begin_run takes a
    # store-wide lock (so a scheduled job and anything else can't overlap),
    # starts the command budget, and reads the known item ids once, so add()
    # writes only items the store doesn't already have.
    def begin_run(self, now: float, max_commands: int = MAX_COMMANDS_PER_RUN, reserve: int = 0) -> bool:
        """reserve: commands kept back for this run's bookkeeping (health
        writes, run record, prune, release)."""
        self._used, self._limit = 0, max_commands
        self._item_limit = max(0, max_commands - reserve)
        token = hashlib.sha1(f"{now}-{os.getpid()}-{threading.get_ident()}".encode()).hexdigest()[:16]
        if not self.cmd("SET", f"{PREFIX}lock", token, "NX", "EX", LOCK_SECONDS):
            return False
        self._lock_token = token
        cutoff = now - RETENTION_DAYS * 86400
        self._known = set(self.cmd("ZRANGEBYSCORE", f"{PREFIX}index", cutoff, "+inf") or [])
        return True

    def end_run(self, now: float) -> list[str]:
        """Prune and release. Returns the bookkeeping steps that failed, so
        the caller can surface them instead of losing them."""
        errors = []
        try:
            self.cmd("ZREMRANGEBYSCORE", f"{PREFIX}index", "-inf", now - RETENTION_DAYS * 86400)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"prune: {type(exc).__name__}")
        if self._lock_token:
            try:
                self.cmd("EVAL", _RELEASE_LOCK, 1, f"{PREFIX}lock", self._lock_token)
            except Exception as exc:  # noqa: BLE001 - it still expires after LOCK_SECONDS
                errors.append(f"lock release: {type(exc).__name__}")
        self._lock_token, self._known, self._limit, self._item_limit = None, None, None, None
        return errors

    def add(self, items: list[dict], now: float) -> int:
        new = 0
        ttl = (RETENTION_DAYS + 1) * 86400
        cutoff = now - RETENTION_DAYS * 86400
        seen = set()
        for i in items:
            if i["ts"] < cutoff or i["id"] in seen or (self._known is not None and i["id"] in self._known):
                continue
            seen.add(i["id"])
            if self._item_limit is not None and self._used >= self._item_limit:
                # Out of item budget: stop cleanly. Unwritten items aren't
                # marked known, so the next run (whose known set comes from
                # the index) writes them.
                raise CommandBudgetExceeded(f"{self._item_limit} item commands")
            if self.cmd("EVAL", _WRITE_AND_INDEX, 2, f"{PREFIX}item:{i['id']}", f"{PREFIX}index",
                        json.dumps(i), ttl, i["ts"], i["id"]):
                new += 1
            if self._known is not None:
                self._known.add(i["id"])
        if self._known is None:                       # used outside a run (tests, one-off)
            self.cmd("ZREMRANGEBYSCORE", f"{PREFIX}index", "-inf", cutoff)
        return new

    def recent(self, since: float) -> list[dict]:
        ids = self.cmd("ZRANGEBYSCORE", f"{PREFIX}index", since, "+inf") or []
        if not ids:
            return []
        raw = self.cmd("MGET", *[f"{PREFIX}item:{i}" for i in ids]) or []
        items = [json.loads(r) for r in raw if r]
        return sorted(items, key=lambda i: -i["ts"])

    def set_health(self, feed: str, record: dict) -> None:
        self.cmd("HSET", f"{PREFIX}health", feed, json.dumps(record))

    def get_health(self) -> dict:
        flat = self.cmd("HGETALL", f"{PREFIX}health") or []
        if isinstance(flat, dict):
            return {k: json.loads(v) for k, v in flat.items()}
        return {flat[i]: json.loads(flat[i + 1]) for i in range(0, len(flat), 2)}


def now() -> float:
    """The clock. The evaluation harness pins it to a source snapshot's time."""
    return time.time()


def now_fn() -> float:
    return now()


_store = None
_store_lock = threading.Lock()


def store():
    """The configured store, or None when Upstash isn't configured (news is
    then simply unavailable; nothing else depends on it)."""
    global _store
    if _store is not None:
        return _store
    with _store_lock:
        if _store is None:
            # A dedicated database for news, never the production one that
            # holds the spend budget and League Intel. No fallback.
            url = (os.environ.get("NEWS_UPSTASH_REST_URL") or "").rstrip("/")
            token = os.environ.get("NEWS_UPSTASH_REST_TOKEN") or ""
            if not url or not token:
                return None
            from intel_store import UpstashTransport  # same REST client, separate instance
            _store = RedisNewsStore(UpstashTransport(url, token))
    return _store


def _set_store_for_tests(s) -> None:
    global _store, _cache
    _store = s
    _cache = None


# ── collection ──────────────────────────────────────────────────────────────
_collect_lock = threading.Lock()


def collect(target=None, feeds=FEEDS, fetch=fetch_feed, now: float | None = None,
            max_commands: int = MAX_COMMANDS_PER_RUN) -> dict:
    """Fetch every feed once and store new items. Never raises. Returns a
    per-feed summary (counts and error types only).

    Never overlaps itself. The caller's timeout stops WAITING, but it can't
    stop the thread, so a collection that overruns could otherwise still be
    running when the next one starts. A second call while one is in progress
    returns {"skipped": "collection already running"} immediately."""
    if not _collect_lock.acquire(blocking=False):
        return {"skipped": "collection already running"}
    try:
        return _collect(target, feeds, fetch, now, max_commands)
    finally:
        _collect_lock.release()


def _collect(target, feeds, fetch, now, max_commands=MAX_COMMANDS_PER_RUN):
    target = target if target is not None else store()
    now = now_fn() if now is None else now
    summary = {}
    if target is None:
        return {"skipped": "store not configured"}
    # Bookkeeping kept back from item writes: previous-health read, a health
    # write per feed, the run record, the prune and the release.
    reserve = 1 + len(feeds) + 1 + 1 + 1
    bookkeeping_errors: list[str] = []
    try:
        if not target.begin_run(now, max_commands, reserve):
            return {"skipped": "another collection holds the store lock"}
    except Exception as exc:  # noqa: BLE001
        return {"skipped": f"store unavailable ({type(exc).__name__})"}
    try:
        try:
            prev = target.get_health()
        except Exception as exc:  # noqa: BLE001
            prev = {}
            bookkeeping_errors.append(f"health read: {type(exc).__name__}")
        for name, url in feeds:
            key = f"{name} {url.split('?')[-1] if '?' in url else ''}".strip()
            before = prev.get(key) or {}
            rec = {"url": url, "attempted_at": int(now), "last_success_at": before.get("last_success_at"),
                   "newest_ts": before.get("newest_ts")}
            try:
                items = parse_feed(fetch(url), name)
            except Exception as exc:  # noqa: BLE001 — one bad feed never stops the rest
                rec.update(ok=False, error=type(exc).__name__,
                           consecutive_failures=int(before.get("consecutive_failures") or 0) + 1)
                items = None
            if items is not None:
                rec.update(ok=True, items=len(items), consecutive_failures=0, last_success_at=int(now),
                           newest_ts=max([i["ts"] for i in items] + [before.get("newest_ts") or 0]) or None)
                try:
                    rec["new"] = target.add(items, now)
                except CommandBudgetExceeded:
                    rec.update(new=None, store_error="command budget exhausted")
                except Exception as exc:  # noqa: BLE001 - fetched fine; the store failed
                    rec.update(new=None, store_error=type(exc).__name__)
            # Freshness of what the feed publishes, kept apart from fetch health.
            age = (now - rec["newest_ts"]) / 3600 if rec.get("newest_ts") else None
            rec["publication_age_hours"] = round(age, 1) if age is not None else None
            rec["publication_stale"] = bool(age is not None and age > STALE_PUBLICATION_HOURS)
            rec["persistent_failure"] = rec["consecutive_failures"] >= PERSISTENT_FAILURES
            try:
                target.set_health(key, rec)
            except Exception as exc:  # noqa: BLE001
                bookkeeping_errors.append(f"health write ({key}): {type(exc).__name__}")
            summary[key] = {k: rec.get(k) for k in ("ok", "items", "new", "error", "store_error",
                                                    "consecutive_failures", "persistent_failure",
                                                    "publication_age_hours", "publication_stale")}
        # Missed collections: the gap since the previous run.
        last = (prev.get(RUN_KEY) or {})
        gap = now - last["at"] if last.get("at") else None
        gaps = list(last.get("recent_gaps") or [])
        if gap is not None and gap > GAP_SECONDS:
            gaps = (gaps + [{"from": int(last["at"]), "to": int(now), "minutes": int(gap // 60)}])[-20:]
        run = {"at": int(now), "seconds_since_previous": int(gap) if gap is not None else None,
               "gap_detected": bool(gap is not None and gap > GAP_SECONDS), "recent_gaps": gaps,
               "commands_used": target.commands_used()}
        try:
            target.set_health(RUN_KEY, run)
        except Exception as exc:  # noqa: BLE001
            bookkeeping_errors.append(f"run record: {type(exc).__name__}")
        summary[RUN_KEY] = {k: run[k] for k in ("seconds_since_previous", "gap_detected")}
    finally:
        try:
            bookkeeping_errors += target.end_run(now) or []
        except Exception as exc:  # noqa: BLE001
            bookkeeping_errors.append(f"end of run: {type(exc).__name__}")
        summary.setdefault(RUN_KEY, {})
        summary[RUN_KEY]["commands_used"] = target.commands_used()
        summary[RUN_KEY]["bookkeeping_errors"] = bookkeeping_errors
    log.info("news_collect %s", json.dumps({k: (v.get("new") if v.get("ok") else v.get("error"))
                                             for k, v in summary.items() if k != RUN_KEY}))
    return summary


def collector_enabled() -> bool:
    return os.environ.get("GM_NEWS_COLLECTOR") == "1" and store() is not None


# ── reading ─────────────────────────────────────────────────────────────────
_cache: dict | None = None
_cache_lock = threading.Lock()


def _recent_items(now: float) -> tuple[list[dict] | None, str | None]:
    """Items from the last RETENTION_DAYS, through a short in-process cache so
    profile lookups don't hit the store each time. On a store error, stale
    cached items are better than none."""
    global _cache
    s = store()
    if s is None:
        return None, "news store not configured"
    with _cache_lock:
        if _cache and now - _cache["at"] < READ_CACHE_SECONDS:
            return _cache["items"], None
    try:
        items = s.recent(now - RETENTION_DAYS * 86400)
    except Exception as exc:  # noqa: BLE001
        if _cache:
            return _cache["items"], None
        return None, f"news store unavailable ({type(exc).__name__})"
    with _cache_lock:
        _cache = {"at": now, "items": items}
    return items, None


# Team-level reporting that bears on any player on the roster: the head
# coach or the offensive staff. A position coach's story, a defensive signing
# or a power ranking doesn't qualify.
LEADERSHIP = r"\b(head coach|offensive coordinator|play-?call\w*|interim (head )?coach|fired|hired)\b"


def player_headlines(full_name: str, team: str | None, days: int = RETENTION_DAYS,
                     now: float | None = None, items: list[dict] | None = None,
                     max_player: int = 8, max_team: int = 5, related_names=(),
                     last_name_alone: bool = False) -> dict:
    """Relevant, dated headlines for one player.

    about_player: items naming him, newest first.
    about_team:   reporting (not opinion) that doesn't name him but bears on
                  his situation. Either it names someone he shares the field
                  with (related_names: his position group and his team's QBs),
                  as with a teammate's injury or his QB's season-ending injury;
                  or it's about his team's head coach or offensive staff.
    Every item keeps source, date, link, kind (report/opinion) and topics.
    """
    now = now_fn() if now is None else now
    days = max(1, min(int(days), RETENTION_DAYS))
    if items is None:
        items, reason = _recent_items(now)
        if items is None:
            return {"available": False, "reason": reason}
    since = now - days * 86400
    window = [i for i in items if i["ts"] >= since]
    about_player, about_team = [], []
    for i in window:
        text = f"{i['title']} {i['summary']}"
        if mentions_player(text, full_name, last_name_alone):
            about_player.append(i)
        elif i["kind"] == "report" and (
                any(mentions_player(text, n) for n in related_names if n and n != full_name)
                or (team and mentions_team(text, team) and re.search(LEADERSHIP, text, re.I))):
            about_team.append(i)

    def shape(i, match):
        return {"published": i["published"], "source": i["source"], "kind": i["kind"], "topics": i["topics"],
                "title": i["title"], "summary": i["summary"], "link": i["link"], "match": match}

    oldest = min((i["ts"] for i in items), default=None)
    return {
        "available": True,
        "window_days": days,
        "coverage_starts": (datetime.fromtimestamp(oldest, timezone.utc).strftime("%Y-%m-%d") if oldest else None),
        "about_player": [shape(i, "player") for i in about_player[:max_player]],
        "about_team": [shape(i, "team") for i in about_team[:max_team]],
        "counts": {"about_player": len(about_player), "about_team": len(about_team)},
        "note": ("Headlines only: titles and the feed's own summary, not full articles. kind 'opinion' "
                 "marks columns, rankings and predictions; 'report' marks news. No match means no item "
                 "in the collected feeds, not that nothing happened."),
    }


def feed_health() -> dict:
    s = store()
    if s is None:
        return {"available": False, "reason": "news store not configured"}
    try:
        return {"available": True, "feeds": s.get_health()}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"news store unavailable ({type(exc).__name__})"}
