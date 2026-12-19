"""Quiet suggestions in the configured mod channel, separate from report cards."""
from __future__ import annotations

import re
from typing import Any

import discord

from reddit_mod_from_discord.store import BotStore

SIX_HOURS = 6 * 3600


def suggestion(data: object, subreddit: str, now: int) -> str | None:
    if not isinstance(data, dict) or not re.fullmatch(r"[a-zA-Z0-9_]{2,24}", subreddit):
        return None
    at, topic, ids = data.get("at"), data.get("topic"), data.get("ids")
    if type(at) is not int or not 0 <= now - at < SIX_HOURS:
        return None
    if not isinstance(topic, str) or not re.fullmatch(r"[^\W_](?:[^\W_]|[ ,’'()\-]){2,79}", topic):
        return None
    if not isinstance(ids, list) or not 3 <= len(ids) <= 50:
        return None
    if any(not isinstance(i, str) or not re.fullmatch(r"t3_[a-z0-9]{3,16}", i) for i in ids):
        return None
    if len(set(ids)) != len(ids):
        return None
    examples = " · ".join(f"[Post {n}](https://www.reddit.com/r/{subreddit}/comments/{i[3:]}/)"
                          for n, i in enumerate(ids[:3], 1))
    return (f"**r/{subreddit}** · {len(ids)} of today's top posts raise the same issue\n"
            f"{topic}\n{examples}\n"
            "Worth a feedback thread? `/condense` previews today's feedback without publishing anything.")


async def check_topics(runtime: Any, channel: discord.TextChannel, store: BotStore, now: int) -> None:
    # The app runs at :12 UTC every six hours. Give it five minutes to finish.
    window = (now - 17 * 60) // SIX_HOURS
    if runtime.topic_window == window:
        return
    data = await runtime.reddit.feedback_topics()
    runtime.topic_window = window
    text = suggestion(data, runtime.settings.reddit_subreddit, now)
    if text is None or not await store.claim_topic_suggestion(runtime.setup_id, now):
        return
    # Claim first. If Discord times out, a repeat alert is worse than a missed suggestion.
    await channel.send(text, allowed_mentions=discord.AllowedMentions.none(), silent=True, suppress_embeds=True)
