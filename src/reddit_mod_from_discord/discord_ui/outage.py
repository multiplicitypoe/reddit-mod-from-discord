"""One thread per outage. Point later posts about the servers at the first one."""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger(__name__)
WINDOW = 3 * 3600
BUSY_WINDOW = 12 * 3600  # an active thread keeps the topic for the rest of the day
TRACTION = 10  # comments that let a later thread stand in for the first

PLACE = r"(?:servers?|realms?|gateways?|log ?in|patch server)"
STATE = r"(?:down|offline|dead|dying|crash(?:ed|ing|es)?|unstable|lagging|laggy|unplayable|on fire|ok|okay|issues?|problems?|broken|back up|going on|up with)"
OUTAGE = re.compile(
    rf"(?i)\b{PLACE}\b.{{0,40}}\b{STATE}\b|\b{STATE}\b.{{0,40}}\b{PLACE}\b"
    r"|\b(?:mass|constant|constantly|everyone|anyone else)\b.{0,30}\bdisconnect\w*|\b(?:ddos|outage)\b")
# A fault that only hit the author, or a wider argument about the servers.
OTHER = re.compile(r"(?i)\b(?:my (?:ping|pc|router|isp|provider)|refund|lost (?:my|all|a|an)|price|feedback|suggestion|private server)\b")


def about_outage(title, body):
    """Short posts asking or telling others that the servers are in trouble."""
    text = f"{title} {body}"
    return (len(body) <= 300 and bool(OUTAGE.search(title) or OUTAGE.search(text[:240]))
            and not OTHER.search(text))


def pick(posts):
    """The first post keeps the topic, unless another one already has the discussion."""
    busy = [x for x in posts if x["comments"] >= TRACTION]
    return max(busy, key=lambda x: x["comments"]) if busy else min(posts, key=lambda x: (x["created"], x["id"]))


async def advice(p, reddit, store):
    if not about_outage(p.title or "", p.snippet or "") or not p.held_by or p.link_url:
        return None
    try:
        async with asyncio.timeout(6):
            rows = await reddit.recent_posts()
        held = await store.open_posts(p.setup_id, p.created_utc - WINDOW)
    except Exception as exc:
        log.info("Outage lookup unavailable (%s)", type(exc).__name__)
        return None
    found = {p.fullname: dict(id=p.fullname, created=p.created_utc, comments=p.num_comments or 0)}
    for row in rows:
        found[row["id"]] = dict(row, up=True)
    for link, other in held:
        if other.get("fullname") not in found:
            found[other["fullname"]] = dict(id=other["fullname"], title=other.get("title") or "", card=link,
                body=other.get("snippet") or "", created=other["created_utc"], comments=other.get("num_comments") or 0)
    same = [x for x in found.values() if x["id"] == p.fullname or
            (about_outage(x["title"], x["body"]) and (abs(x["created"] - p.created_utc) <= WINDOW or (
                x.get("up") and x["comments"] >= TRACTION and 0 <= p.created_utc - x["created"] <= BUSY_WINDOW)))]
    main = pick(same)
    if main["id"] == p.fullname:
        others = "" if len(same) == 1 else f" {len(same) - 1} more came after it."
        return dict(action="review", rule=None, recommendation="approve", outage=True,
                    why="This is the first thread about these server problems, so I’d keep it as the one to post in." + others)
    result = dict(action="review", rule="7", recommendation="remove", variant="outage", outage=True)
    if main.get("up"):
        return dict(result, topic=main["id"][3:],
                    why=f"There’s already a [thread for these server problems](https://redd.it/{main['id'][3:]}). I’d keep the discussion there.")
    return dict(result, why=f"An [earlier post]({main['card']}) about the same server problems is also held. I’d approve that one first and send people there.",
                topic=main["id"][3:])
