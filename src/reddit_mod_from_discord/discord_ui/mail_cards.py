"""Incoming conversations in the private moderator inbox."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

import discord

from ..acting import acting_discord_user
from .mail import (ASK_LINK, Reply, add_history, dispatch, draft_for,
                   offer_link_request, plain, resolve)


async def private_inbox(channel, runtime, guild, bot_id):
    # Check every explicit viewer, including uncached member overwrites.
    if channel.permissions_for(guild.default_role).view_channel:
        return False
    if not getattr(channel, "_overwrites", None):
        return False
    for rule in channel._overwrites:
        if not rule.allow & discord.Permissions.view_channel.flag:
            continue
        if rule.is_role():
            role = guild.get_role(rule.id)
            if rule.id in runtime.allowed_role_ids:
                continue
            if role and getattr(role.tags, "bot_id", None) == bot_id:
                continue
        elif rule.id == bot_id or rule.id in runtime.settings.reddit_mod_accounts:
            continue
        elif str(rule.id) in os.environ.get("DISCORD_MAIL_BOT_VIEWERS", "").split(","):
            # Another moderation bot may have its own member overwrite.
            # Never accept a role, a human or an absent member here.
            if (await guild.fetch_member(rule.id)).bot:
                continue
        return False
    return True


def inbox_embed(sub, thread, created):
    subject = " ".join(plain(thread["subject"] or "(no subject)").split())
    data = discord.Embed(title=subject[:240], timestamp=created, colour=discord.Colour.blurple())
    data.set_author(name=f"r/{sub}  •  u/{plain(thread['member'])}")
    lines = []
    room = 3200
    for m in reversed(thread["messages"]):
        who = "Mod team" if m["mod"] else "Member"
        text = plain(m["text"]).replace("\n", "\n> ")
        block = f"**{who}**\n> {text}"
        if len(block) > room:
            if not lines:
                lines.append(block[:room] + "…")
            break
        lines.append(block)
        room -= len(block) + 2
    data.description = "\n\n".join(reversed(lines))
    for item in thread.get("context", [])[:2]:
        how = "Linked" if item["linked"] else "Possible match"
        kind = "post" if item["id"].startswith("t3_") else "comment"
        data.add_field(name=f'{how} • {kind} • {item["status"]}',
                       value=(plain(item["label"])[:450] + item.get("history", "")) or "No preview", inline=False)
    draft = None
    if thread["canReply"]:
        draft = draft_for(thread) or (ASK_LINK if offer_link_request(thread) else None)
    if draft:
        data.add_field(name="Suggested reply", value=draft, inline=False)
    data.set_footer(text="Edit before sending" if draft else "Awaiting reply" if thread["canReply"] else "Read only")
    return data, draft


logger = logging.getLogger("reddit_mod_from_discord")
MARKER = re.compile(r"rmfd:mail1 (\w+) ([a-z0-9]{1,32}) ([a-z0-9]{1,32})", re.ASCII | re.I)


class MailCards:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()

    def view(self, *, reply=True, draft=True):
        view = discord.ui.View(timeout=None)
        if reply:
            button = discord.ui.Button(label="Reply", custom_id="inbox:reply", style=discord.ButtonStyle.primary)
            button.callback = self.compose
            view.add_item(button)
            if draft:
                button = discord.ui.Button(label="Edit suggestion", custom_id="inbox:draft")
                button.callback = self.compose
                view.add_item(button)
        button = discord.ui.Button(label="Conversation", custom_id="inbox:open")
        button.callback = self.open
        view.add_item(button)
        return view

    async def compose(self, interaction):
        message = interaction.message
        if message and interaction.guild_id and message.author.id == self.bot.user.id:
            for runtime in self.bot._get_runtimes_for_guild(interaction.guild_id):
                sub = runtime.settings.reddit_subreddit
                owner = interaction.user.id
                if (interaction.channel_id != runtime.settings.discord_mail_channel_id or
                        resolve(self.bot, interaction, sub, owner) is not runtime):
                    continue
                cid = await self.bot.store.mail_for_card(runtime.setup_id, message.id)
                if not cid:
                    continue
                row = await self.bot.store.mail_card(runtime.setup_id, cid)
                if not row or row["card"] != message.id or row["answered"] or not row["revision"]:
                    break
                draft = row["suggestion"] if interaction.data["custom_id"] == "inbox:draft" else None
                await interaction.response.send_modal(Reply(self.bot, sub, owner, cid, row["revision"], draft))
                return
        await interaction.response.send_message("Open the latest conversation with your linked mod account.", ephemeral=True)

    async def content(self, runtime, guild, channel, cid, event, created):
        cfg = runtime.settings
        # The linked server owner authorizes the background read only. Submit
        # always checks the clicking moderator and current revision in Reddit.
        owner = guild.owner_id
        if (owner not in cfg.reddit_mod_accounts or not await private_inbox(channel, runtime, guild, self.bot.user.id)):
            return None
        member = await guild.fetch_member(owner)
        if not runtime.allowed_role_ids.intersection(r.id for r in member.roles):
            return None
        token = acting_discord_user.set(owner)
        try:
            thread = await runtime.reddit.open_mail(cid)
        finally:
            acting_discord_user.reset(token)
        if thread["id"] != cid or thread["revision"].split("/")[2] != event or not thread["messages"]:
            return None
        await add_history(self.bot.store, runtime.setup_id, thread)
        embed, draft = inbox_embed(cfg.reddit_subreddit, thread, created)
        revision = thread["revision"] if thread["canReply"] else None
        return embed, self.view(reply=bool(revision), draft=bool(draft)), revision, draft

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
                try:
                    content = await self.content(runtime, guild, channel, cid, event, created)
                except Exception:
                    logger.warning("Private inbox read failed")
                    return False
                if not content:
                    return False
                data, view, revision, draft = content
                if card:
                    try:
                        await card.edit(embed=data, view=view, allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        card = None
                if not card:
                    card = await channel.send(embed=data, view=view, silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                await self.bot.store.save_mail_card(runtime.setup_id, cid, event, source, card.id,
                                                    revision=revision, suggestion=draft)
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
                await card.edit(embed=data, view=self.view(reply=False))
                await self.bot.store.mark_mail_answered(runtime.setup_id, cid, previous_event)
