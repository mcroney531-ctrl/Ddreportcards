"""Freeze every upstream source for a controlled comparison.

Every upstream read in the chat tools goes through module-level httpx.get:
dynasty_core's ESPN, Sleeper and FantasyCalc clients, the news collector and
the player profile. This patches that one function.

  record   real requests go out; each response (status, body, content type)
           is stored, keyed by URL (http refs normalised to https) plus params.
           A URL already recorded is served from the record, so the crawl
           and the scored runs agree, and requests share one pooled client
           (a bare httpx.get builds a new TLS context every call, which made
           the crawl CPU-bound).
  frozen   responses come only from the snapshot. A request that isn't in it
           is NOT fetched live: it fails like a network error and is counted
           as a miss. A scored comparison with any miss is marked invalid in
           the ledger rather than silently mixing in live evidence.

The snapshot also freezes the clock it was taken at (frozen_at), and the
harness pins the profile's and news' notion of "now" to it, so freshness
windows and "days since" don't move between runs.
"""
from __future__ import annotations

import gzip
import json
import time
from contextlib import contextmanager
from unittest import mock

import httpx

_REAL_GET = httpx.get


def _key(url, params=None) -> str:
    url = str(url)
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    p = json.dumps(sorted((params or {}).items()), default=str) if params else ""
    return f"{url}|{p}"


class _Resp:
    """Enough of httpx.Response for the callers here."""

    def __init__(self, status: int, body: str, content_type: str, url: str):
        self.status_code = status
        self.text = body
        self.content = body.encode()
        self.headers = {"content-type": content_type}
        self.url = url

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(f"{self.status_code}", request=mock.Mock(), response=mock.Mock(
                status_code=self.status_code))
        return self


class SourceSnapshot:
    def __init__(self, entries: dict | None = None, frozen_at: float | None = None, extras: dict | None = None):
        self.entries = entries or {}
        # Sources that aren't plain GETs, captured at crawl time (the news
        # store's accumulated history, read through its REST client).
        self.extras = extras or {}
        self.frozen_at = frozen_at if frozen_at is not None else time.time()
        self.misses: list[str] = []
        self.mode = None
        self._client = None

    # recording / replaying ---------------------------------------------------
    def _get(self, url, *args, params=None, **kw):
        k = _key(url, params)
        if self.mode == "frozen":
            e = self.entries.get(k)
            if e is None:
                self.misses.append(k.split("|")[0].split("?")[0])
                raise httpx.ConnectError(f"snapshot miss: {k.split('?')[0]}")
            return _Resp(e["status"], e["body"], e["type"], k.split("|")[0])
        e = self.entries.get(k)
        if e is not None:
            return _Resp(e["status"], e["body"], e["type"], k.split("|")[0])
        r = self._client.get(url, *args, params=params, **kw) if self._client else _REAL_GET(url, *args, params=params, **kw)
        self.entries[k] = {"status": r.status_code, "body": r.text,
                           "type": r.headers.get("content-type", "")}
        return r

    @contextmanager
    def active(self, mode: str):
        assert mode in ("record", "frozen")
        self.mode = mode
        if mode == "record" and _REAL_GET is httpx.get:
            self._client = httpx.Client(limits=httpx.Limits(max_connections=32))
        try:
            with mock.patch.object(httpx, "get", self._get):
                yield self
        finally:
            self.mode = None
            if self._client:
                self._client.close()
                self._client = None

    # persistence -------------------------------------------------------------
    def save(self, path) -> None:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump({"frozen_at": self.frozen_at, "entries": self.entries, "extras": self.extras}, f)

    @classmethod
    def load(cls, path) -> "SourceSnapshot":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            d = json.load(f)
        return cls(d["entries"], d["frozen_at"], d.get("extras"))

    def summary(self) -> dict:
        hosts = {}
        for k in self.entries:
            h = k.split("/")[2]
            hosts[h] = hosts.get(h, 0) + 1
        return {"entries": len(self.entries), "by_host": hosts, "frozen_at": int(self.frozen_at),
                "misses": len(self.misses), "missed_endpoints": sorted(set(self.misses))[:50]}


@contextmanager
def frozen_clock(at: float):
    """Pin 'now' for the profile, the news reader and the season in progress.
    (The draft calendar takes its time as an argument; the harness passes it.)"""
    from datetime import datetime, timezone

    import api
    import news
    import player_profile
    d = datetime.fromtimestamp(at, timezone.utc)
    with mock.patch.object(news, "now", lambda: at), \
         mock.patch.object(player_profile, "now_utc", lambda: d), \
         mock.patch.object(api, "_current_nfl_season", lambda: d.year if d.month >= 9 else d.year - 1):
        yield
