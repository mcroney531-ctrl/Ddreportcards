"""One news collection, for the scheduled GitHub Actions job.

Standalone on purpose: it imports only news.py (feeds, parsing, the store)
and the Upstash REST client. No model client, no chat code, no production
service. It writes to the dedicated news database named by
NEWS_UPSTASH_REST_URL / NEWS_UPSTASH_REST_TOKEN and nothing else.

Prints counts only (CI logs are public). Exit status:
  0  collected (warnings for stale publication or a detected gap are
     printed as GitHub annotations, not failures)
  1  a persistent feed failure, the command budget was exhausted, a
     bookkeeping step (health write, run record, prune, lock release)
     failed, or the store was unreachable: the job fails, so GitHub
     notifies the owner
  2  not configured
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import news  # noqa: E402


def main() -> int:
    if not (os.environ.get("NEWS_UPSTASH_REST_URL") and os.environ.get("NEWS_UPSTASH_REST_TOKEN")):
        print("news store not configured (NEWS_UPSTASH_REST_URL / NEWS_UPSTASH_REST_TOKEN)")
        return 2
    out = news.collect(max_commands=news.MAX_COMMANDS_PER_RUN)
    print(json.dumps(out, indent=1, sort_keys=True))
    if "skipped" in out:
        if "lock" in out["skipped"]:
            print("::warning::another collection held the store lock; skipped")
            return 0
        print(f"::error::collection skipped: {out['skipped']}")
        return 1
    feeds = {k: v for k, v in out.items() if k != news.RUN_KEY}
    run = out.get(news.RUN_KEY) or {}
    if run.get("gap_detected"):
        print(f"::warning::missed collections: {run.get('seconds_since_previous', 0) // 60} minutes since the previous run")
    for k, v in feeds.items():
        if v.get("publication_stale"):
            print(f"::warning::{k}: newest item is {v.get('publication_age_hours')}h old (feed read fine)")
    failing = [k for k, v in feeds.items() if v.get("persistent_failure")]
    store_errors = [k for k, v in feeds.items() if v.get("store_error")]
    if failing:
        print(f"::error::persistent feed failures: {', '.join(failing)}")
    if store_errors:
        print(f"::error::store write failures: {', '.join(store_errors)}")
    bookkeeping = run.get("bookkeeping_errors") or []
    if bookkeeping:
        print(f"::error::bookkeeping failures: {'; '.join(bookkeeping)}")
    return 1 if failing or store_errors or bookkeeping else 0


if __name__ == "__main__":
    sys.exit(main())
