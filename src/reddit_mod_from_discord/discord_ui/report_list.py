"""Moderator-only access to quiet post reports using the normal card and poll lock."""

import asyncio
import time
import discord
from discord import app_commands
from .. import report_preview


def allowed(i, runtime):
    return (
        isinstance(i.user, discord.Member)
        and i.guild_id == runtime.guild_id
        and runtime.settings.discord_mod_channel_id == i.channel_id
        and bool({r.id for r in i.user.roles}.intersection(runtime.allowed_role_ids))
        and report_preview.enabled(runtime)
        and not i.channel.permissions_for(i.guild.default_role).view_channel
    )


class Pick(discord.ui.Select):
    def __init__(self, bot, runtime, options, records, page):
        super().__init__(placeholder="Open a shared card in this channel", options=options)
        self.bot = bot
        self.runtime = runtime
        self.records, self.page = records, page

    async def callback(self, i):
        if not allowed(i, self.runtime):
            return await i.response.send_message(
                "This list requires the moderator role.", ephemeral=True
            )
        await i.response.defer()
        name = self.values[0]
        if name not in {o.value for o in self.options}:
            return await i.edit_original_response(content="Please reopen the list.")
        try:
            await self.bot._poll_once(i.guild, self.runtime, requested=name)
            channel, mid, handled = await self.bot.store.get_alert_message(
                name, self.runtime.setup_id
            )
            result = "No current card. The report may have changed."
            if mid and channel == i.channel_id:
                action = "Already handled" if handled else "Review post"
                result = f"[{action}](https://discord.com/channels/{i.guild_id}/{channel}/{mid})"
        except Exception:
            result = "Couldn't verify the current report. Refresh and try again."
        await update_page(i, self, result)


PAGE_SIZE = 20


class TurnPage(discord.ui.Button):
    def __init__(self, bot, runtime, records, page, label):
        super().__init__(label=label, row=1, style=discord.ButtonStyle.secondary)
        self.bot, self.runtime = bot, runtime
        self.records, self.page = records, page

    async def callback(self, i):
        if not allowed(i, self.runtime):
            return await i.response.send_message(
                "This list requires the moderator role.", ephemeral=True
            )
        await i.response.defer()
        await update_page(i, self)


async def update_page(i, control, result=""):
    rows, page = control.records, control.page
    if page is None:
        rows = await recent_reports(control.bot, control.runtime)
        page = 0
    text, view = await report_page(control.bot, control.runtime, rows, page)
    await i.edit_original_response(
        content=f"{result}\n{text}" if result else text,
        view=view, allowed_mentions=discord.AllowedMentions.none()
    )
    control.view.stop()


async def report_page(bot, runtime, records, page):
    # Keep ordering stable as other moderators act. Verify only this page.
    # Use a single live listing when possible. A missing row is not a resolution.
    sub = runtime.settings.reddit_subreddit
    start = page * PAGE_SIZE
    rows = records[start:start + PAGE_SIZE]
    live = {}
    deadline = time.monotonic() + 12
    if rows:
        try:
            listing = await asyncio.wait_for(runtime.reddit._call("reports", limit=100), 8)
            live = {r["name"]: r for r in listing["items"]
                    if r.get("subreddit", "").casefold() == sub.casefold()}
        except Exception:
            pass  # Fall back to the scoped per-post check below.
    options = []
    unavailable = 0
    for index, row in enumerate(rows, start + 1):
        try:
            raw = live.get(row["name"])
            if not raw:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    unavailable += 1
                    continue
                raw = await asyncio.wait_for(runtime.reddit.review_state(row["name"]), remaining)
            if not report_preview.open_report(raw):
                if type(raw.get("num_reports")) is not int or raw["num_reports"] < 0:
                    unavailable += 1
                continue
            priority = report_preview.priority(raw, raw["num_reports"])
            urgent = priority == "urgent"
            minutes = max(0, int((time.time() - row["first"]) // 60))
            age = f"{minutes}m" if minutes < 60 else f"{minutes // 60}h"
            title = (f"Priority #{index} · Safety or moderator report" if urgent
                     else " ".join(raw["title"].split())[:90])
            why = ("Opens in the mod channel" if urgent
                   else ", ".join(report_preview.allegations(raw)[0])[:65] or "No reason shown")
            prefix = {"busy": "Busy · ", "five": "Priority · "}.get(priority, "")
            count = raw["num_reports"]
            reports = "report" if count == 1 else "reports"
            options.append(discord.SelectOption(
                label=title or "Reported post", value=row["name"],
                description=f"{prefix}{count} {reports} · seen {age} ago · {why}"[:100],
            ))
        except Exception:
            unavailable += 1
    view = discord.ui.View(timeout=150)
    if options:
        view.add_item(Pick(bot, runtime, options, records, page))
    if start:
        view.add_item(TurnPage(bot, runtime, records, page - 1, "Previous"))
    if start + PAGE_SIZE < len(records):
        view.add_item(TurnPage(bot, runtime, records, page + 1, "Next"))
    view.add_item(TurnPage(bot, runtime, records, None, "Refresh list"))
    text = f"r/{sub} · {len(records)} recently reported posts"
    if rows:
        text += f" · oldest seen <t:{min(x['first'] for x in records)}:R>"
        text += f"\n{start + 1}–{start + len(rows)} of {len(records)} · {len(options)} open"
        if unavailable:
            text += f" · {unavailable} could not be verified"
        if not options:
            text += "\nNo verified open posts on this page."
    return text, view


async def recent_reports(bot, r):
    return await bot.store._require_conn().execute_fetchall(
        """
      SELECT name,total,priority,first FROM preview_cases
      WHERE setup=? AND total>0 AND seen>? AND priority!='hold'
      ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'five' THEN 1 WHEN 'busy' THEN 2 ELSE 3 END, first, name
      """,
        (r.setup_id, time.time() - 900),
    )


def reports_command(bot):
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 15, key=lambda i: i.user.id)
    async def callback(interaction: discord.Interaction):
        setups = [
            r
            for r in bot._get_runtimes_for_guild(interaction.guild_id or 0)
            if allowed(interaction, r)
        ]
        if not setups:
            return await interaction.response.send_message(
                "Use this in your private mod channel.", ephemeral=True
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        for r in setups:
            records = await recent_reports(bot, r)
            text, view = await report_page(bot, r, records, 0)
            await interaction.followup.send(
                text,
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    return app_commands.Command(
        name="reports",
        description="Review reported posts, including those below the card threshold.",
        callback=callback,
    )
