"""Private modmail. A channel role alone never grants access to mail."""
from __future__ import annotations

import re
import os
import logging
import time
from datetime import datetime, timezone
from .. import mail_metrics
from typing import Any

import discord
from discord import app_commands

from reddit_mod_from_discord.acting import acting_discord_user, pressed
from reddit_mod_from_discord.discord_ui.held import _ACTION

DENIED = "You need the configured mod channel, a mod role and a linked Reddit account with mail permission."
UNCERTAIN = "Couldn’t confirm delivery. Check the latest message on Reddit before retrying."
PRIVATE = dict(ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)


def resolve(bot, interaction, sub: str, owner: int, *, starter=None):
    member = interaction.user
    if not isinstance(member, discord.Member) or member.id != owner or not interaction.guild_id:
        return None
    channel_id=interaction.channel_id
    if starter and isinstance(getattr(interaction,"channel",None),discord.Thread):
        if channel_id!=starter:
            return None
        channel_id=interaction.channel.parent_id
    roles = {r.id for r in member.roles}
    matches = [r for r in bot._get_runtimes_for_guild(interaction.guild_id)
               if r.settings.reddit_subreddit.casefold() == sub.casefold()
               and channel_id and channel_id in (
                   r.settings.discord_mod_channel_id, getattr(r.settings, "discord_mail_channel_id", None))
               and r.allowed_role_ids.intersection(roles) and r.settings.reddit_mod_accounts.get(owner)
               and hasattr(r.reddit, "inbox")]
    return matches[0] if len(matches) == 1 else None


def plain(value: str) -> str:
    # Keep quoted user content separate from controls. Disable link previews and pings.
    text = re.sub(r"[\x00-\x09\x0b-\x1f\u202a-\u202e\u2066-\u2069]", "", value)
    return discord.utils.escape_markdown(text.replace("@", "@\u200b").replace("<", "‹"), ignore_links=False)


REPUTATION_HOLD = "held by Reddit’s reputation filter"


_NOTICE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC - (?!u/)[^\n]+: sent the removal notice(?: · Rule (\d{1,2}[a-z]?))?", re.I)


async def removal_rule(store, setup, item, member, latest):
    """Look up the completed notice for this item, never a suggested rule."""
    if not member or item.get("differentAuthor") or item.get("status")!="removed":
        return
    try:
        channel, message, handled = await store.get_alert_message(item["id"],setup)
        if not handled or not channel or not message:
            return
        record = await store.get_view(message)
        if not record or record.channel_id != channel:
            return
        post = record.payload
        if (post.get("setup_id")!=setup or post.get("fullname")!=item["id"]
                or (post.get("author") or "").casefold()!=member.casefold()
                or not post.get("handled") or not post.get("removed") or post.get("approved")
                or post.get("removed_by_category")!="moderator"):
            return
        for line in reversed(post.get("action_log",[])):
            if match := _NOTICE.fullmatch(line):
                # Log entries arrive out of order. Never bind an earlier receipt
                # to an item removed again after a reversal.
                if match[2] and latest[:16] <= match[1]:
                    return match[2].lower(),match[1]
                return
    except Exception as exc:
        logging.getLogger(__name__).info("Queue notice lookup unavailable (%s)",type(exc).__name__)


# Writing a modmail takes a while. An approval this close before one likely happened mid-draft.
_WRITING_MIN = 15


def _minutes(n):
    n = abs(n)
    value, unit = (n, "minute") if n < 60 else (n // 60, "hour") if n < 2880 else (n // 1440, "day")
    return f"{value} {unit}" + ("s" if value != 1 else "")


def order_events(thread, item, events):
    """Place an item's removals and approvals around the member's latest message."""
    for key in ("timeline", "approved_after"):
        item.pop(key, None)
    wrote = next((m.get("date") for m in reversed(thread.get("messages", [])) if not m["mod"]), None)
    try:
        wrote = datetime.fromisoformat(wrote.replace("Z", "+00:00")).astimezone(timezone.utc).replace(second=0, microsecond=0)
        gaps = [(round((datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc) - wrote).total_seconds() / 60), label)
                for stamp, label in events]
    except (AttributeError, TypeError, ValueError):
        return
    item["timeline"] = [label + (" the same minute they wrote" if not gap else
                                 f" {_minutes(gap)} {'after' if gap > 0 else 'before'} they wrote") for gap, label in gaps[-3:]]
    if len(gaps) > 1 and gaps[-1][1] == "approved" and gaps[-2][1] != "approved":
        if gaps[-2][0] <= 0 and gaps[-1][0] >= -_WRITING_MIN:
            item["approved_after"] = gaps[-1][0]


async def add_history(store, setup: str, thread: dict) -> None:
    # Check a pattern across the sender's own local activity even when a
    # follow-up says only "why here?". Never turn a sample into an action.
    thread.pop("visibility",None)
    sample = {x['id']:x['path'] for x in (thread.get('visibilitySample') or [])[:20]
              if isinstance(x,dict) and x.get("id") and x.get("path")}
    checked=[]
    evasion=False
    # Reddit returns recent items as a map. Order can change on every read.
    for name in sorted(sample, key=lambda n:(len(n), n), reverse=True):
        if not re.fullmatch(r"t[13]_[a-z0-9]{1,16}",name):
            continue
        try:
            logs=await store.list_modlog_entries(setup,name,limit=25)
        except Exception:
            continue
        for line in reversed(logs):
            match=_ACTION.fullmatch(line)
            if not match:
                continue
            actor,action,reason=match.groups()
            if action not in ("approvelink","approvecomment","removelink","removecomment","spamlink","spamcomment"):
                continue
            if (actor.casefold()=="automoderator" and action in ("removelink","removecomment")
                    and PRIVATE_SIGNAL.search(reason or "")):
                checked.append(name)
                evasion |= bool(re.search(r"(?i)ban[ -]?evasi",reason or ""))
            break
    if checked:
        thread["visibility"]={"total":len(sample),"ids":checked, "paths":sample, "evasion":evasion}
    for item in thread.get("context", []):
        try:
            rows = await store.list_modlog_entries(setup, item["id"], limit=25)
        except Exception:
            continue
        decisions = []
        events = []
        item.pop("removal_rule",None)
        item.pop("notice_minute",None)
        latest = None
        for line in rows:
            match = _ACTION.fullmatch(line)
            if not match:
                continue
            actor, action, reason = match.groups()
            if action in ("addremovalreason","removelink","removecomment","spamlink","spamcomment"):
                latest = None if action.startswith("spam") else line
            if action == "addremovalreason" and actor.casefold() not in ("automoderator","reddit"):
                # The numeric reason is not an explanation. A later decision
                # supersedes the filter even when its removal log is missing.
                item.pop("filter", None)
                item.pop("previous_filter", None)
                decisions.append("removal reason added")
                continue
            if action in ("lock","unlock"):
                if action=="lock" and actor.casefold() in os.getenv("MAIL_AUTOMATIC_LOCK_ACCOUNTS","").casefold().split(","):
                    item["auto_lock"]=True
                else:
                    item.pop("auto_lock",None)
                continue
            if action in {"approvecomment", "approvelink"}:
                label = "approved"
            elif action in {"removelink", "removecomment", "spamlink", "spamcomment"}:
                label = "removed"
            else:
                continue
            if (actor.casefold() == "reddit" and action == "removelink"
                    and (reason or "").casefold() == "reputation filter"):
                label = REPUTATION_HOLD
            elif actor.lower() in ("automoderator", "reddit"):
                label = f"{actor} {label}"
            if action in ("removelink","removecomment") and actor.lower() == "automoderator" and not decisions:
                item["filter"] = reason
            else:
                item.pop("filter", None)
            if action in ("removelink","removecomment") and actor.lower()=="automoderator" and reason:
                item["previous_filter"]=reason
            decisions.append(label)
            events.append((line[:16], label))
        order_events(thread, item, events)
        if decisions:
            if latest and decisions[-1] in ("removed","removal reason added"):
                if receipt := await removal_rule(store,setup,item,thread.get("member"),latest):
                    rule,item["notice_minute"] = receipt
                    item["removal_rule"] = rule
                    decisions[-1] = "removed under Rule "+rule
            item["history"] = " • Log: " + " → ".join(decisions[-2:])


PRIVATE_SIGNAL = re.compile(
    r"(?i)\b(?:ban[ -]?eva(?:sion|d\w*)|evad\w* (?:a |the |your )?ban|shadow[ -]?ban\w*|"
    r"linked accounts?|device (?:id|fingerprint)|high[ -]confidence (?:match|flag))\b"
)


ASK_LINK = "Hey, could you send a link to the post or comment so we can check what happened?"
SENSITIVE = re.compile(r"(?i)\b(?:appeal\w*|ban(?:ned|s)?|muted?|threat\w*|reports?|scams?|harass\w*|dox\w*|abuse|spam|suspend\w*)\b")


def offer_link_request(thread: dict) -> bool:
    """Optional shortcut only. Never supply an inferred item in a member reply."""
    if not thread.get("single") or not thread.get("canReply") or not thread.get("messages"):
        return False
    text = (thread["subject"] or "") + " " + thread["messages"][-1]["text"]
    if len(text) >= 4000 or SENSITIVE.search(text) or re.search(r"(?i)https?[:/]|www\.|reddit\.|redd\.it|/comments/|/r/", text):
        return False
    if thread.get("context"):
        return False
    return bool(re.search(r"(?i)\b(?:posts?|comments?)\b", text) and
                re.search(r"(?i)\b(?:removed?|removal|hidden|deleted|filter(?:ed)?|disappeared|visible|showing|approved?|approval)\b", text))


def draft_for(thread: dict) -> str | None:
    if not thread.get("single"):
        return None
    body = thread["messages"][-1]["text"]
    subject = thread["subject"] or ""
    context = thread.get("context", [])
    if SENSITIVE.search(subject + " " + body) or len(body) >= 4000:
        return None
    if len(context) == 1 and context[0]["linked"]:
        item = context[0]
        # Only use exact member links and neutral status text. A guessed match
        # or ambiguous request should never prefill a decision.
        if len(re.findall(r"(?i)https?://", subject + " " + body)) != 1:
            return None
        if item["status"] == "approved" and item["id"].startswith("t3_"):
            return "Hey! That post’s approved now. Let us know if you still can’t see it."
        if item["status"] == "filtered" and item["id"].startswith("t3_"):
            return "Hey! A filter caught that post. It’s still in our queue."
    if context or "http" in subject.lower():
        return None
    return suggestion(body)


def suggestion(text: str) -> str | None:
    # A narrow editable prompt, never an automatic decision about the content.
    if re.fullmatch(r"(?i)\s*(?:hi[,! ]+)?(?:why (?:was|is) my (?:post|comment) (?:removed|hidden)|"
                    r"my (?:post|comment) (?:was removed|is hidden|isn't showing up))[?.! ]*", text):
        return ASK_LINK
    return None


async def full_thread(client, conversation):
    thread = await client.open_mail(conversation)
    while thread.get("before"):
        earlier = await client.open_mail(conversation, before=thread["before"])
        if earlier["revision"] != thread["revision"] or (earlier.get("before") or 0) >= thread["before"]:
            raise ValueError("conversation changed")
        thread["messages"][:0] = earlier["messages"]
        thread["before"] = earlier.get("before")
    return thread


def saved_text(text, note=None):
    """Ephemeral recovery on a failed or uncertain submit. No draft storage."""
    if not text:
        return {}
    recovery = discord.Embed(title="Your text · copy before dismissing",
                             description=plain(text)[:4000])
    if note:
        recovery.add_field(name="Private note",value=plain(note)[:1000])
    return {"embed": recovery}


async def dispatch(bot, interaction, sub: str, owner: int, *, appeals=False, conversation=None, reply=None, card_id=None, usage=None):
    if card_id:
        await interaction.response.defer()
    else:
        await interaction.response.defer(ephemeral=True, thinking=True)
    room=isinstance(getattr(interaction,"channel",None),discord.Thread)
    runtime = resolve(bot, interaction, sub, owner,starter=card_id) if room else resolve(bot, interaction, sub, owner)
    if not runtime:
        await interaction.followup.send(DENIED, **PRIVATE)
        return
    pressed(interaction, "reply" if reply is not None else None)
    token = acting_discord_user.set(owner)
    try:
        if reply is not None:
            revision, body = reply
            if PRIVATE_SIGNAL.search(body):
                await interaction.followup.send("Remove private account signals from the reply. Nothing sent.",**PRIVATE)
                return
            if card_id:
                if room:
                    from .mail_cards import private_inbox
                    parent=interaction.channel.parent
                    if (not parent or parent.id!=runtime.settings.discord_mail_channel_id
                            or not await private_inbox(parent,runtime,interaction.guild,bot.user.id)):
                        await interaction.followup.send(DENIED, **PRIVATE)
                        return
                row = await bot.store.mail_card(runtime.setup_id,conversation)
                if room and row and revision in bot.mail_cards.prior_revisions(runtime.setup_id,conversation,row["revision"]):
                    revision=row["revision"]
                if (not row or row["answered"] or row["card"]!=card_id or row["revision"]!=revision
                        or interaction.channel_id != (card_id if room else runtime.settings.discord_mail_channel_id)):
                    await interaction.followup.send("This card changed. Nothing sent.",**saved_text(body),**PRIVATE)
                    return
            async with mail_metrics.measure(getattr(bot,"store",None),"reply",usage,card=card_id):
                sent = await runtime.reddit.reply_to_mail(conversation, revision, body)
                if sent and getattr(runtime.settings, "discord_mail_channel_id", None):
                    try:
                        updated = await bot.mail_cards.answered(runtime, interaction.guild, conversation, revision.split("/")[2],body=body)
                        if updated and card_id:
                            return
                    except Exception as exc:
                        mail_metrics.event("unsynced", error=exc)
                        # A stale Discord card should never suggest the reply failed.
                        logging.getLogger("reddit_mod_from_discord").warning("Reply sent, card update failed")
            text = ("Reply sent. Card refresh failed. Don’t resend." if card_id else
                    "Replied as the mod team. The thread stays open.") if sent else UNCERTAIN
            view = None
        elif conversation:
            thread = await full_thread(runtime.reddit, conversation)
            if thread.get("context"):
                await add_history(bot.store, runtime.setup_id, thread)
            text = conversation_pages(thread)[-1]
            view = thread_view(bot, sub, owner, thread)
        else:
            items = (await runtime.reddit.inbox(appeals=appeals))["items"]
            folder = "Appeals" if appeals else "Inbox"
            text = f"r/{sub} • {folder} • {len(items)} recent conversations. Opening one leaves it unread."
            view = inbox_view(bot, sub, owner, items) if items else None
    except Exception:
        # Never log private bodies or exception payloads from the mail API.
        text = UNCERTAIN if reply is not None else "Mail unavailable. Check your role or reopen Conversation to retry."
        view = None
    finally:
        acting_discord_user.reset(token)
    recovery=saved_text(reply[1]) if reply and text==UNCERTAIN else {}
    await interaction.followup.send(text, **({"view": view} if view else {}), **recovery, **PRIVATE)


def conversation_pages(thread):
    header = "u/" + plain(thread["member"]) + " • " + plain(thread["subject"] or "(no subject)")[:180]
    pages = [""]
    for item in thread.get("context", []):
        source = "Linked" if item["linked"] else "Possible match"
        pages[0] += f'{source} • {item["status"]}{item.get("history","")}\n{plain(item["label"])[:200]}\n'
    for message in thread["messages"]:
        label = "Mod team" if message["mod"] else "Member"
        text = plain(message["text"]) or "(empty)"
        while text:
            line = f"\n**{label}**\n" + text[:1450] + "\n"
            if len(pages[-1]) + len(line) > 1550:
                pages.append("")
            pages[-1] += line
            text = text[1450:]
    return [f"{header} • {i}/{len(pages)}\n{body}" for i, body in enumerate(pages, 1)]


def inbox_view(bot, sub, owner, items):
    view = discord.ui.View(timeout=300)
    options = [discord.SelectOption(label=" ".join(plain(i["subject"] or "").split())[:90] or "(no subject)",
                description=(i["updated"] or "")[:16], value=i["id"]) for i in items[:25]]
    menu = discord.ui.Select(placeholder="Open a conversation privately", options=options)

    async def select(interaction):
        await dispatch(bot, interaction, sub, owner, conversation=menu.values[0])

    menu.callback = select
    view.add_item(menu)
    return view


def thread_view(bot, sub, owner, thread):
    view = discord.ui.View(timeout=300)
    cid = thread["id"]
    pages = conversation_pages(thread)
    if len(pages) > 1:
        for step, label in [(-1, "Earlier"), (1, "Later")]:
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, row=1)
            button.disabled = step > 0

            async def navigate(interaction, step=step):
                if not resolve(bot, interaction, sub, owner):
                    await interaction.response.send_message(DENIED, ephemeral=True)
                    return
                view.page = max(0, min(view.page + step, len(pages)-1))
                for child in view.children:
                    if child.label in ("Earlier", "Later"):
                        child.disabled = view.page == (0 if child.label=="Earlier" else len(pages)-1)
                await interaction.response.edit_message(content=pages[view.page], view=view,
                                                        allowed_mentions=discord.AllowedMentions.none())
            button.callback = navigate
            view.add_item(button)
        view.page = len(pages)-1
    if thread["canReply"] and thread["messages"]:
        revision = thread["revision"]

        def add_form(label, default, style):
            button = discord.ui.Button(label=label, style=style)

            async def compose(interaction):
                if not resolve(bot, interaction, sub, owner):
                    await interaction.response.send_message(DENIED, ephemeral=True)
                    return
                await interaction.response.send_modal(Reply(bot, sub, owner, cid, revision, default))

            button.callback = compose
            view.add_item(button)

        draft = draft_for(thread)
        if not draft and offer_link_request(thread):
            add_form("Ask for link", ASK_LINK, discord.ButtonStyle.secondary)
        add_form("Write reply", draft, discord.ButtonStyle.primary)
    return view


class Reply(discord.ui.Modal):
    def __init__(self, bot, sub, owner, cid, revision, draft, *, card_id=None, member=None):
        self.started = time.monotonic()
        self.card_id=card_id
        heading=f"Reply · {member}" if member else f"Send as r/{sub} mod team"
        super().__init__(title=heading[:45], timeout=300)
        self.bot, self.sub, self.owner, self.cid, self.revision = bot, sub, owner, cid, revision
        self.body = discord.ui.TextInput(label=f"Send as r/{sub} · stays open"[:45],
                                        style=discord.TextStyle.paragraph, max_length=1800, default=draft)
        self.add_item(self.body)

    async def on_submit(self, interaction):
        await dispatch(self.bot, interaction, self.sub, self.owner, conversation=self.cid,
                       reply=(self.revision, self.body.value),card_id=self.card_id,
                       usage=mail_metrics.form_usage(self.started,self.body.default,self.body.value))


def mail_command(bot: Any) -> app_commands.Command:
    @app_commands.describe(subreddit="Community to check", appeals="Open appeals instead of the main inbox")
    async def callback(interaction: discord.Interaction, subreddit: str, appeals: bool = False):
        sub = subreddit.strip().removeprefix("/").removeprefix("r/").lower()
        await dispatch(bot, interaction, sub, interaction.user.id, appeals=appeals)

    return app_commands.Command(name="modmail", description="Open your private modmail inbox.", callback=callback)
