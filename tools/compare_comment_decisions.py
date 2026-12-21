"""Private replay only. Supply cases and blind features on stdin as JSON.

Key both maps by the same opaque ID. Each case needs sub, post, author (opaque
per author), created and at (decision timestamp in the same time units), human
(boolean) and outcome (app or rem). Only mark verified moderator decisions as
human. Exclude edits, reversals and inaccessible text upstream. Features are
target, act and tone assigned without access to the decision. Output contains
matching keys and counts. No ranking by popularity or automatic decisions.
"""
from collections import Counter
import json
import sys


def precedents(cases, features):
    """Return one prior case per available outcome and outcome counts.

    Cases come from a private chronological log with a local opaque author token.
    Features must be assigned blind, before looking up moderation outcomes.
    """
    matches = {}
    buckets = {}
    for key, case in sorted(cases.items(), key=lambda pair: (pair[1]["at"], pair[0])):
        tags = features.get(key, {})
        signature = (case["sub"], tags.get("target"), tags.get("act"), tags.get("tone"))
        if (not case.get("author") or not case.get("post") or not all(signature)
                or signature[1] == "unclear" or signature[2] == "other" or signature[3] == "ambiguous"):
            continue
        history = buckets.setdefault(signature, [])
        selected = {}
        counts = Counter()
        seen_threads = {case["post"]}
        for prior in reversed(history):
            example = cases[prior]
            if (example["at"] >= case["created"] or example["author"] == case["author"]
                    or example["post"] in seen_threads):
                continue
            seen_threads.add(example["post"])
            result = example["outcome"]
            counts[result] += 1
            selected.setdefault(result, prior)
        if selected:
            matches[key] = dict(examples=list(selected.values()), counts=dict(counts))
        if case["human"] and case["outcome"] in ("app", "rem"):
            history.append(key)
    return matches


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    print(json.dumps(precedents(payload["cases"], payload["features"])))
