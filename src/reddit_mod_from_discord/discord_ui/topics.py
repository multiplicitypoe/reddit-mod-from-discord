"""Private suggestions to one configured moderator, separate from report cards."""
from __future__ import annotations

import re
import asyncio
import logging
import time
from typing import Any

import discord

from .condense import preview_view
from reddit_mod_from_discord.store import BotStore
from reddit_mod_from_discord.permissions import is_allowed_moderator

SIX_HOURS = 6 * 3600


def suggestion(data: object, subreddit: str, now: int) -> str | None:
    if not isinstance(data, dict) or not re.fullmatch(r"[a-zA-Z0-9_]{2,24}", subreddit):
        return None
    at, topic, ids = data.get("at"), data.get("topic"), data.get("ids")
    if type(at) is not int or not 0 <= now - at < SIX_HOURS:
        return None
    if not isinstance(topic, str) or not re.fullmatch(r"[^\W_](?:[^\W_]|[ ,’'()\-]){2,79}", topic):
        return None
    if not isinstance(ids, list) or not 5 <= len(ids) <= 50:
        return None
    if any(not isinstance(i, str) or not re.fullmatch(r"t3_[a-z0-9]{3,16}", i) for i in ids):
        return None
    if len(set(ids)) != len(ids):
        return None
    return f"r/{subreddit} · {len(ids)} of today's top posts\n{topic}"


async def topic_embeds(runtime, data, heading):
    ids = data["ids"]
    lines = []
    # Shorten titles before Discord's 6,000 character limit. Preserve every link.
    limit = min(140, 5400 // len(ids) - 48)
    for i,key in enumerate(ids,1):
        if i>1:
            await asyncio.sleep(.4)
        label = "Read post"
        try:
            raw = await runtime.reddit.review_state(key)
            if (raw.get("kind")=="submission" and raw.get("name")==key and not raw.get("removed")
                    and not raw.get("removed_by_category") and raw.get("author") != "[deleted]"):
                title = " ".join(raw.get("title","").split())
                clean = re.sub(r"[^\w ,!?.'’:+/-]", " ", title).replace("_"," ").strip()
                if clean:
                    label=clean.encode("utf-16-le")[:2*limit].decode("utf-16-le","ignore")
                    if label!=clean:
                        label=label.rstrip()+"…"
        except Exception:
            pass
        lines.append(f"{i}. [{label}](https://redd.it/{key[3:]})")
    result = []
    for offset in range(0,len(lines),20):
        title = heading if not offset else f"More posts · {offset+1}–{min(offset+20,len(lines))}"
        result.append(discord.Embed(title=title,description="\n".join(lines[offset:offset+20])))
    result[-1].set_footer(text="Preview covers today's feedback across the sub. It won't publish or remove anything.")
    return result


async def check_topics(runtime: Any, guild: discord.Guild, store: BotStore) -> None:
    # The app runs at :12 UTC every six hours. Give it five minutes to finish.
    recipient = runtime.settings.feedback_dm_user_id
    if not recipient or recipient not in runtime.settings.reddit_mod_accounts:
        return
    window = (int(time.time()) - 17 * 60) // SIX_HOURS
    if runtime.topic_window == window:
        return
    data = await runtime.reddit.feedback_topics()
    runtime.topic_window = window
    # A direct scan is stamped after the request starts.
    now = int(time.time())
    text = suggestion(data, runtime.settings.reddit_subreddit, now)
    if text is None:
        return
    # Verify membership and permissions now. Never fall back to a channel.
    member = await guild.fetch_member(recipient)
    if not is_allowed_moderator(member, runtime.allowed_role_ids):
        return
    if not await store.claim_topic_suggestion(runtime.setup_id, now):
        return
    # Claim first. If Discord times out, a repeat alert is worse than a missed suggestion.
    embeds = await topic_embeds(runtime,data,text)
    await member.send(embeds=embeds, view=preview_view(runtime.setup_id),
                      allowed_mentions=discord.AllowedMentions.none(), silent=True)
    logging.getLogger("reddit_mod_from_discord").info("Discord accepted a private topic suggestion for %s", runtime.setup_id)
