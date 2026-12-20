"""Wake the queue on member mail. Public message data is deliberately minimal."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import discord

from .mail import dispatch

logger = logging.getLogger("reddit_mod_from_discord")
MARKER = re.compile(r"rmfd:mail1 (\w+) ([a-z0-9]{1,32}) ([a-z0-9]{1,32})", re.ASCII | re.I)


class MailCards:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()

    def view(self):
        view = discord.ui.View(timeout=None)
        button = discord.ui.Button(label="Read and reply", custom_id="inbox:open", style=discord.ButtonStyle.primary)
        button.callback = self.open
        view.add_item(button)
        return view

    async def open(self, interaction):
        message = interaction.message
        if message and interaction.guild_id and message.author.id == self.bot.user.id:
            for runtime in self.bot._get_runtimes_for_guild(interaction.guild_id):
                if interaction.channel_id != runtime.settings.discord_mail_channel_id:
                    continue
                cid = await self.bot.store.mail_for_card(runtime.setup_id, message.id)
                if cid:
                    await dispatch(self.bot, interaction, runtime.settings.reddit_subreddit,
                                   interaction.user.id, conversation=cid)
                    return
        await interaction.response.send_message("Use /modmail for the latest conversation.", ephemeral=True)

    async def relay(self, message, match):
        sub, cid, event = match.groups()
        for runtime in self.bot._get_runtimes_for_guild(message.guild.id):
            cfg = runtime.settings
            if not cfg.discord_mail_channel_id or cfg.reddit_subreddit.casefold() != sub.casefold():
                continue
            if await self.publish(runtime, message.guild, cid, event, message.id, message.created_at):
                await self.bot._delete_webhook_message(message)
            return

    async def reconcile(self, runtime, guild):
        if not runtime.settings.discord_mail_channel_id or not runtime.allowed_role_ids:
            return
        for item in await runtime.reddit.mail_signals():
            cid, event, at = item.get("cid"), item.get("event"), item.get("at")
            if (not all(isinstance(x, str) and re.fullmatch("[a-zA-Z0-9]{1,32}",x) for x in (cid,event))
                    or type(at) is not int or not 0 <= time.time() - at/1000 <= 3600):
                continue
            if item.get("answered") is True:
                old = await self.bot.store.mail_card(runtime.setup_id,cid)
                if old and not old["answered"] and old["event"] == event:
                    await self.answered(runtime,guild,cid,event)
            elif item.get("answered") is False:
                created = datetime.fromtimestamp(at/1000, timezone.utc)
                await self.publish(runtime,guild,cid,event,discord.utils.time_snowflake(created),created)

    async def publish(self, runtime, guild, cid, event, source, created):
        cfg = runtime.settings
        sub = cfg.reddit_subreddit
        channel = guild.get_channel(cfg.discord_mail_channel_id)
        if not (channel and runtime.allowed_role_ids and cfg.reddit_mod_accounts and
                hasattr(runtime.reddit, "inbox")) or channel.permissions_for(guild.default_role).view_channel:
            logger.warning("Mail cards need a private channel and linked moderators")
            return False
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or (old["event"] != event and source > old["source"]):
                # Keep a burst of followups on one card. A reply after a
                # decision or a long silence gets a new spot in the queue.
                recent = old and not old["answered"] and old["changed"] > time.time() - 900
                card = channel.get_partial_message(old["card"]) if recent else None
                data = discord.Embed(title="New modmail" if not recent else "New reply in modmail",
                                     description=f"r/{sub} • Open privately to read and reply.",
                                     timestamp=created, colour=discord.Colour.blurple())
                if card:
                    try:
                        await card.edit(embed=data, view=self.view())
                    except discord.NotFound:
                        card = None
                if not card:
                    card = await channel.send(embed=data, view=self.view(), silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                await self.bot.store.save_mail_card(runtime.setup_id, cid, event, source, card.id)
        return True

    async def answered(self, runtime, guild, cid, previous_event):
        if not guild or not previous_event:
            return
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or old["event"] != previous_event:
                return
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            if channel:
                card = channel.get_partial_message(old["card"])
                data = discord.Embed(title="Replied", description=f"r/{runtime.settings.reddit_subreddit}",
                                     colour=discord.Colour.green())
                await card.edit(embed=data, view=self.view())
                await self.bot.store.mark_mail_answered(runtime.setup_id, cid, previous_event)
