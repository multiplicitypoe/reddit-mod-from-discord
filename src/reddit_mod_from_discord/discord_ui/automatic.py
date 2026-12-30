"""Handles held posts with one clear answer, so that nobody has to press a button for them.

These are the suggestions that moderators agreed with nearly every time: basic questions, fine posts that a filter held,
more posts about the same outage, posts for the other game, problems with the author's own account, tools and AI posts
without the explanation Rule 11 asks for, popular posts that people reported for no good reason, fine posts that were
approved before and got reported again, and posts that tell someone in the community to fuck off. Everything else gets a
card, and an hour later the card of a fine post or a post for the other game settles itself. Before a card
goes out, last_look.py reads the post again, which can approve it or give one of these removals its second sign.
"""
from __future__ import annotations

import logging
import re

from reddit_mod_from_discord.acting import acting_discord_user, cause
from reddit_mod_from_discord.removal_reasons import render_removal_message

from . import post_media
from .post_advice import FIRST_GAME, SECOND_GAME
from .post_decision import POPULAR
from .queue_guidance import disputed, hold_warning, matching_reason, reasons
from .report_view import notice_reason

log = logging.getLogger(__name__)
MAX_CHARS = 750  # a longer question often has a detailed build that a moderator may keep
MAX_COMMENTS = 2  # AutoModerator's own comment counts
_failed: set[str] = set()  # these get a card, so that somebody checks them


# A moderator gets the first look at these, whatever the review says.
CHECK = re.compile(r"(?i)\b(?:evasion|clickbait|title|moderation feedback|referral|accusation|flaming)\b")
# Nobody but a moderator decides these, however long they wait.
MODS_ONLY = re.compile(r"(?i)\b(?:evasion|moderation feedback|referral|flaming)\b")
WAIT_S = 3600  # how long moderators have before a card settles itself
SERVERS = re.compile(r"(?i)\b(?:servers?|realms?|gateways?|log ?in|queues?|disconnect\w*|outage|ddos)\b")
# Asking whether others have the same connection problem. Only the people playing now can answer, so it isn't a basic question.
TROUBLE = re.compile(r"(?i)\b(?:lag(?:gy|ging)?|ping|latency|packet loss|rubber ?band\w*|servers?|sever|disconnect\w*)\b")
ANYONE = re.compile(r"(?i)\b(?:any ?(?:one|body)|others?|(?:some|every)(?:one|body) else|just me|only (?:me|one))\b")
CHEATS = re.compile(r"(?i)\b(?:cheats?|hacks?|macros?|bots?|rmt|real money|discord\.gg|patreon|giveaway|carry|carries)\b")
SEQUEL = re.compile(r"(?i)\b(?:path of exile|poe) ?(?:2|ii)\b|\bsequel\b")
SELLING = re.compile(r"(?i)\b(?:mods?|cheats?|hacks?|macros?|bots?|scripts?|rmt|real money|discord\.gg|patreon|giveaway|carry|carries)\b")


def wrong_game(p, waited):
    """A post about the sequel in the first game's community. These are usually up with a few reports, not held."""
    advice = p.advice or {}
    return (waited >= WAIT_S and p.setup_id == FIRST_GAME and advice.get("recommendation") == "remove"
            and advice.get("rule") == "4" and bool(advice.get("redirect") or SEQUEL.search(advice.get("why") or ""))
            and not p.mod_reports and not p.reports_ignored and quiet(p.score, p.num_comments))


def popular(p):
    """Reports on a post that readers like and that breaks no rule. Approving it clears them."""
    return (not p.held_by and not p.removed and p.num_reports > 0 and not p.mod_reports and not p.reports_ignored
            and (p.score or 0) >= POPULAR and (p.advice or {}).get("recommendation") == "approve")


def unexplained(p):
    """A tool or AI post that Rule 11 removes. Held ones often have the reports and comments that got them held."""
    advice = p.advice or {}
    return (advice.get("recommendation") == "remove" and advice.get("rule") == "11" and not p.mod_reports
            and not p.reports_ignored and bool(p.held_by or advice.get("tool_check")) and quiet(p.score, p.num_comments, 60))


def shared_trouble(p):
    text = f"{p.title or ''} {p.snippet or ''}"
    return bool(TROUBLE.search(text) and ANYONE.search(text))


def quiet(score, comments, most=30):
    """Nobody would miss it. Moderators keep the popular ones."""
    return (score or 0) <= 10 and (comments or 0) <= most


def action(p, waited: float = 0) -> str | None:
    """"approve", the rule to remove it under, or None when it needs a card. Its card has been up for `waited` seconds.

    New reports can bring back a post that was approved before. The approval stands unless a moderator changes it.
    """
    what = _action(p, waited)
    return what if what == "approve" or not p.approved else None


def _action(p, waited):
    advice = p.advice or {}
    text = f"{p.title or ''} {p.snippet or ''}"
    if (p.kind != "submission" or p.setup_id not in (FIRST_GAME, SECOND_GAME) or hold_warning(p)
            or (p.approved and not p.num_reports) or p.handled or p.locked or disputed(p) or advice.get("manual_notice")):
        return None
    if advice.get("recommendation") == "remove" and advice.get("rule") == "8a" and shared_trouble(p):
        return None
    if advice.get("last_look"):
        unclear = (MODS_ONLY.search(" ".join(advice.get("triggers", ()))) or (SERVERS.search(p.title or "") and not shared_trouble(p)) or p.mod_reports
                   or p.reports_ignored)
        settled = advice["last_look"] == "agreed" or (advice.get("backed") and waited >= WAIT_S)
        if not settled or unclear:
            return None
        if advice.get("recommendation") == "approve":
            return "approve"
        # Two careful reads count as the second sign these need, so they don't wait for a moderator first. For any other
        # rule it only suggests the removal.
        if advice.get("recommendation") != "remove" or advice.get("rule") not in ("1d", "4", "8a", "11"):
            return None
        advice, waited = dict(advice, agreed=True), WAIT_S
    if advice.get("blunt"):
        return None  # the reads disagreed on its tone, so a moderator approves it
    if advice.get("cursing") and advice.get("recommendation") == "remove":
        return "3b"  # reports, votes and replies don't change this one
    if wrong_game(p, waited):
        return "4"
    if popular(p):
        return "approve"
    if unexplained(p):
        return "11"
    if (not p.held_by or reasons(p) or p.num_reports > 0
            or (p.num_comments or 0) > MAX_COMMENTS or (p.score or 0) > 5):
        return None
    rule, variant, triggers = advice.get("rule"), advice.get("variant"), " ".join(advice.get("triggers", ()))
    if advice.get("recommendation") == "approve":
        if waited >= WAIT_S:
            # In a post, "mod" is nearly always a modifier on an item.
            unclear = MODS_ONLY.search(triggers) or SERVERS.search(p.title or "") or CHEATS.search(text)
        else:
            unclear = not advice.get("agreed") or CHECK.search(triggers) or SERVERS.search(text) or SELLING.search(text)
        return None if unclear else "approve"
    if advice.get("recommendation") != "remove":
        return None
    if rule == "8a" and variant == "short_help":
        return rule if len(text) <= MAX_CHARS or "Network issues" in triggers else None
    if rule == "7" and variant == "outage" and advice.get("topic"):
        return rule
    if rule == "4" and p.setup_id == FIRST_GAME and advice.get("agreed"):
        return rule
    if rule == "1d" and not advice.get("doubt") and (advice.get("agreed") or "Account issues" in triggers):
        return rule
    return None


async def still_held(p, runtime) -> bool:
    """Nobody decided it in the meantime. For a post that was approved before, that means the new reports are still there."""
    try:
        state = await runtime.reddit.review_state(p.fullname)
        settled = not state.get("num_reports") if p.approved else state.get("approved")
        return state.get("removed_by_category") == p.removed_by_category and not settled
    except Exception:
        return False


async def handle(p, runtime, store, *, actor, has_card=False, waited: float = 0) -> bool:
    """True once the post is dealt with. Otherwise it needs a card as usual."""
    what = action(p, waited)
    if not what or p.fullname in _failed or not runtime.settings.devvit_removal_messages:
        return False
    # The app only acts for a moderator, so this counts as the server owner's, like the other automatic actions.
    token = acting_discord_user.set(actor)
    alone = cause.set(dict(by="bot", rule=what, waited=round(waited), had_card=has_card, title=p.title, held_by=p.held_by,
                           score=p.score, reports=p.num_reports, advice=p.advice))
    claimed = False
    try:
        if what == "approve":
            if not await still_held(p, runtime):
                return False
            await runtime.reddit.approve_item(p.fullname)
            if not has_card:
                await store.mark_handled(p.fullname, runtime.setup_id)
            log.info("Approved %s%s", p.fullname, " after nobody answered its card" if waited >= WAIT_S else "")
            return True
        if not p.held_by:
            state = await runtime.reddit.review_state(p.fullname)
            if (state.get("removed") or state.get("removed_by_category") or state.get("approved") or state.get("locked")
                    or (what != "3b" and not quiet(state.get("score"), state.get("num_comments"), 60 if what == "11" else 30))):
                return False
        rules = await runtime.reddit.fetch_removal_reasons(p.subreddit, kind=p.kind)
        rule = matching_reason(rules, p.kind, what, p.advice)
        if rule is None:
            return False
        rule = notice_reason(p, runtime.reddit, rules, rule, suggested=True)
        if what == "8a" and f"#question-{p.fullname})" not in rule.text and not post_media.video(dict(url=p.link_url, body=p.snippet)):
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
        log.exception("Could not handle %s automatically (%s)", p.fullname, what)
        if claimed and await still_held(p, runtime):
            await store.release_notice(p.setup_id, p.fullname)  # so that the card's button can send it
        return False
    finally:
        cause.reset(alone)
        acting_discord_user.reset(token)
    if not has_card:
        await store.mark_handled(p.fullname, runtime.setup_id)
    log.info("Moved %s to the Questions Thread" if what == "8a" else "Removed %s under Rule " + what, p.fullname)
    return True
