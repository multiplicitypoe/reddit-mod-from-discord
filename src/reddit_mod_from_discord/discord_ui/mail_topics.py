"""One inbox entry per conversation. Chat is internal. Only explicit reply actions reach the member."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re

import discord

from .mail import plain, resolve
from .mail_plan import moderator_application
from . import mail_format

log = logging.getLogger(__name__)
SAFE = discord.AllowedMentions.none()
NOTE_FIELD = "Private note · mods only"


def location(interaction, parent):
    """A thread must be attached to this inbox. Its starter is also the thread ID."""
    if interaction.channel_id == parent:
        return parent
    ch = getattr(interaction, "channel", None)
    return (
        ch.parent_id
        if isinstance(ch, discord.Thread) and ch.parent_id == parent
        else None
    )


def chunks(text):
    body = mail_format.display(text) or "(empty message)"
    while body:
        end = len(body.encode("utf-16-le")[:3300].decode("utf-16-le", errors="ignore"))
        if len(body) > end:
            # Keep paragraphs, then sentences, then words together. Never
            # sever a link that would fit on its own line in the next message.
            for boundary in ("\n\n","\n",". "," "):
                idx=body.rfind(boundary,0,end)
                if idx >= end//2:
                    end=idx+(1 if boundary==". " else 0)
                    break
            else:
                space=max(body.rfind(" ",0,end),body.rfind("\n",0,end))
                if space>0 and re.match(r"<?https?://",body[space+1:]):
                    end=space
        yield body[:end]
        body = body[end:].lstrip()


def identity(m):
    # Include time for both sides, even for repeated canned replies.
    return hashlib.sha256(repr((m["mod"],m.get("date"),m["text"].strip())).encode()).hexdigest()


def changes(messages, tail):
    if not tail or not messages:
        return messages
    for index in reversed(range(len(messages))):
        if identity(messages[index]) == tail:
            return messages[index+1:]
    # Older markers and immediate local echoes lack a mod timestamp. Only
    # trust an unambiguous match. Never skip a new member turn on a collision.
    legacy=[i for i,m in enumerate(messages) if m["mod"] and identity(dict(m,date=None))==tail]
    if len(legacy)==1:
        return messages[legacy[0]+1:]
    # A removed or edited marker can leave more than one message outstanding.
    # Show the entire last turn together rather than only its last line.
    start=len(messages)-1
    while start and messages[start-1]["mod"]==messages[-1]["mod"]:
        start-=1
    return messages[start:]


class Inbox(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open cases", custom_id="mail:pending")
    async def pending(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await show_pending(interaction, 0)


async def show_pending(interaction, page):
    from .mail_cards import private_inbox

    parent = interaction.channel
    guild = interaction.guild
    bot = interaction.client
    rows = []
    for rt in bot._get_runtimes_for_guild(interaction.guild_id):
        cfg = rt.settings
        if (
            cfg.discord_mail_channel_id != parent.id
            or resolve(bot, interaction, cfg.reddit_subreddit, interaction.user.id)
            is not rt
            or not await private_inbox(parent, rt, guild, bot.user.id)
        ):
            continue
        rows.extend(
            (r["changed"], r["card"], cfg.reddit_subreddit)
            for r in await bot.store.tracked_mail(rt.setup_id)
            if not r["answered"] and r["revision"]
        )
    rows.sort()
    page = max(0, min(page, (len(rows) - 1) // 8))
    async def line(at,mid,sub):
        link = f"https://discord.com/channels/{guild.id}/{parent.id}/{mid}"
        label = "Open case"
        try:
            message = await parent.fetch_message(mid)
            if message.author.id != bot.user.id or not message.embeds:
                return f"**r/{sub}** · <t:{int(at)}:R> · Case link unavailable."
            embed = message.embeds[0]
            label = (embed.title or label)[:85].replace("[", "(").replace("]", ")")
            if (embed.url or "").startswith(
                f"https://discord.com/channels/{guild.id}/{mid}/"
            ):
                link = embed.url
        except discord.NotFound:
            room=await owned_room(parent,mid)
            if room is None:
                return f"**r/{sub}** · <t:{int(at)}:R> · Case link unavailable."
            label=room.name
            link=f"https://discord.com/channels/{guild.id}/{mid}"
        except discord.HTTPException:
            return f"**r/{sub}** · <t:{int(at)}:R> · Couldn’t load this case. Refresh the list."
        return f"**r/{sub}** · <t:{int(at)}:R>\n[{label}]({link})"
    page_rows=rows[page * 8 : page * 8 + 8]
    lines=[v for v in await asyncio.gather(*(line(*row) for row in page_rows)) if v]
    inbox = discord.Embed(
        title=f"Needs attention · {len(rows)}",
        description="\n\n".join(lines) or "All caught up.",
    )
    inbox.set_footer(
        text=f"Tracked conversations from the last 14 days · Oldest first · Page {page + 1}"
    )
    view = discord.ui.View(timeout=300)
    for step, title in ((-1, "Previous"), (1, "Next")):
        if 0 <= (page + step) * 8 < len(rows):
            button = discord.ui.Button(label=title)

            async def go(click, dest=page + step):
                await click.response.defer()
                await show_pending(click, dest)

            button.callback = go
            view.add_item(button)
    await interaction.edit_original_response(
        embed=inbox, view=view if view.children else None, allowed_mentions=SAFE
    )


def status_style(status):
    if "Closed" in status:
        return "✅", discord.Colour.green(), status
    if status == "Awaiting reply":
        return "🟠", discord.Colour.orange(), "Needs a reply"
    if "Replied" in status and "unconfirmed" not in status:
        return "⏳", discord.Colour.blue(), "Waiting for member"
    return "🔎", discord.Colour.gold(), status


def compact(data, room, sub, status, panel):
    link = f"https://discord.com/channels/{room.guild.id}/{room.id}/{panel}"
    icon, colour, label = status_style(status)
    entry = discord.Embed(
        title=(data.title or "Modmail")[:160], url=link, colour=colour
    )
    if status == "Awaiting reply":
        fields = {field.name for field in data.fields}
        if "Why unban" in fields:
            label = "Review unban"
        elif NOTE_FIELD in fields and "Suggested reply" in fields:
            label = "Reply + private note"
        elif NOTE_FIELD in fields:
            label = "Note + close"
        elif "Reply after approval" in fields:
            label = "Review approval"
        elif "Suggested reply" in fields:
            label = "Reply drafted"
        else:
            label = "Needs a decision"
    entry.set_author(name=f"{icon}  {label}  •  r/{sub}")
    if status=="Awaiting reply":
        reason = next((f.value for f in data.fields if f.name in ("Mod note","Why unban")), "")
        if reason:
            summary=" ".join(re.sub(r"\[([^]]+)\]\(https?://[^)]+\)",r"\1",reason).split())
            # A complete first sentence beats a checklist cut off mid-word.
            first = re.split(r"(?<=[.!?]) +",summary,1)[0]
            entry.description=summary if len(summary)<=150 else first if 42<=len(first)<=150 else summary[:149].rsplit(" ",1)[0]+"…"
    view = Inbox()
    view.add_item(discord.ui.Button(label="Open thread", url=link))
    return entry, view


def mirroring(bot):
    return os.getenv("DISCORD_MAIL_MIRROR") == "1" and bot.intents.message_content


def analysis(data, mirror=False):
    # The conversation itself appears above, once. Keep editable alternatives
    # separate from action-dependent drafts so a reply cannot claim a restore.
    card = discord.Embed(colour=data.colour)
    card.set_author(name=data.author.name)
    if data.url:
        card.url = data.url
        card.title = "Reddit modmail ↗"
    fields = [f for f in data.fields if f.name != "Last team reply"]

    def order(f):
        if f.name in ("Mod note", "Why unban"):
            return 0
        if f.name==NOTE_FIELD:
            return 1
        if "reply" in f.name.lower():
            return 3
        return 2

    seen=set()
    for field in sorted(fields, key=order):
        if (field.name,field.value) in seen:
            continue
        seen.add((field.name,field.value))
        title="Recommendation" if field.name=="Mod note" else field.name
        card.add_field(name=title, value=field.value, inline=False)
    if not fields:
        card.description = "This conversation is read only."
    if "Some messages are hidden" in (data.description or "") and not any(
        f.name == "Private note saved" for f in fields
    ):
        card.add_field(
            name="Private notes",
            value="Tap Reddit modmail above for earlier notes.",
            inline=False,
        )
    if data.footer.text and "Approved" in data.footer.text:
        card.add_field(name="Status",value=data.footer.text,inline=False)
    if mirror:
        card.set_footer(
            text="Chat saves as private notes on Reddit. ✅ means saved."
        )
    else:
        card.set_footer(
            text="Chat here is private. Only replies reach the member."
        )
    return card


def controls(view):
    children=list(view.children)
    view.clear_items()
    # A verified ban makes unban available. It needn't be the main action.
    secondary_unban=any(getattr(c,"op","")=="unban" and c.item.style==discord.ButtonStyle.secondary for c in children)
    has_action=any(getattr(c,"op","")=="restore" or
                   (getattr(c,"op","")=="unban" and not secondary_unban) for c in children)
    if secondary_unban:
        children.sort(key=lambda c: 0 if getattr(c,"op","")=="explain" and
                      c.item.style==discord.ButtonStyle.primary else 1)
    for button in children:
        item = getattr(button,"item",button)
        label=getattr(item,"label",None)
        if label in ("Reply","Custom reply"):
            item.label="Reply…"
        elif label in ("Custom reply + close","Reply + close"):
            item.label="Reply + close…"
        elif label in ("Private note","Note + close","Approve + reply + close","Unban + reply + close"):
            item.label=label+"…"
        if getattr(button, "custom_id", None) == "inbox:open":
            continue
        op=getattr(button,"op",None)
        if isinstance(item,discord.ui.Select):
            item.row=3 if has_action or secondary_unban else 2
        elif op=="noteclose" and item.style==discord.ButtonStyle.primary:
            item.row=0
        elif op in ("note","noteclose"):
            item.row=2 if has_action else 1
        elif op in ("follow","archive","waitnote","reopen","restore","approve"):
            item.row=0
        elif op=="unban":
            item.row=2 if secondary_unban else 0
        elif label:
            item.row=1 if has_action else 0
        view.add_item(button)
    return view if view.children else None


async def room_for(parent, starter):
    guild = parent.guild
    room = guild.get_thread(starter)
    if room is None:
        try:
            room = await guild.fetch_channel(starter)
        except discord.NotFound:
            return None
    if (
        not isinstance(room, discord.Thread)
        or room.parent_id != parent.id
        or room.id != starter
        or room.guild.id != guild.id
        or room.locked
    ):
        raise ValueError("invalid inbox thread")
    return room


async def owned_room(parent,starter):
    room=await room_for(parent,starter)
    if room and room.owner_id==parent.guild.me.id:
        return room
    return None


async def archive_room(parent, room):
    """A failed Discord archive must never trigger another Reddit action."""
    if (not isinstance(room, discord.Thread) or room.parent_id != parent.id
            or room.guild.id != parent.guild.id or room.owner_id != parent.guild.me.id
            or room.locked or room.archived):
        return False
    try:
        await room.edit(archived=True)
    except discord.HTTPException as exc:
        log.warning("Inbox thread archive deferred (%s)", exc.status)
        return False
    return True


async def current_message(store,setup,cid,parent,mid):
    """A Discord thread can outlive the message it was started from."""
    try:
        return await parent.fetch_message(mid)
    except discord.NotFound:
        saved=await store.mail_topic(setup,cid)
        if not saved or saved["starter"]!=mid or not saved["panel"]:
            raise
        room=await owned_room(parent,mid)
        if not room:
            raise
        return await room.fetch_message(saved["panel"])


async def recover_echo(room, panel, msg, part, bot_id):
    """A Discord send can succeed before its local checkpoint commits."""
    if not panel or not msg["mod"] or not isinstance(room,discord.Thread):
        return None
    # Never merge two genuine replies, even with identical wording. Only the
    # first bot transcript after the last action panel can be its local echo.
    async for prior in room.history(limit=8,after=discord.Object(id=panel),oldest_first=True):
        if prior.author.id!=bot_id:
            continue
        heading, _, text=prior.content.partition("\n>>> ")
        if not heading.startswith(("**Mod ·","**Mod team","**Mod bot")) or text!=part:
            return None
        if msg.get("date"):
            stamp=discord.utils.parse_time(msg["date"])
            if not stamp or abs((prior.created_at-stamp).total_seconds())>90:
                return None
        return prior
    return None


async def render(
    store,
    setup,
    cid,
    parent,
    thread,
    data,
    view,
    *,
    outcome=None,
    body=None,
    actor=None,
    update=False,
    bump=False,
    mirror=False,
    community=None,
):
    """Called under the per-inbox lock, after a fresh visibility and owner check."""
    saved = await store.mail_topic(setup, cid)
    missing=False
    if saved:
        try:
            root = await parent.fetch_message(saved["starter"])
        except discord.NotFound:
            room=await owned_room(parent,saved["starter"])
            if not room:
                raise
            root=parent.get_partial_message(room.id)
            missing=True
        else:
            if root.author.id != parent.guild.me.id:
                raise ValueError("wrong inbox author")
            room = await room_for(parent, root.id)
    else:
        # The title describes the case. Do not put member names or untrusted
        # subjects in channel names, which appear outside the message list.
        root = await parent.send(
            embed=discord.Embed(title="Opening conversation…"),
            silent=True,
            allowed_mentions=SAFE,
        )
        await store.set_topic(setup, cid, root.id)
        room = None
    sub = community or (data.author.name or "").split(" ")[0].removeprefix("r/") or setup
    if room is None:
        if moderator_application(thread):
            category = "Mod application"
        else:
            category = "Appeal" if thread.get("appealInfo") else "Removal" if thread.get("context") else "Question"
        try:
            room = await root.create_thread(
                name=f"r/{sub} · {category} {str(root.id)[-6:]}",
                auto_archive_duration=1440,
            )
        except discord.HTTPException:
            await root.edit(
                embed=discord.Embed(
                    title="Couldn’t open the thread · View modmail on Reddit",
                    url=data.url,
                ),
                allowed_mentions=SAFE,
            )
            raise
        if room.parent_id != parent.id or room.id != root.id:
            raise ValueError("wrong thread")
    if room.archived:
        await room.edit(archived=False)
    old = saved["panel"] if saved else None
    tail = saved["tail"] if saved else None
    pending = changes(thread["messages"], tail)
    if body and (
        not thread["messages"][-1]["mod"]
        or body.strip() != thread["messages"][-1]["text"].strip()
    ):
        pending = [*pending, {"mod": True, "text": body, "moderator":actor}]
    elif body and actor and pending:
        pending = [*pending[:-1],dict(pending[-1],moderator=actor)]
    first = None
    latest_turn = None
    for msg in pending:
        if msg["mod"]:
            latest_turn = None
        speaker = mail_format.speaker(msg)
        for i, part in enumerate(chunks(mail_format.compact_notice(msg))):
            heading = speaker + (" continued" if i else "")
            if not i and not msg["mod"]:
                heading += " · u/" + plain(thread["member"])[:32]
            if not i and msg.get("mod") and not msg.get("date") and body:
                # Local echo after a confirmed submission. Do not change the
                # identity token, which Reddit supplies on the next read.
                heading += " · " + discord.utils.format_dt(discord.utils.utcnow(),style="R")
            if msg.get("date") and not i:
                try:
                    stamp = discord.utils.parse_time(msg["date"])
                    heading += " · " + discord.utils.format_dt(stamp, style="R")
                except (ValueError, TypeError):
                    pass
            sent=None
            if not first and old and msg["mod"]:
                sent=await recover_echo(room,old,msg,part,parent.guild.me.id)
            if not sent:
                sent = await room.send(
                    content=f"**{heading}**\n>>> {part}",
                    allowed_mentions=SAFE,
                    suppress_embeds=True,
                    silent=True,
                )
            if not first:
                first = sent.id
            if not msg["mod"] and latest_turn is None:
                latest_turn = sent.id
        tail = identity(msg)
        await store.set_topic(setup, cid, root.id, old, tail)
    status = outcome or ("Awaiting reply" if thread.get("canReply") else "Read only")
    if outcome:
        panel = discord.Embed(
            description="**" + outcome + "**", colour=status_style(outcome)[1]
        )
        panel.set_footer(text="Chat saves as private notes on Reddit. ✅ means saved."
                          if mirror and not thread.get("archived") and "Closed" not in status
                          else "Chat stays in Discord.")
        # Keep links on the receipt. Never leave a stale draft or a suggested action.
        if data.url:
            panel.url=data.url
            panel.title="Reddit modmail ↗"
        seen_links=set()
        for field in data.fields:
            if field.name in ("Approved post","Related item") and field.value not in seen_links:
                seen_links.add(field.value)
                panel.add_field(name=field.name,value=field.value,inline=False)
        if old and isinstance(room,discord.Thread):
            try:
                previous=await room.fetch_message(old)
                if previous.author.id==parent.guild.me.id and previous.embeds:
                    for field in previous.embeds[0].fields:
                        if field.name.startswith("Earlier link") and len(panel)+len(field.value)<5000:
                            link=field.value.splitlines()[0]
                            if link not in seen_links:
                                seen_links.add(link)
                                panel.add_field(name="Earlier link",value=link,inline=False)
            except discord.HTTPException:
                pass
    else:
        panel = analysis(data, mirror)
    buttons = controls(view)
    if old and (outcome or update) and not first:
        target = room.get_partial_message(old)
        try:
            await target.edit(embeds=[panel], view=buttons, allowed_mentions=SAFE)
        except discord.NotFound:
            target = await room.send(
                embed=panel, view=buttons, allowed_mentions=SAFE, silent=True
            )
            await store.set_topic(setup, cid, root.id, target.id, tail)
    else:
        target = await room.send(
            embed=panel, view=buttons, allowed_mentions=SAFE, silent=True
        )
        await store.set_topic(setup, cid, root.id, target.id, tail)
        if old and old!=target.id:
            # Retire only the superseded bot panel, after its replacement is
            # durable. Member messages and moderator discussion stay intact.
            try:
                previous=await room.fetch_message(old)
                if previous.author.id==parent.guild.me.id and previous.embeds and not getattr(previous,"content",None):
                    await previous.delete()
            except discord.HTTPException:
                log.warning("Previous inbox panel unavailable")
    if thread.get("archived") and "Closed" not in status:
        status += " · Closed"
    jump_id = latest_turn or first or target.id
    if update and not first and not outcome and not missing and root.embeds:
        prev = root.embeds[0].url or ""
        prefix = f"https://discord.com/channels/{room.guild.id}/{room.id}/"
        if prev.startswith(prefix) and prev[len(prefix):].isdigit():
            jump_id = int(prev[len(prefix):])
        # A pre-existing root may jump to a long ban notice or to the controls.
        # On refresh, anchor the link to the first part of the current member turn.
        if isinstance(room, discord.Thread) and old:
            try:
                async for message in room.history(limit=36, before=discord.Object(id=old)):
                    if message.author.id!=parent.guild.me.id:
                        continue
                    if message.content.startswith(("**Mod team", "**Mod ·")):
                        break
                    if message.content.startswith(("**Member ·", "**Member**")):
                        jump_id=message.id
            except discord.HTTPException:
                pass
    entry, jump = compact(data, room, sub, status, jump_id)
    if thread.get("member"):
        entry.set_footer(text="u/"+plain(thread["member"])[:32])
    if not missing:
        try:
            await root.edit(embeds=[entry], view=jump, allowed_mentions=SAFE)
        except discord.NotFound:
            missing=True
    notice = saved["notice"] if saved else None
    icon, _, label = status_style(status)
    if notice:
        try:
            previous = parent.get_partial_message(notice)
            await previous.edit(
                content=(f"↪ [Later reply · {entry.title[:100]}]({entry.url})" if bump and old and first else
                         f"{icon} [**{label}** · {entry.title[:100]}]({entry.url})"),
                allowed_mentions=SAFE,
                view=None if "Closed" in status else jump,
            )
        except discord.NotFound:
            notice=None
    if (bump and old and first) or (missing and not outcome and not notice):
        headline="New reply" if first else "Reopened"
        reminder = await parent.send(
            content=f"{icon} **{headline} · r/{sub}**  [{entry.title[:100]}]({entry.url})",
            allowed_mentions=SAFE,
            suppress_embeds=True,
            view=jump,
        )
        await store.topic_notice(setup, cid, reminder.id)
    # Discord closes the thread for writing. Finish the transcript, receipt
    # and inbox links first. A later member turn reuses and unarchives it.
    if outcome and (thread.get("archived") is True or "Closed" in outcome):
        await archive_room(parent, room)
    return root
