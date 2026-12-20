"""Moderator-only access to quiet post reports using the normal card and poll lock."""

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
    def __init__(self, bot, runtime, options):
        super().__init__(placeholder="Open a card in this channel", options=options)
        self.bot = bot
        self.runtime = runtime

    async def callback(self, i):
        if not allowed(i, self.runtime):
            return await i.response.send_message(
                "This list requires the moderator role.", ephemeral=True
            )
        await i.response.defer(ephemeral=True, thinking=True)
        name = self.values[0]
        if name not in {o.value for o in self.options}:
            return await i.edit_original_response(content="Please reopen the list.")
        try:
            await self.bot._poll_once(i.guild, self.runtime, requested=name)
            channel, mid, handled = await self.bot.store.get_alert_message(
                name, self.runtime.setup_id
            )
            if mid and channel == i.channel_id:
                action = "Already handled" if handled else "Review post"
                return await i.edit_original_response(
                    content=f"[{action}](https://discord.com/channels/{i.guild_id}/{channel}/{mid})"
                )
        except Exception:
            return await i.edit_original_response(
                content="Couldn't verify the current report. Reopen the list."
            )
        await i.edit_original_response(
            content="No current card. The report may have changed."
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
            records = await bot.store._require_conn().execute_fetchall(
                """
              SELECT name,total,priority,first FROM preview_cases
              WHERE setup=? AND total>0 AND seen>? AND priority!='hold'
              ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'five' THEN 1 WHEN 'busy' THEN 2 ELSE 3 END, first
              """,
                (r.setup_id, time.time() - 900),
            )
            options = []
            for row in records[:20]:
                try:
                    raw = await r.reddit.review_state(row["name"])
                    if (
                        not raw.get("num_reports")
                        or raw.get("removed")
                        or raw.get("ignore_reports")
                    ):
                        continue
                    urgent = (
                        report_preview.priority(raw, raw["num_reports"]) == "urgent"
                    )
                    title = (
                        "Safety or moderator report"
                        if urgent
                        else " ".join(raw["title"].split())[:90]
                    )
                    why = (
                        "Check privately"
                        if urgent
                        else ", ".join(report_preview.allegations(raw)[0])[:65]
                    )
                    options.append(
                        discord.SelectOption(
                            label=title or "Reported post",
                            value=row["name"],
                            description=f"{raw['num_reports']} · {why}"[:95],
                        )
                    )
                except Exception:
                    continue
            view = discord.ui.View(timeout=150)
            if options:
                view.add_item(Pick(bot, r, options))
            text = f"r/{r.settings.reddit_subreddit} · {len(records)} recently reported posts"
            if records:
                text += f" · oldest first seen <t:{records[0]['first'] if len(records) == 1 else min(x['first'] for x in records)}:R>"
                text += f"\n{len(options)} verified here. Selecting a post opens its shared mod card."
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
