"""Blind spot checks from the local moderation log, without reading mail.

Run privately with --actor <bot name> --setup <setup id> for each community.
Keep the answer key separate until after reviewing the shuffled comment IDs.
No recorded reversal does not mean no appeal, or that a decision was correct.
"""
import argparse
import json
import random
import re
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

DAY = 86400
ACTION = re.compile(r"^.*?UTC - u/([^:]+): (removecomment|approvecomment) \[modlog\]")


def sample(db, setups, actor, start, count):
    result = {"start": start, "counts": {}, "review": [], "key": {}}
    for setup in sorted(set(setups)):
        events = defaultdict(list)
        for name, at, line in db.execute(
            """SELECT fullname, created_utc, line FROM modlog_entries
               WHERE setup_id=? AND created_utc>=? AND created_utc<? AND fullname GLOB 't1_*'
               ORDER BY created_utc, fullname, line""", (setup, start, start + 2 * DAY)
        ):
            match = ACTION.match(line)
            if match and re.fullmatch(r"t1_[a-z0-9]+", name):
                events[name].append((at, match[1].casefold(), match[2]))
        buckets = {"approvecomment": [], "removecomment": []}
        reversed_count = 0
        for name, rows in events.items():
            first = next((row for row in rows if row[1] == actor.casefold()), None)
            if not first or first[0] >= start + DAY:
                continue
            at, _, decision = first
            if any(at <= t < at + DAY and other != decision for t, _, other in rows):
                reversed_count += 1
                continue
            buckets[decision].append(name)
        result["counts"][setup] = {k: len(v) for k, v in buckets.items()}
        result["counts"][setup]["opposite_within_day"] = reversed_count
        rng = random.Random(f"{setup}/{start}")
        for label, names in buckets.items():
            for name in rng.sample(sorted(names), min(count, len(names))):
                result["review"].append([setup, name])
                result["key"][setup + "/" + name] = label
    random.Random(start).shuffle(result["review"])
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/reddit_mod_from_discord.sqlite3"))
    parser.add_argument("--setup", action="append", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--count", type=int, default=5, help="Per decision per community")
    parser.add_argument("--start", type=int, default=(int(time.time()) // DAY - 2) * DAY)
    args = parser.parse_args()
    if args.count < 1 or args.start + 2 * DAY > time.time():
        parser.error("Select a completed day with 24 hours of follow-up and a positive sample size")
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        print(json.dumps(sample(db, args.setup, args.actor, args.start, args.count)))
