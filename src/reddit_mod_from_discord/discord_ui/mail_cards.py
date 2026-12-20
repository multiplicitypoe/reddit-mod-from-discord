"""Incoming conversations in the private moderator inbox."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from datetime import datetime, timezone

import discord

from ..acting import acting_discord_user
from .mail_plan import Plan, eligible_post, plan_for
from .mail_advice import recommend
from .mail import Reply, add_history, dispatch, plain, resolve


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


def inbox_embed(sub, thread, created, plan=None):
    subject = " ".join(plain(thread["subject"] or "(no subject)").split())
    data = discord.Embed(title=subject[:240], timestamp=created, colour=discord.Colour.blurple())
    data.set_author(name=f"r/{sub}  •  u/{plain(thread['member'])}")
    latest = thread["messages"][-1]
    body = " ".join(plain(latest["text"]).split())
    data.description = "> " + (body[:540]+"…" if len(body)>540 else body)
    for item in thread.get("context", [])[:2]:
        how = "Linked" if item["linked"] else "Possible match"
        post = item["id"].startswith("t3_")
        label = plain(item["label"])[:300] or "Read item"
        if post and re.fullmatch("t3_[a-z0-9]+",item["id"]):
            label = f"[{label}](https://redd.it/{item['id'][3:]})"
        elif item.get("path"):
            label = f"[{label}](https://www.reddit.com{item['path']})"
        reason = " · "+plain(item["filter"])[:120] if item.get("filter") else ""
        data.add_field(name=f'{how} • {item["status"]}', value=label+item.get("history","")+reason, inline=False)
    plan = plan or plan_for(thread)
    data.add_field(name="Mod note", value=plan.why, inline=False)
    if plan.draft:
        data.add_field(name="Reply if you approve" if plan.manual else "Suggested reply", value=plan.draft, inline=False)
    note = ("Approve alone leaves mail open" if plan.post else "Close archives without a reply" if plan.close
            else "Edit before sending" if plan.draft else "Awaiting reply" if thread["canReply"] else "Read only")
    data.set_footer(text=note)
    return data, plan.draft


def binding(thread,plan):
    item_state = [(x["id"],x.get("filter"),x.get("history")) for x in thread.get("context",[])]
    action = plan.post or ("close" if plan.close else "reply")
    return action + "/" + hashlib.sha256(repr(item_state).encode()).hexdigest()[:20]


def fingerprint(cid, revision, draft, decision=None):
    if decision:
        return hashlib.sha256(repr((cid,revision,draft,decision)).encode()).hexdigest()[:20]
    return hashlib.sha256(repr((cid,revision,draft)).encode()).hexdigest()[:20]


class Decision(discord.ui.DynamicItem[discord.ui.Button],
               template=r"case:(?P<op>close|approve|explain|restore):(?P<tag>[0-9a-f]{20})"):
    def __init__(self, op, tag):
        label = {"close":"Close", "approve":"Approve", "explain":"Reply + close",
                 "restore":"Approve + reply + close"}[op]
        style = discord.ButtonStyle.success if op in ("approve","restore") else discord.ButtonStyle.primary
        super().__init__(discord.ui.Button(label=label,style=style,custom_id=f"case:{op}:{tag}",row=0))
        self.op, self.tag = op, tag

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["op"], match["tag"])

    async def callback(self, interaction):
        await interaction.client.mail_cards.decide(interaction, self.op, self.tag)


class DecisionReply(discord.ui.Modal):
    def __init__(self, cards, owner, mid, op, tag, draft):
        super().__init__(title="Approve, reply and close" if op=="restore" else "Reply and close", timeout=300)
        self.cards, self.owner, self.mid, self.op, self.tag = cards, owner, mid, op, tag
        self.body = discord.ui.TextInput(label="Submit sends as the mod team", max_length=1800,
                                         style=discord.TextStyle.paragraph,default=draft)
        self.add_item(self.body)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner or not self.body.value.strip():
            await interaction.response.send_message("Reopen the latest card.",ephemeral=True)
            return
        await self.cards.decide(interaction,self.op,self.tag,mid=self.mid,body=self.body.value.strip())


logger = logging.getLogger("reddit_mod_from_discord")
MARKER = re.compile(r"rmfd:mail1 (\w+) ([a-z0-9]{1,32}) ([a-z0-9]{1,32})", re.ASCII | re.I)


class MailCards:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()

    def view(self, *, reply=True, draft=True, plan=None, tag=None):
        view = discord.ui.View(timeout=None)
        actions = plan and (plan.post or plan.close)
        if actions:
            for op in (("approve","restore") if plan.post else ("close","explain")):
                button = Decision(op,tag)
                if plan.manual:
                    button.item.style=discord.ButtonStyle.secondary
                view.add_item(button)
        if reply:
            button = discord.ui.Button(label="Reply", custom_id="inbox:reply", row=1 if actions else 0)
            button.callback = self.compose
            view.add_item(button)
            if draft and not actions:
                button = discord.ui.Button(label="Edit suggestion", custom_id="inbox:draft")
                button.callback = self.compose
                view.add_item(button)
        button = discord.ui.Button(label="Conversation", custom_id="inbox:open", row=1 if actions else 0)
        button.callback = self.open
        view.add_item(button)
        return view

    async def decide(self, interaction, op, tag, *, mid=None, body=None):
        owner = interaction.user.id
        modal = op in ("explain","restore") and body is None
        if not modal:
            await interaction.response.defer(ephemeral=True,thinking=True)
        if mid is None and interaction.message and interaction.message.author.id==self.bot.user.id:
            mid = interaction.message.id
        message = "This card changed or is unavailable. Open the latest conversation."
        try:
            for r in self.bot._get_runtimes_for_guild(interaction.guild_id or 0):
                cfg = r.settings
                if (not mid or interaction.channel_id != cfg.discord_mail_channel_id or
                        resolve(self.bot,interaction,cfg.reddit_subreddit,owner) is not r):
                    continue
                cid = await self.bot.store.mail_for_card(r.setup_id,mid)
                row = await self.bot.store.mail_card(r.setup_id,cid) if cid else None
                if (not row or row["card"] != mid or row["answered"] or not row["revision"] or
                        fingerprint(cid,row["revision"],row["suggestion"],row["decision"]) != tag):
                    continue
                if modal:
                    await interaction.response.send_modal(DecisionReply(self,owner,mid,op,tag,row["suggestion"]))
                    return
                token = acting_discord_user.set(owner)
                try:
                    message = await self.apply_decision(r,interaction.guild,cid,row,op,body)
                finally:
                    acting_discord_user.reset(token)
                break
        except Exception:
            logger.warning("Inbox action could not be confirmed")
            message = "Couldn’t verify the outcome. Check Conversation before retrying."
        send = interaction.response.send_message if modal else interaction.followup.send
        await send(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def apply_decision(self, runtime, guild, cid, row, op, body):
        thread = await runtime.reddit.open_mail(cid)
        await add_history(self.bot.store,runtime.setup_id,thread)
        approve = op in ("approve","restore")
        post = eligible_post(thread) if approve else None
        decision = row["decision"]
        if decision:
            valid = decision==binding(thread,Plan("",post=post,close=not approve)) and (not approve or bool(post))
        else:
            # Cards already on Discord used only the stored revision and draft.
            valid = bool(post and row["suggestion"] and row["suggestion"].endswith("https://redd.it/"+post[3:])) if approve else plan_for(thread).close
        if (not thread["canReply"] or thread["revision"] != row["revision"] or
                not valid or
                bool(body) != (op in ("restore","explain"))):
            return "The conversation or post changed. No action taken."
        result = await runtime.reddit.resolve_mail(cid, row["revision"], close=op!="approve",
                                                   body=body,post=post)
        done = [label for key,label in [("approved","Approved"),("sent","Replied"),("closed","Closed")]
                if result.get(key)]
        if not done:
            return "No action confirmed. Check the conversation before retrying."
        label = " · ".join(done)
        try:
            if result.get("sent") or result.get("closed"):
                await self.answered(runtime,guild,cid,row["event"],label)
                if not result.get("closed"):
                    return "Reply sent. Archive unconfirmed. Don’t resend."
            elif result.get("approved"):
                await self.refresh(runtime,guild,cid,row)
                label += ". Mail stays open."
        except Exception:
            label += ". Card refresh failed. Check Conversation."
        return label

    async def refresh(self,runtime,guild,cid,row):
        async with self.lock:
            current = await self.bot.store.mail_card(runtime.setup_id,cid)
            if not current or current["answered"] or current["revision"]!=row["revision"]:
                return
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            card = await channel.fetch_message(row["card"])
            data,view,revision,draft,decision = await self.content(runtime,guild,channel,cid,row["event"],card.embeds[0].timestamp)
            await card.edit(embed=data,view=view,allowed_mentions=discord.AllowedMentions.none())
            await self.bot.store.save_mail_card(runtime.setup_id,cid,row["event"],row["source"],row["card"],
                                                revision=revision,suggestion=draft,decision=decision)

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
        if thread.get("before") and thread["canReply"]:
            token = acting_discord_user.set(owner)
            try:
                previous = await runtime.reddit.open_mail(cid,before=thread["before"])
                if previous["revision"] != thread["revision"]:
                    return None
                thread["messages"][:0] = previous["messages"]
            finally:
                acting_discord_user.reset(token)
        plan = await recommend(runtime,self.bot.store,thread)
        if plan.draft and thread["canReply"]:
            # An automatic answer or a human reply may have arrived during assessment.
            token = acting_discord_user.set(owner)
            try:
                fresh = await runtime.reddit.open_mail(cid)
            finally:
                acting_discord_user.reset(token)
            if not fresh["canReply"] or fresh["revision"]!=thread["revision"]:
                return None
        embed, draft = inbox_embed(cfg.reddit_subreddit, thread, created, plan)
        decision = binding(thread,plan)
        revision = thread["revision"] if thread["canReply"] else None
        return embed, self.view(reply=bool(revision), draft=bool(draft), plan=plan,
                                tag=fingerprint(cid,revision,draft,decision)), revision, draft, decision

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
                data, view, revision, draft, decision = content
                if card:
                    try:
                        await card.edit(embed=data, view=view, allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        card = None
                if not card:
                    card = await channel.send(embed=data, view=view, silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                await self.bot.store.save_mail_card(runtime.setup_id, cid, event, source, card.id,
                                                    revision=revision, suggestion=draft,decision=decision)
        return True

    async def answered(self, runtime, guild, cid, previous_event, label="Replied"):
        if not guild or not previous_event:
            return
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or old["event"] != previous_event:
                return
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            if channel:
                card = channel.get_partial_message(old["card"])
                data = discord.Embed(title=label, description=f"r/{runtime.settings.reddit_subreddit}",
                                     colour=discord.Colour.green())
                await card.edit(embed=data, view=self.view(reply=False))
                await self.bot.store.mark_mail_answered(runtime.setup_id, cid, previous_event)
