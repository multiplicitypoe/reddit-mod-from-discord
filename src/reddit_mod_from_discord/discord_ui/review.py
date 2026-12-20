"""Feed unresolved holds into the regular report cards."""
from __future__ import annotations

import asyncio
import logging
import re


from .held import candidates

log = logging.getLogger(__name__)
_ID = re.compile(r"t3_[a-z0-9]{1,20}")
_SIGNAL = re.compile(r"(removed|replies):(t3_[a-z0-9]{1,20})")
_LABEL = {"removed": "Check removal", "replies": "Check replies"}
_HELD = {"automod_filtered", "reddit"}


def _inputs(rows, page, now):
    """The log supplies hold times. The queue also catches unknown rules and log gaps."""
    items = {}
    logged = {key: (stamp, label) for key, stamp, label in candidates(rows)}
    for key, (stamp, label) in logged.items():
        if stamp <= now - 900:
            items[key] = [stamp, label, False, ""]
    for row in page.get("held", [])[:100]:
        if not isinstance(row, dict):
            continue
        key = row.get("id")
        if not isinstance(key, str) or not _ID.fullmatch(key):
            continue
        stamp, label = logged.get(key, (row.get("created"), "Filtered"))
        if type(stamp) is int and 0 < stamp <= now - 900:
            items[key] = [stamp, label, row.get("busy") is True, ""]
    for entry in page.get("entries", [])[:50]:
        if not isinstance(entry, dict) or not isinstance(entry.get("member"), str):
            continue
        match = _SIGNAL.fullmatch(entry["member"])
        score = entry.get("score")
        if not match or type(score) not in (int, float) or not (now - 21600 < score / 1000 <= now):
            continue
        action, key = match.groups()
        existing = items.setdefault(key, [int(score / 1000), "", True, ""])
        existing[2] = True
        if not existing[3] or action == "removed":
            existing[3] = action
    return items


def _describe(item, state):
    _, label, _, action = item
    if state.get("reports_ignored") or state.get("ignore_reports") or not state.get("author") or state["author"] == "[deleted]":
        return ""
    category = state.get("removed_by_category")
    if category in {"deleted", "author", "content_takedown", "anti_evil_ops"}:
        return ""
    if not state.get("approved") and category in _HELD and (label or action == 'removed'):
        return label or "Filtered"
    hidden = state.get("removed") or category
    if action == "removed" and hidden and not state.get("approved"):
        return _LABEL[action]
    if not hidden and action == "replies":
        return _LABEL[action]
    return ""


_REASONS = {
    "Check removal": "A busy post was removed. Check the decision and restore it if needed.",
    "Check replies": "Comments by multiple people were removed in a busy discussion. Check the replies.",
    "Reported": "Reports hid this post. Check whether it should be restored.",
    "AutoMod": "AutoModerator still has this post on hold. Check the filter in the audit log.",
    "Reddit filter": "Reddit's filter is still hiding this post. Check whether it can go live.",
    "Filtered": "This post is still in the filtered queue. Check whether it can go live.",
}


async def review_alerts(runtime, store, now):
    """At most two new cards per scheduled poll. Already posted items refresh
    through the normal view store, including across restarts."""
    rows = await store.recent_post_actions(runtime.setup_id, now - 86400)
    page = await runtime.reddit.review_attention() or {}
    items = _inputs(rows, page, now)
    priority = {r.get("id") for r in page.get("held", [])[:100]
                if isinstance(r, dict) and isinstance(r.get("id"), str)}
    # Give priority to actual queue entries over log-only leads. Recent log
    # entries include posts that were permanently removed or already approved.
    order = sorted(items, key=lambda k: (not items[k][2], k not in priority, -items[k][0]))
    leads = [key for key in order if key not in priority and not items[key][2]]
    cursor = getattr(runtime, "review_cursor", 0) % max(1,len(leads))
    runtime.review_cursor = cursor + 4
    order = [key for key in order if key in priority or items[key][2]] + leads[cursor:] + leads[:cursor]
    checked = 0
    ready = {}
    for key in order:
        item = items[key]
        if item[0] < now - 86400 or checked >= 8 or len(ready) >= 2:
            continue
        _, message, handled = await store.get_alert_message(key, runtime.setup_id)
        if message or handled:
            continue
        if checked:
            await asyncio.sleep(0.5)
        checked += 1
        try:
            state = await runtime.reddit.review_state(key)
            if state.get("kind") != "submission" or "approved" not in state:
                continue
            label = _describe(item, state)
            # Reddit's spam removals have the same category as filter holds.
            if not label or (state.get("removed_by_category") == "reddit" and key not in priority):
                continue
            detail = _REASONS[label]
            if item[2] and not item[3]:
                detail = "Busy discussion. " + detail
            ready[key] = (runtime.reddit.review_item(state), detail)
        except Exception:
            log.warning("Could not check a review candidate for %s", runtime.setup_id)
    return ready
