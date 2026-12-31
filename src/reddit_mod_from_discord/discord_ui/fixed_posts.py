"""Puts a post back once its author has added what Rule 11 asks for, or English for Rule 14.

The notice says what is missing, and authors do edit it in, but nobody looks at a removed post again. This compares the
text and the author's own comments with how they were at the removal. Reddit tells the app about an edit, and modmail
about the post also starts a check. The timer is only for what those miss, such as an explanation in a comment. Looking
costs nothing. Only a change is read again, and then the tool check and both last look readers have to find nothing left
to fix. It only touches removals made through this app, never one that a moderator made
on Reddit or decided again since.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time

import aiohttp

from reddit_mod_from_discord.acting import acting_discord_user, cause

from . import english, last_look, tool_posts
from .post_advice import FIRST_GAME, SECOND_GAME, clean, reserve_review
from .post_decision import MIN_CONFIDENCE
from .post_rules import current_rules

log = logging.getLogger(__name__)
WATCH_S = 5 * 86400
EVERY_S = ((3600, 600), (86400, 3600), (WATCH_S, 43200))  # for posts removed less than this long ago, how often to look
EDIT_MARKER = re.compile(r"rmfd:edit1 (\w{2,32}) (t3_[a-z0-9]{1,16})")  # from the app, without the text
CHECKS_PER_DAY = 30
APP = "pathofexile-modqueue"
_looked: dict[str, float] = {}
_lock = asyncio.Lock()


def wait(age):
    return next((every for limit, every in EVERY_S if age < limit), EVERY_S[-1][1])


def digest(raw, comments):
    return hashlib.sha256(json.dumps([raw.get("title"), raw.get("body") or "", sorted(comments)]).encode()).hexdigest()


async def ours(store, setup, fullname):
    """True while our removal is the last decision on it."""
    actors = [m[1] for line in await store.list_modlog_entries(setup, fullname, limit=25)
              if (m := re.search(r"- u/([^:]+): (?:remove|spam|approve)link\b", line))]
    return not actors or actors[-1] == APP


async def fixed(key, runtime, raw, comments, rule="11"):
    """Three opinions, the cheap one first."""
    if rule == english.RULE:
        answer = await english.readable(key, raw["title"], raw.get("body"), comments)
        if not answer:
            raise ValueError("the reader gave no answer")
        if not answer[0]:
            return False
        plans = await read(key, runtime, raw, comments)
        # Only the language kept it down, so it stays down only for something that both see. A question can be up.
        return not all(plan["click"] == "remove" and plan["rule"] not in ("8a", "none") for plan in plans)
    async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + key}, timeout=aiohttp.ClientTimeout(total=40)) as session:
        if await tool_posts.lacks_comparison(session, raw["title"], raw.get("body") or "", comments):
            return False
    plans = await read(key, runtime, raw, comments)
    return all(plan["click"] == "approve" for plan in plans) and plans[-1]["confidence"] >= MIN_CONFIDENCE


async def read(key, runtime, raw, comments):
    community = runtime.settings.reddit_subreddit
    rules = await current_rules(runtime.reddit, community)
    plans = await asyncio.gather(*(last_look.judge(
        key, community, raw, rules["removal_reasons"], comments=["The author: " + c for c in comments], model=model, effort=effort)
        for model, effort in last_look.READERS))
    if not all(plans):
        raise ValueError("a reader gave no answer")  # so the same text gets another try
    return plans


async def check(runtime, store, *, actor, only=None, edited=False):
    """Returns the posts it put back. With `only`, looks at those right away; `edited` means Reddit reported an edit."""
    async with _lock:
        return await _check(runtime, store, actor, only, edited)


async def _check(runtime, store, actor, only, edited):
    restored = set()
    key = os.getenv("MAIL_ADVICE_KEY")
    if runtime.setup_id not in (FIRST_GAME, SECOND_GAME) or not key:
        return restored
    now, titles = time.time(), None
    for fullname, notice, removed_at, rule in await store.explained_removals(runtime.setup_id, now - WATCH_S):
        before = await store.archived("fix", fullname)
        if only is not None:
            if fullname not in only:
                continue
        elif before and now - _looked.get(fullname, 0) < wait(now - removed_at):
            continue
        _looked[fullname] = now
        try:
            raw = await runtime.reddit.review_state(fullname)
            if (raw.get("removed_by_category") != "moderator" or raw.get("author") in (None, "[deleted]")
                    or not await ours(store, runtime.setup_id, fullname)):
                continue
            comments = [clean(text, 2500) for text in await runtime.reddit.author_comments(fullname)]
            text = digest(raw, comments)
            if before and before["text"] == text:
                continue
            changed = bool(before) or edited
            if changed and not await reserve_review(store, runtime.setup_id, "fix", CHECKS_PER_DAY):
                return restored
            done = changed and await fixed(key, runtime, raw, comments, rule)
            await store.archive("fix", fullname, dict(text=text, fixed=done))
            if not done:
                continue
            if titles is None:
                titles = {row["title"].casefold() for row in await runtime.reddit.recent_posts()}
            if raw["title"][:300].casefold() in titles:
                continue  # they posted it again, so this copy stays down
            who = acting_discord_user.set(actor)
            alone = cause.set(dict(by="bot", rule="approve", how=f"its author added what Rule {rule} asks for", title=raw["title"]))
            try:
                await runtime.reddit.approve_item(fullname)
                if notice:
                    await runtime.reddit.remove_item(notice, spam=False)
            finally:
                cause.reset(alone)
                acting_discord_user.reset(who)
            restored.add(fullname)
            log.info("Put %s back after its author fixed it", fullname)
        except Exception as exc:
            log.warning("Could not check whether %s was fixed (%s)", fullname, type(exc).__name__)
        await asyncio.sleep(1)
    return restored
