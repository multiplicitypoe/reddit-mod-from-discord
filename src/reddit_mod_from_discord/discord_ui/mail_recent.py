"""What came of a post they made shortly before they wrote, for people who don't link it."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

from .mail import _minutes
from .mail_plan import Plan, moderator_application, restricted

EVENT = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d) UTC - u/([\w-]+): (removelink|spamlink|approvelink|unlock|lock)\b")
ASKS = re.compile(r"(?i)\b(?:remov\w*|delet\w*|filter\w*|approv\w*|held|hidden|taken? down|restor\w*|show\w* up|visible)\b")
WINDOW = timedelta(hours=24)


def candidates(thread):
    """Their newest posts, and the posts their newest comments are under, since a deleted post is no longer listed."""
    ids = {}
    for row in (thread.get("recent") or [])[:20]:
        ref = row.get("id", "")
        under = re.match(r"/r/\w+/comments/([a-z0-9]{1,16})/", row.get("path") or "")
        if re.fullmatch(r"t3_[a-z0-9]{1,16}", ref):
            ids[ref] = True
        elif under:
            ids.setdefault("t3_" + under[1], False)
    return sorted(ids.items(), key=lambda pair: int(pair[0][3:], 36), reverse=True)[:5]


def outcome(lines, wrote):
    """When it was held and when it went up, if both are on record and nothing took it down again."""
    held = up = None
    locked = False
    for line in lines:
        if not (m := EVENT.match(line)):
            continue
        at = datetime.strptime(m[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        if m[3] in ("removelink", "spamlink"):
            if up:
                return None
            if held is None:
                if m[2].casefold() not in ("reddit", "automoderator"):
                    return None
                held = at
        elif m[3] == "approvelink":
            up = up or (held and at)
        else:
            locked = m[3] == "lock"
    if not held or not up or not wrote - WINDOW <= held <= wrote + timedelta(minutes=1):
        return None
    return dict(held=held, up=up, locked=locked)


def gap(at, wrote):
    minutes = round((at - wrote).total_seconds() / 60)
    return "as they wrote" if not minutes else f"{_minutes(abs(minutes))} {'after' if minutes > 0 else 'before'} they wrote"


async def held_posts(runtime, store, thread):
    """Posts of theirs that a filter held and that went up since."""
    messages = thread.get("messages") or []
    if (not messages or any(m["mod"] for m in messages) or not thread.get("canReply") or thread.get("appealInfo")
            or thread.get("accountRules") or restricted(thread) or moderator_application(thread)):
        return []
    wrote = datetime.fromisoformat(messages[-1]["date"].replace("Z", "+00:00"))
    known = [(x["id"], True) for x in thread.get("context", []) if x["id"].startswith("t3_") and not x.get("differentAuthor")]
    found = []
    for ref, listed in known or candidates(thread):
        record = outcome(await store.list_modlog_entries(runtime.setup_id, ref, limit=25), wrote)
        if not record:
            continue
        async with asyncio.timeout(8):
            state = await runtime.reddit.review_state(ref)
        author = state.get("author")
        gone = author in (None, "[deleted]")
        # Someone else's post they only commented on is never theirs.
        if not gone and (author.casefold() != thread["member"].casefold() or state.get("removed") or state.get("removed_by_category")):
            continue
        if gone and listed and known:
            continue
        found.append(dict(record, id=ref, title=" ".join((state.get("title") or "").split())[:200], gone=gone, wrote=wrote))
    return found


def plan(post):
    title = post["title"][:90] + ("…" if len(post["title"]) > 90 else "")
    story = f"“{title}” was held {gap(post['held'], post['wrote'])} and went up {gap(post['up'], post['wrote'])}."
    link = "https://redd.it/" + post["id"][3:]
    if post["gone"]:
        return Plan(f"{story} It’s been deleted since, so Reddit no longer shows who wrote it. They commented on it, so it looks like theirs.",
                    "Sorry about that! Your post only got held for a quick check. It did go up, but it looks like it’s been deleted "
                    "since. You’re welcome to post it again.", close=True)
    if post["locked"]:
        return Plan(f"{story} The comments were locked later, after several were removed.",
                    f"Sorry about that! Your post fits our rules and it’s up now. It only got held for a quick check. "
                    f"The comments got heated though, so we locked them. {link}", close=True)
    return Plan(story, f"Your post is up now! It only got held for a quick check, sorry about that. {link}", close=True)


def linked(thread, posts):
    """Reddit or the member already told us which post it is."""
    text = (thread.get("subject") or "") + " " + thread["messages"][-1]["text"]
    if thread.get("context") and len(posts) == 1 and not posts[0]["gone"] and ASKS.search(text):
        return plan(posts[0])
    return None
