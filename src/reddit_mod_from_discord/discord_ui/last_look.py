"""A slower, better read of the posts that the quick checks can't settle, before a card goes out.

The quick checks leave a card without a suggestion whenever they disagree, which was most of the queue. This one sees
everything at once: the post, its pictures, votes, reports and comments, and how the head moderator settled similar posts.
A post that both readers approve never gets a card. If it can't be read in time, its open card gets another try each poll.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import aiohttp

from . import automatic, post_media
from .mail_advice import request
from .post_advice import FIRST_GAME, SECOND_GAME, eligible, reply_context, reserve_review, with_original_media
from .post_decision import PROMPT, SUGGESTED, parse, video_title
from .post_rules import clean, current_rules, reports_for, triggers
from .queue_guidance import matches_notice

log = logging.getLogger(__name__)
LOOKS_PER_DAY = 100
READERS = (("gpt-6-luna", "medium"), ("gpt-6.2-sol", "low"))  # the second one words the suggestion

GUIDE = PROMPT + """

The quick checks couldn't settle this post. You're the last look before a moderator has to, so weigh everything:
the words, the pictures, the votes, the reports and what readers wrote. Decide what the head moderator would do.
- The rules decide, whatever the votes. A liked post that breaks one, such as a post about the author's own account,
  goes like any other. Votes only help with a close call on a post that's up and got reported, such as whether a light
  post has enough in it. Many reports on liked posts come from people who dislike the topic. No rule mentions votes, so
  never give points, votes or popularity as the reason.
- A post at 0 points can still be fine. Being disliked, repetitive or wrong isn't a rule.
- If readers call a picture or video AI and the author never says how they made it, that's Rule 11, even when the
  text is harmless.
- A question goes to the thread under 8a when its answer is short. Keep one that describes a rare endgame problem in
  detail, and one about when or why old cosmetics work in the new game.
- A post that clearly concerns the other game goes under 4 before any other rule.
- Swearing at whoever made or designed something counts as swearing at a person, even without a name.
- Bait about politics or identity, such as calling characters "woke", is 3b.
- A post whose names are blacked out accuses nobody.
Choose unsure when what you can't see would change the answer, or when two moderators would likely disagree.
Confidence is how sure you are that the head moderator would make the same click."""

RULES = ("2a", "7", *SUGGESTED)
SCHEMA = dict(
    type="object", additionalProperties=False, required=["why", "click", "rule", "confidence"],
    properties=dict(why=dict(type="string"), click=dict(type="string", enum=["remove", "approve", "unsure"]),
                    rule=dict(type="string", enum=["none", *RULES]),
                    confidence=dict(type="integer", description="0 to 100")))


def due(p, runtime):
    advice = p.advice or {}
    if automatic.action(p, automatic.WAIT_S) not in (None, "approve"):
        return False  # its card removes it after an hour
    return (p.setup_id in (FIRST_GAME, SECOND_GAME) and bool(advice)
            and (not p.approved or p.num_reports > 0)
            and not (advice.get("last_look") or advice.get("cursing") or advice.get("retry_at")) and eligible(p, runtime))


def combine(first, second, community):
    """Two readers have to agree before anything counts as settled. Otherwise it's a suggestion, and says that it's close."""
    first, second = (parse(plan, community, RULES) if plan else None for plan in (first, second))
    if not second:
        return None
    click = second.get("recommendation")
    if first and click and first.get("recommendation") == click and first.get("rule") == second.get("rule"):
        return dict(second, last_look="agreed")
    return dict(second, last_look="split", **(dict(why=second["why"] + " It’s a close call.") if click else {}))


async def enrich(p, runtime, store, get_setups=tuple):
    """Replaces the card's suggestion with a better one. True if it did."""
    if not await reserve_review(store, runtime.setup_id, "last", LOOKS_PER_DAY):
        return False
    labels = triggers(p.action_log)
    try:
        async with asyncio.timeout(120):
            raw = await with_original_media(await runtime.reddit.review_state(p.fullname), get_setups())
            rules = await current_rules(runtime.reddit, p.subreddit)
            comments = await reply_context(runtime.reddit, p)
            plans = await asyncio.gather(*(
                judge(os.environ["MAIL_ADVICE_KEY"], p.subreddit, raw, rules["removal_reasons"], reports=reports_for(p),
                      comments=comments, triggers=labels, model=model, effort=effort) for model, effort in READERS), return_exceptions=True)
    except Exception as exc:
        log.info("Last look unavailable for %s (%s)", p.fullname, type(exc).__name__)
        return False
    plans = [None if isinstance(plan, BaseException) else plan for plan in plans]
    result = combine(*plans, p.subreddit.casefold())
    try:  # to see later which reader mods agree with, and what each one costs
        await store.archive("look", f"{p.setup_id}/{p.fullname}/{int(time.time())}", dict(
            quick=[(p.advice or {}).get(k) for k in ("recommendation", "rule")], look=(result or {}).get("last_look"),
            readers={model: plan for (model, _), plan in zip(READERS, plans)}))
    except Exception:
        log.warning("Could not record the last look at %s", p.fullname)
    if not result:
        return False
    rule = result.get("rule")
    if rule and sum(r["rule"] == rule and matches_notice(r["title"], rule, result) for r in rules["removal_reasons"]) != 1:
        result["manual_notice"] = True
    # The flags keep the quick checks from replacing it on the next refresh.
    kept = {k: v for k, v in (p.advice or {}).items() if k.startswith("checked_") or k in (
        "creation_checked", "author_rechecked", "pricing_checked", "related_hold", "change")}
    if (p.held_by and not p.num_reports and result.get("recommendation") == "approve"
            and (p.advice or {}).get("recommendation") == "approve"):
        kept["backed"] = True  # a quick check and the better reader say approve, so it still settles after an hour
    p.advice = dict(kept, **result, **(dict(triggers=labels) if labels else {}))
    log.info("Last look %s %s %s %s", p.fullname, result["last_look"], result.get("recommendation"), rule)
    return True


async def judge(key, community, raw, rules, *, reports=(), comments=(), triggers=(), model, effort):
    """What to do with the post, or None when it can't be read."""
    title, (images, stills) = await asyncio.gather(video_title(raw.get("url")), post_media.load(raw))
    held = raw.get("removed") or raw.get("removed_by_category")  # votes from before a hold say nothing about the rules
    data = dict(title=raw.get("title"), body=clean(raw.get("body") or "", 9000), flair=raw.get("link_flair_text"),
                link=raw.get("url") if not raw.get("is_self") else None, linked_video_title=title,
                video_stills=len(images) if stills else 0, media_unseen=bool(not raw.get("is_self") and not images),
                **({} if held else dict(points=raw.get("score"), number_of_comments=raw.get("num_comments"))), hidden_by=list(triggers),
                reports=list(reports), top_comments=[clean(c, 260) for c in comments][:10], removal_reasons=rules)
    async with aiohttp.ClientSession(headers={"Authorization": "Bearer " + key}, timeout=aiohttp.ClientTimeout(total=60)) as session:
        async def ask(images):
            content = [dict(type="text", text=json.dumps(data, ensure_ascii=False))]
            content += [dict(type="image_url", image_url=dict(url=u, detail="high")) for u in images]
            return await request(session, "chat/completions", dict(
                model=model, store=False, reasoning_effort=effort, max_completion_tokens=3000,
                messages=[dict(role="system", content=GUIDE % community), dict(role="user", content=content)],
                response_format=dict(type="json_schema", json_schema=dict(name="last_look", strict=True, schema=SCHEMA))))
        try:
            reply = await ask(images)
        except Exception:
            if not images:
                raise
            images = await post_media.download(images)
            reply = await ask(images)
    choice = reply["choices"][0]
    if choice["finish_reason"] != "stop" or choice["message"].get("refusal"):
        return None
    return dict(json.loads(choice["message"]["content"]), usage=reply.get("usage"))
