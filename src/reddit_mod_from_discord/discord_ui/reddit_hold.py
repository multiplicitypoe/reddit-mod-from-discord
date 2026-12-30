"""Someone asks about a post that Reddit's own filters hold. We check it against our rules and answer with the outcome."""
from __future__ import annotations

import logging
import os
import re

from reddit_mod_from_discord.acting import cause

from . import post_decision
from .automatic import SELLING, SERVERS
from .mail_plan import Plan, moderator_application, restricted
from .mail_sources import references
from .post_advice import with_original_media
from .post_rules import current_rules, report_rules

log = logging.getLogger(__name__)
HELD = "Reddit’s own filter held it, not us."
SORRY = "Sorry about that! Reddit’s filters hold posts from accounts that are new here, so it wasn’t anything you did."


def number(ref):
    return int(ref[3:], 36)


async def held_by_reddit(store, setup, ref):
    """True while nobody on our side has decided since Reddit took it down."""
    actors = [m[1].casefold() for line in await store.list_modlog_entries(setup, ref, limit=25)
              if (m := re.search(r"- u/([\w-]+): (?:remove|spam|approve)link\b", line))]
    return bool(actors) and actors[-1] == "reddit"


async def newer_copy(runtime, thread, ref):
    """People often delete a held post and try again. The latest try that's up is the one to point to."""
    newer = sorted((x["id"] for x in thread.get("visibilitySample") or [] if re.fullmatch(r"t3_[a-z0-9]{1,16}", x.get("id", ""))
                    and number(x["id"]) > number(ref)), key=number, reverse=True)
    for other in newer[:3]:
        state = await runtime.reddit.review_state(other)
        if state.get("author", "").casefold() == thread["member"].casefold() and not state.get("removed") and not state.get("removed_by_category"):
            return other, state
    return None


async def answer(runtime, store, thread, *, live):
    messages = thread.get("messages") or []
    if (not messages or messages[-1]["mod"] or not thread.get("canReply") or thread.get("appealInfo")
            or restricted(thread) or moderator_application(thread)):
        return None
    community = runtime.settings.reddit_subreddit
    linked = [ref for ref, mod in references(dict(messages=messages[-1:]), community) if not mod and ref.startswith("t3_")]
    known = [x["id"] for x in thread.get("context", []) if x["id"].startswith("t3_") and not x.get("differentAuthor")]
    refs = linked or known
    if len(refs) != 1 or not await held_by_reddit(store, runtime.setup_id, refs[0]):
        return None
    ref, raw = refs[0], await runtime.reddit.review_state(refs[0])
    if raw.get("author") in (None, "[deleted]"):
        if copy := await newer_copy(runtime, thread, ref):
            return Plan(f"{HELD} They deleted that post and tried again, and the new one is up.",
                        f"{SORRY} Your newer post is up now! https://redd.it/{copy[0][3:]}", close=True)
        return Plan(f"{HELD} They deleted it before we got to it.",
                    f"{SORRY} You’re welcome to post it again. If it gets held, leave it up and we’ll see it.", close=True)
    if raw["author"].casefold() != thread["member"].casefold() or raw.get("removed_by_category") != "reddit":
        return None
    rules = await current_rules(runtime.reddit, community)
    raw = await with_original_media(raw, (runtime,))
    facts = dict(community=community.casefold(), title=raw.get("title") or "", body=raw.get("body") or "", flair=raw.get("link_flair_text") or "",
                 replies=[], reports=[], report_rules=report_rules([], rules), rules=rules, triggers=[])
    found = await post_decision.decide(os.environ["MAIL_ADVICE_KEY"], facts, raw)
    link = f"https://redd.it/{ref[3:]}"
    if not found or found.get("unsure"):
        return Plan(f"{HELD} I couldn’t settle whether it fits our rules. {(found or {}).get('why', '')} "
                    f"[Open it]({link}), decide, then answer with the outcome.")
    if found["recommendation"] == "approve":
        text = f"{facts['title']} {facts['body']}"
        if live and not (SERVERS.search(text) or SELLING.search(text)) and await still(runtime, ref):
            alone = cause.set(dict(by="bot", rule="approve", how="its author asked in modmail", title=facts["title"], advice=found))
            try:
                await runtime.reddit.approve_item(ref)
            finally:
                cause.reset(alone)
            log.info("Approved %s after its author asked", ref)
            return Plan(f"{HELD} It fits our rules, so I put it back up.", f"{SORRY} Your post is up now! {link}", close=True)
        return Plan(f"{HELD} {found['why']} [Approve it]({link}) first, then send this.", f"{SORRY} Your post is up now! {link}")
    thread["checked_post"] = dict(id=ref, rule=found["rule"], why=found["why"])
    return None  # the full read writes the explanation


async def still(runtime, ref):
    return (await runtime.reddit.review_state(ref)).get("removed_by_category") == "reddit"
