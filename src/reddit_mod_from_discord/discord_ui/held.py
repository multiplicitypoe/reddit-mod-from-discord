"""An on-demand list of unresolved post holds. Never posts a card or takes an action."""
from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

import discord
from discord import app_commands

if TYPE_CHECKING:
    from reddit_mod_from_discord.bot import RedditModBot

_ACTION = re.compile(r"^[^\n]+? UTC - u/([^:]+): (\w+) \[modlog\](?: \((.*)\))?$", re.S)


def candidates(rows: list[tuple[str, float, str]]) -> list[tuple[str, int, str]]:
    """Latest decision wins. Never render moderator names or matched text."""
    pending: dict[str, tuple[int, str]] = {}
    for name, stamp, line in rows:
        m = _ACTION.fullmatch(line)
        if not m or not re.fullmatch(r"t3_[a-z0-9]+", name):
            continue
        account, action, details = m.groups()
        if action not in {"approvelink", "removelink", "spamlink"}:
            continue
        pending.pop(name, None)
        if action != "removelink":
            continue
        reason = details or ""
        if account.lower() == "reddit" and reason in ("Crowd Control", "Reputation Filter", "Harassment Filter", "Mature Content Filter"):
            label = "Reddit filter"
        elif account.lower() == "automoderator":
            if "shadowban" in reason.lower() or reason.startswith("[Blocklist] Clickbait"):
                continue
            if not reason.startswith(("[Blocklist]", "[User]", "[Warning]", "[Filter]", "Rule 1d")):
                continue
            label = "Reported" if reason.startswith("[Warning] Received ") else "AutoMod"
        else:
            continue
        pending[name] = int(stamp), label
    return [(key, *value) for key, value in pending.items()]


def pending_holds(rows, page, now):
    """Keep log timestamps for recent re-holds. Only a complete queue rules out a hold."""
    logged = {name: (stamp, label) for name, stamp, label in candidates(rows)}
    raw = page.get("held") if isinstance(page, dict) else None
    valid = isinstance(raw, list) and len(raw) <= 100
    complete = valid and page.get("full") is False and len(raw) < 100
    queue = {}
    for row in raw if valid else ():
        name = row.get("id") if isinstance(row, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r"t3_[a-z0-9]{1,20}", name):
            complete = False
            continue
        stamp, label = logged.get(name, (row.get("created"), "Filtered"))
        if type(stamp) is not int or not 0 < stamp <= now:
            complete = False
            continue
        if stamp <= now - 900:
            queue[name] = (stamp, label, row.get("busy") is True)
    live = set(queue)
    if not complete:
        for name, (stamp, label) in logged.items():
            if label != "Reddit filter" and stamp <= now - 900:
                queue.setdefault(name, (stamp, label, False))
    return queue, live, complete


async def digest(runtime, store, now: float) -> str:
    rows = await store.recent_post_actions(runtime.setup_id, now - 86400)
    try:
        page = await runtime.reddit.review_attention()
    except Exception:
        page = None
    possible, queue, complete = pending_holds(rows, page, now)
    reasons = {}
    for name, _, line in rows:
        match = _ACTION.fullmatch(line)
        if match and match[2] == "removelink":
            reasons[name] = next((tag for tag in (
                "Crowd Control", "Reputation Filter", "Harassment Filter", "Mature Content Filter",
                "Possible flaming", "Possible accusation", "New User", "Possible moderation feedback",
                "Ban complaint", "Possible referral") if tag.lower() in (match[3] or "").lower()), None)
    lines = []
    failed = 0
    checked = 0
    order = sorted(possible, key=lambda name: (name not in queue, possible[name][0]))
    for name in order:
        stamp, label, _ = possible[name]
        if checked >= 24 or len(lines) >= 12:
            break
        if checked:
            await asyncio.sleep(0.5)
        checked += 1
        try:
            read=getattr(runtime.reddit,"review_state",None) or runtime.reddit.refresh_state
            state = await read(name)
        except Exception:
            failed += 1
            continue
        category = state.get("removed_by_category")
        if (state.get("approved") or category not in {"automod_filtered", "reddit"}
                or (category == "reddit" and name not in queue)
                or state.get("author", "unknown") in (None, "", "[deleted]")
                or state.get("ignore_reports") or state.get("reports_ignored")):
            continue
        title=discord.utils.escape_markdown(" ".join((state.get("title") or "Review post").split())[:72])
        title=title.replace("@","@\u200b").replace("]","").replace("[","")
        url=f"https://redd.it/{name[3:]}"
        channel,mid,handled=await store.get_alert_message(name,runtime.setup_id)
        destination = "Reddit"
        if mid and channel and not handled and channel==getattr(runtime.settings,"discord_mod_channel_id",None):
            destination = "Card"
            url=f"https://discord.com/channels/{runtime.guild_id}/{channel}/{mid}"
        reason = reasons.get(name) or ("Reddit filter" if category == "reddit" else "AutoMod")
        status = f"{reason} · handled here, still held" if handled else reason
        when = "posted " if label == "Filtered" else ""
        line=f"[{title}]({url}) · {status} · {destination} · {when}<t:{stamp}:R>"
        if len(("\n".join(lines)+line).encode("utf-16-le"))>3280:
            break
        lines.append(line)
    summary = f"**Post holds in r/{runtime.settings.reddit_subreddit}** · oldest first"
    status = f"Checked {checked} of {len(order)} · {failed} unavailable"
    if checked < len(order) or len(lines) == 12:
        status += " · More may be in the Reddit queue"
    if not complete:
        status += " · Queue coverage limited"
    if not lines:
        status += ". No holds confirmed in this check."
    return "\n".join([summary, *lines, status])


def held_command(bot: RedditModBot) -> app_commands.Command:
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 60, key=lambda i: i.channel_id)
    async def callback(interaction: discord.Interaction) -> None:
        roles = {role.id for role in interaction.user.roles} if isinstance(interaction.user, discord.Member) else set()
        allowed = [runtime for runtime in bot._get_runtimes_for_guild(interaction.guild_id or 0)
                   if runtime.settings.discord_mod_channel_id == interaction.channel_id
                   and roles.intersection(runtime.allowed_role_ids)]
        if not allowed:
            await interaction.response.send_message("Use this in your configured mod channel with a mod role.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        for runtime in allowed:
            text = await digest(runtime, bot.store, time.time())
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    return app_commands.Command(name="held", description="Check recent filtered posts privately.", callback=callback)
