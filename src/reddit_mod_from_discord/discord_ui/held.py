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


async def digest(runtime, store, now: float) -> str:
    rows = await store.recent_post_actions(runtime.setup_id, now - 86400)
    possible = candidates(rows)
    # Normal removals generate mod log entries too. Only return posts Reddit
    # still marks as filtered. Keep the read budget independent of volume.
    lines = []
    failed = 0
    checked = 0
    for name, stamp, label in reversed(possible):
        if stamp > now - 900:
            continue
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
        if state.get("approved") or state.get("removed_by_category") not in {"automod_filtered", "reddit"}:
            continue
        title=discord.utils.escape_markdown(" ".join((state.get("title") or "Review post").split())[:72])
        title=title.replace("@","@\u200b").replace("]","").replace("[","")
        url=f"https://redd.it/{name[3:]}"
        channel,mid,handled=await store.get_alert_message(name,runtime.setup_id)
        if mid and not handled and channel==getattr(runtime.settings,"discord_mod_channel_id",None):
            url=f"https://discord.com/channels/{runtime.guild_id}/{channel}/{mid}"
        line=f"[{title}]({url}) · {label} · <t:{stamp}:R>"
        if sum(map(len,lines))+len(line)>1660:
            break
        lines.append(line)
    summary = f"**Recent holds in r/{runtime.settings.reddit_subreddit}** · 15 minutes to 24 hours ago"
    status = f"Checked {checked} candidates from the local log, {failed} unavailable. Titles open the active card when available."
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
