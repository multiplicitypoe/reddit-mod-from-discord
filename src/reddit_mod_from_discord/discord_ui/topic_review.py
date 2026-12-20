"""A private, read-only review of just the posts in a topic alert."""
import asyncio
import re

import discord


def alert_posts(embeds, subreddit):
    if not embeds:
        return None
    head = re.fullmatch(r"r/(\w+) · (\d+) of today's top posts\n([^\n]{3,80})", embeds[0].title or "")
    if not head or head[1].casefold() != subreddit.casefold():
        return None
    ids = [i for e in embeds for i in re.findall(r"\]\(https://redd\.it/([a-z0-9]{3,16})\)", e.description or "")]
    if not 5 <= len(ids) <= 50 or len(ids) != int(head[2]) or len(set(ids)) != len(ids):
        return None
    return head[3], ids


async def review_topic(runtime, topic, ids):
    rows = []
    for i, key in enumerate(ids):
        if i:
            await asyncio.sleep(.4)
        try:
            p = await runtime.reddit.review_state("t3_" + key)
            if (p.get("kind") != "submission" or p.get("name") != "t3_" + key or
                    p.get("removed") or p.get("removed_by_category") or p.get("author") in (None, "[deleted]")):
                continue
            n = int(p["num_comments"])
            title = " ".join(re.sub(r"[^\w ,!?.'’:+/-]", " ", p["title"]).replace("_", " ").split())
            if not title:
                continue
            rows.append((key, title, n, bool(p.get("locked"))))
        except Exception:
            continue
    active = sorted((r for r in rows if not r[3]), key=lambda r: -r[2])
    keep = [r for r in active if r[2] > 0][:3]
    card = discord.Embed(title=topic, colour=discord.Colour.blurple())
    if keep:
        card.description = (f"**Keep the busiest {'discussion' if len(keep)==1 else 'discussions'} open.** "
                            "Point new repeats here. Leave separate examples and fixes up.")
        for key, title, n, _ in keep:
            label = title if len(title) <= 92 else title[:89].rstrip() + "…"
            card.add_field(name=f"{n:,} comment{'s' if n!=1 else ''}",
                           value=f"[{label}](https://redd.it/{key})", inline=False)
    else:
        card.description = "No open discussion with replies to point people to yet. Leave these alone."
    rest = len(active)-len(keep)
    if rest:
        card.add_field(name=f"{rest} other open thread{'s' if rest!=1 else ''}",
                       value="Sharing a topic alone isn’t enough to remove them.", inline=False)
    notes = [f"{len(active)} of {len(ids)} open"]
    if len(rows)>len(active):
        notes.append(f"{len(rows)-len(active)} locked")
    if len(rows)<len(ids):
        notes.append(f"{len(ids)-len(rows)} hidden or unavailable")
    card.set_footer(text=" · ".join(notes+["No changes made"]))
    return card
