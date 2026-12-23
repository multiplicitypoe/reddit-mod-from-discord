"""Sends obvious questions to the Questions Thread without a card.

Moderators agreed with nearly every one of these suggestions, so the button only cost them time.
"""
from __future__ import annotations

import logging

from reddit_mod_from_discord.acting import acting_discord_user
from reddit_mod_from_discord.removal_reasons import render_removal_message

from . import post_media
from .post_advice import SECOND_GAME
from .queue_guidance import disputed, reasons
from .report_view import notice_reason

log = logging.getLogger(__name__)
MAX_CHARS = 750  # a longer question often has a detailed build that a moderator may keep
MAX_COMMENTS = 2  # AutoModerator's own comment counts
_failed: set[str] = set()  # these get a card, so that somebody checks them


def obvious(p) -> bool:
    advice = p.advice or {}
    own_connection = any("Network issues" in t for t in advice.get("triggers", ()))
    return bool(
        p.setup_id == SECOND_GAME and p.kind == "submission" and p.held_by
        and advice.get("recommendation") == "remove" and advice.get("rule") == "8a" and advice.get("variant") == "short_help"
        and not (p.approved or p.handled or p.locked or disputed(p) or reasons(p)) and p.num_reports <= 0
        and (len(p.title or "") + len(p.snippet or "") <= MAX_CHARS or own_connection)
        and (p.num_comments or 0) <= MAX_COMMENTS and (p.score or 0) <= 5
    )


async def still_held(p, runtime) -> bool:
    try:
        return (await runtime.reddit.review_state(p.fullname)).get("removed_by_category") == p.removed_by_category
    except Exception:
        return False


async def move(p, runtime, store, *, actor, has_card=False) -> bool:
    """True once the post is dealt with. Otherwise it needs a card as usual."""
    if not obvious(p) or p.fullname in _failed or not runtime.settings.devvit_removal_messages:
        return False
    # The app only acts for a moderator, so this counts as the server owner's, like the other automatic actions.
    token = acting_discord_user.set(actor)
    claimed = False
    try:
        rules = await runtime.reddit.fetch_removal_reasons(p.subreddit, kind=p.kind)
        rule = next((r for r in rules.applicable_reasons(p.kind) if r.key == "8a"), None)
        if rule is None:
            return False
        rule = notice_reason(p, runtime.reddit, rules, rule, suggested=True)
        if f"#question-{p.fullname})" not in rule.text and not post_media.video(dict(url=p.link_url, body=p.snippet)):
            return False  # without this link, the question wouldn't be copied
        body = render_removal_message(rules, rule, kind=p.kind, subreddit_name=p.subreddit,
                                      title=p.title, url=p.permalink)
        if not await store.claim_notice(p.setup_id, p.fullname):
            return not has_card  # Reddit can show a post as held for minutes after we removed it
        claimed = True
        await runtime.reddit.send_removal_message(fullname=p.fullname, message_body=body, message_title="",
                                                  mod_note="", public_as_subreddit=True)
    except Exception:
        _failed.add(p.fullname)
        log.exception("Could not move %s to the Questions Thread", p.fullname)
        if claimed and await still_held(p, runtime):
            await store.release_notice(p.setup_id, p.fullname)  # so that the card's button can send it
        return False
    finally:
        acting_discord_user.reset(token)
    if not has_card:
        await store.mark_handled(p.fullname, runtime.setup_id)
    log.info("Moved %s to the Questions Thread", p.fullname)
    return True
