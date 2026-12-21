"""Feed unresolved holds into the regular report cards."""
from __future__ import annotations

import asyncio
import logging
import re


from .held import candidates

log = logging.getLogger(__name__)
_ID = re.compile(r"t3_[a-z0-9]{1,20}")
_SIGNAL = re.compile(r"(removed|replies):(t3_[a-z0-9]{1,20})")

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
        if action == "replies":
            continue
        existing = items.setdefault(key, [int(score / 1000), "", True, ""])
        existing[2] = True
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
        return "Check removal"
    return ""


_REASONS = {
    "Check removal": "A busy post was removed. Check the decision and restore it if needed.",
    "Reported": "Reports hid this post. Check whether it should be restored.",
    "AutoMod": "AutoModerator still has this post on hold. Check the filter in the audit log.",
    "Reddit filter": "Reddit's filter is still hiding this post. Check whether it can go live.",
    "Filtered": "This post is still in the filtered queue. Check whether it can go live.",
}


def _busy_replies(page, reports, now):
    """A busy post is context, never the action target for a comment report."""
    when = {}
    for entry in page.get("entries", [])[:50]:
        if not isinstance(entry, dict) or not isinstance(entry.get("member"), str):
            continue
        match = _SIGNAL.fullmatch(entry["member"])
        score = entry.get("score")
        if (match and match[1] == "replies" and type(score) in (int, float)
                and now - 21600 < score / 1000 <= now):
            when[match[2]] = int(score / 1000)
    for report in sorted(reports, key=lambda r: -r.num_reports):
        if report.kind != "comment" or report.num_reports < 2 or not re.fullmatch(r"t1_[a-z0-9]+",report.fullname):
            continue
        match = re.search(r"/comments/([a-z0-9]+)/[^/]*/([a-z0-9]+)/?(?:[?#].*)?$", report.permalink)
        if not match or "t1_"+match[2] != report.fullname:
            continue
        post = "t3_"+match[1]
        if post in when and now-21600 < report.created_utc <= now:
            yield report.fullname, post, when[post]


def _comment_reason(state, post, now):
    if (state.get("kind") != "comment" or state.get("removed") is not False
            or state.get("approved") is not False or state.get("ignore_reports") is not False
            or state.get("removed_by_category") or not state.get("author") or state["author"] == "[deleted]"
            or state.get("num_reports",0) < 2 or not state.get("body","").strip()
            or state["body"].strip() in {"[deleted]","[removed]"}
            or not now-21600 < state.get("created_utc",0) <= now
            or "/comments/"+post[3:]+"/" not in state.get("permalink","")):
        return ""
    text = state["body"]
    attack = re.search(r"(?i)\byou(?:'re| are)? (?:an? )?(?:fucking )?(?:idiots?|morons?|clowns?|losers?)\b",text)
    lead = "Other comments by at least two authors were removed here. "
    if attack:
        return lead + "Possible personal attack (“" + attack[0] + "”). Preview Rule 3b unless it's quoted."
    reasons = str(state.get("user_reports",[])) + str(state.get("mod_reports",[]))
    if re.search(r"(?i)\b(?:harassment|insult|attack|3b|kind|civil|flaming)\b", reasons):
        return lead + "Approve criticism of the game. If the reply attacks the person, preview Rule 3b."
    return lead + "Read this reply against the report below. Approve if it's on topic and follows the rules, otherwise choose Remove + reason."


def awaiting_retries(item, state, now):
    # Devvit first sees new holds at 3–8 minutes and retries twice, five
    # minutes apart. Only give that last pass time on quiet initial holds.
    stamp, label, busy, signal = item
    return (not busy and not signal and label != "Reported"
            and stamp > now - 20 * 60
            and state.get("removed_by_category") in _HELD
            and state.get("num_reports") == 0
            and not state.get("user_reports") and not state.get("mod_reports")
            and state.get("num_comments") == 0 and (state.get("score") or 0) <= 1)


async def still_pending(api, payload):
    """Analysis may take seconds. Never post an obsolete hold from that snapshot."""
    try:
        state = await api.review_state(payload.fullname)
        if state.get("name") != payload.fullname or "approved" not in state:
            return True
        if not _describe((0, "Filtered", False, ""), state):
            return False
        current = api.review_item(state)
        # A changed hold remains eligible on the next poll. Don't save a
        # delivery id until a card for the new evidence actually exists.
        return all(getattr(current, k) == getattr(payload, k) for k in (
            "author", "subreddit", "title", "snippet", "link_url", "media_url",
            "removed_by_category", "num_reports", "user_reports", "mod_reports"))
    except Exception:
        log.warning("Could not recheck hold before delivery")
        return True


async def review_alerts(runtime, store, now, reports=()):
    """At most two new cards per scheduled poll. Already posted items refresh
    through the normal view store, including across restarts."""
    rows = await store.recent_post_actions(runtime.setup_id, now - 86400)
    page = await runtime.reddit.review_attention() or {}
    items = _inputs(rows, page, now)
    reply_posts = {}
    for cid, post, stamp in _busy_replies(page, reports, now):
        items[cid] = [stamp, "", True, "comment"]
        reply_posts[cid] = post
    priority = set(reply_posts) | {r.get("id") for r in page.get("held", [])[:100]
                if isinstance(r, dict) and isinstance(r.get("id"), str)}
    # Give priority to actual queue entries over log-only leads. Recent log
    # entries include posts that were permanently removed or already approved.
    order = sorted(items, key=lambda k: (not items[k][2], k not in priority, items[k][0] > now - 1200, -items[k][0]))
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
            if key in reply_posts:
                detail = _comment_reason(state, reply_posts[key], now)
                if detail:
                    ready[key] = (runtime.reddit.review_item(state), detail)
                continue
            if state.get("kind") != "submission" or "approved" not in state:
                continue
            label = _describe(item, state)
            # Reddit's spam removals have the same category as filter holds.
            if not label or (state.get("removed_by_category") == "reddit" and key not in priority):
                continue
            if awaiting_retries(item, state, now):
                continue
            detail = _REASONS[label]
            if item[2] and not item[3]:
                detail = "Busy discussion. " + detail
            ready[key] = (runtime.reddit.review_item(state), detail)
        except Exception:
            log.warning("Could not check a review candidate for %s", runtime.setup_id)
    return ready
