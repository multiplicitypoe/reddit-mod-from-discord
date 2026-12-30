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

from .. import mail_metrics
from ..acting import acting_discord_user, by_moderator, cause, pressed
from . import fixed_posts, mail_format, mail_topics as topics, mail_sources, mail_history
from .mail_plan import same_versions, Plan, eligible_item, plain_thanks, plan_for, up_now, moderator_application
from .mail_advice import recommend, question_plan, question_link, settled_by
from .mail_tools import TEMPLATES, quick_replies, repeat_card, repeat_key
from .mail import PRIVATE_SIGNAL, saved_text, Reply, add_history, conversation_pages, full_thread, plain, resolve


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


def link_mail(data, thread):
    cid = thread.get("id","")
    if re.fullmatch(r"[a-z0-9]{1,32}",cid,re.I):
        data.url = f"https://mod.reddit.com/mail/perma/{cid}"


def excerpt(value, limit):
    # Tracking and deep link parameters can fill the entire preview.
    value = re.sub(r"\[https?://[^\s]+?\]\(https?://[^\s]+?\)", "[Reddit link]", value, flags=re.I)
    value = re.sub(r"(?i)https?://(?:[a-z]+\.)?reddit\.com/[^\s]+", "[Reddit link]", value)
    text = plain(value).strip()
    return text[:limit-1].rstrip()+"…" if len(text)>limit else text


def member_turn(messages):
    # Preserve the question even if the last message is just a nudge.
    start = max((i+1 for i,m in enumerate(messages) if m["mod"]), default=0)
    turns = messages[start:]
    if not turns:
        return ""
    if len(turns)==1:
        text = turns[0]["text"]
        if len(text)>480:
            return excerpt(text,230)+"\n…\n"+excerpt(text[-245:],250)
        return excerpt(text,480)
    separator = "\n…\n" if len(turns)>2 else "\n\n"
    return excerpt(turns[0]["text"],270)+separator+excerpt(turns[-1]["text"],210)


def inbox_embed(sub, thread, created, plan=None):
    subject = " ".join(plain(thread["subject"] or "(no subject)").split())
    data = discord.Embed(title=subject[:240], timestamp=created, colour=discord.Colour.blurple())
    data.set_author(name=f"r/{sub}  •  u/{plain(thread['member'])}")
    link_mail(data,thread)
    messages = thread["messages"]
    body = member_turn(messages)
    data.description = "> " + body.replace("\n","\n> ") if body else "Last reply from the mod team."
    prior = next((m for m in reversed(messages) if m["mod"]), None)
    if prior:
        data.add_field(name="Last team reply", value=excerpt(prior["text"],175) or "(empty)",inline=False)
    revision=thread.get("revision","").split("/")
    if not thread.get("applicationReview") and len(revision)>1 and revision[1].isdigit() and int(revision[1])>len(messages)+(thread.get("before") or 0):
        data.description += "\n**Some messages are hidden. Tap the subject to check Reddit for notes.**"
        data.colour=discord.Colour.orange()
    if thread.get("privateUpdate") and not thread.get("applicationReview"):
        data.add_field(name="Private note saved", value="No reply sent. Open Reddit modmail to read the private note.",inline=False)
    if pattern:=thread.get("visibility"):
        links=[]
        for name in pattern["ids"][:3]:
            path=pattern["paths"][name]
            if re.fullmatch(r"/r/\w+/comments/[a-zA-Z0-9_/-]+",path):
                label="Comment" if name.startswith("t1_") else "Post"
                preview=excerpt((thread.get("examples") or {}).get(name,""),65)
                links.append(f"[{label} {len(links)+1}](https://www.reddit.com{path})"+(" · "+preview if preview else ""))
        data.add_field(name="Local restriction · AutoModerator", value="\n".join(links)[:1024] or "Check the latest actions.",inline=False)
    from .mail_plan import unban_ack
    resolved_appeal = bool(plan and plan.archive_first and unban_ack(thread))
    account=thread.get("appealInfo")
    if plan and plan.return_evidence:
        data.add_field(name="Appeal history",value=plan.return_evidence,inline=False)
    elif plan and plan.process_reply and (review:=thread.get("appealReview")):
        notice=review["notice"]
        data.add_field(name="Appeal terms",value=(
            f"[Original ban](https://mod.reddit.com/mail/perma/{notice}) · Eligible after a year · "
            f"Declined {review['date']}"),inline=False)
    elif account and account.get("banned") and "prior" in thread:
        mail_history.history_fields(data,thread)
    elif account:
        details=[]
        if account.get("banned"):
            details.append("Permanent ban" if account.get("permanent") else "Banned")
            if account.get("until") and not account.get("permanent"):
                details.append("Until "+plain(account["until"])[:10])
            if account.get("reason") and not thread.get("sources"):
                details.append(excerpt(account["reason"],150))
        else:
            details.append("No current ban shown" if account.get("banned") is False else "Ban status unavailable")
        notice_id = (thread.get("banNotice") or {}).get("id")
        if notice_id and re.fullmatch(r"[a-z0-9]{1,32}", notice_id):
            details.append(f"[Original ban message](https://www.reddit.com/mail/perma/{notice_id})")
        if account.get("muted"):
            details.append("Muted")
        recent = ["{} {}".format("Banned" if x["action"]=="banuser" else "Unbanned",x["date"])
                  for x in account.get("history",[])[:4]]
        data.add_field(name="Appeal context",value=" · ".join(details)+("\nRecent log • "+" · ".join(recent) if recent else ""),inline=False)
    if own := thread.get("own_post"):
        rule = f" under Rule {own['rule']}" if own.get("rule") else ""
        data.add_field(name="Their removed post",value=f"[{excerpt(own['title'],115)}](https://redd.it/{own['id'][3:]})\nRemoved{rule}"
                       + (f", {own['when']}" if own.get("when") else ""),inline=False)
    if other := thread.get("compared"):
        data.add_field(name="They compare it with",value=f"[{excerpt(other['title'],115)}](https://redd.it/{other['id'][3:]})\n"
                       f"r/{other['community']} · {other['posted']} · {other['status']}",inline=False)
    for ref in ([] if "prior" in thread or resolved_appeal else thread.get("sources", [])):
        comment = ref["id"].startswith("t1_")
        url = "https://www.reddit.com"+ref["path"] if comment else "https://redd.it/"+ref["id"][3:]
        label = "Comment" if comment else "Post"
        who = "the team" if ref["cited_by_mod"] else "the member"
        body = f"[{label} linked by {who}]({url})"
        if ref["status"]!="deleted":
            body += "\n"+excerpt(ref["label"],165)
            if ref.get("parent"):
                body += "\n**In reply to** "+excerpt(ref["parent"],100)
        heading = "Earlier link"
        if ref.get("differentAuthor") and ref["status"]!="deleted":
            heading += " · different account"
        data.add_field(name=heading+" · "+ref["status"],value=body,inline=False)
    items=[x for x in thread.get("context", []) if not pattern or x["id"] not in pattern["ids"]]
    if same_versions(items) and not PRIVATE_SIGNAL.search(items[0]["filter"]):
        links = ["[" + ("Linked post" if item.get("linked") else f"Post {n}") +
                 "](https://redd.it/"+item["id"][3:]+")" for n,item in enumerate(items,1)]
        data.add_field(name="Same title and filter · both removed",
                       value=excerpt(items[0]["label"],165)+"\n"+" · ".join(links)+
                       " · "+excerpt(items[0]["filter"],85),inline=False)
        items=[]
    for item in items[:2]:
        how = "Linked" if item["linked"] else "Possible match"
        if "cited_by_mod" in item:
            how = "Team link" if item["cited_by_mod"] else "Member link"
        if item.get("differentAuthor"):
            how = "Linked post · different account"
        post = item["id"].startswith("t3_")
        label = excerpt(item["label"],115 if post else 230) or "Read item"
        if post and re.fullmatch("t3_[a-z0-9]+",item["id"]):
            label = f"[{label}](https://redd.it/{item['id'][3:]})"
        elif item.get("path"):
            label = f"[{label}](https://www.reddit.com{item['path']})"
        reason = " · "+plain(item["filter"])[:120] if item.get("filter") else ""
        if PRIVATE_SIGNAL.search(reason):
            reason=" · Private account review"
        if item.get("edited"):
            reason+=" · Edited"
        if item.get("noticePath"):
            reason+="\n[AutoMod notice](https://www.reddit.com"+item["noticePath"]+")"
        preview = "\n"+excerpt(item["excerpt"],150) if post and item.get("excerpt") and len(items)==1 and item["status"]!="approved" else ""
        data.add_field(name=f'{how} • {item["status"]}', value=(label+item.get("history","")+reason+preview)[:1024], inline=False)
    plan = plan or plan_for(thread)
    if plan.why:
        data.add_field(name="Why unban" if plan.overturn else "Mod note", value=plan.why, inline=False)
    if plan.closing_note:
        data.add_field(name=topics.NOTE_FIELD, value=plan.closing_note, inline=False)
    if plan.other_reply:
        data.add_field(name="Reply without approval", value=plan.other_reply, inline=False)
    if plan.draft:
        data.add_field(name="Reply after unban" if plan.overturn else "Optional reply" if plan.archive_first else "Reply if you approve" if plan.manual else "Reply after approval" if plan.post else "Suggested reply", value=plan.draft, inline=False)
    if not thread["canReply"]:
        data.set_footer(text="Read only")
    elif plan.overturn:
        data.set_footer(text="Edit reply and optional private note before submitting")
    elif plan.post and not plan.manual:
        data.set_footer(text="Approval alone leaves mail open")
    return data, plan.draft


def superseded(summary, url):
    data=discord.Embed(title=summary.title, url=summary.url,
                       description="**Member followed up** · [See the latest exchange]("+url+")",
                       colour=discord.Colour.light_grey())
    data.set_author(name=summary.author.name)
    return data


def receipt(sub, thread, label, body=None, when=None, *, original=None):
    """Match the reply to this member turn, never a previous exchange."""
    messages = thread["messages"]
    index = max(i for i, m in enumerate(messages) if not m["mod"])
    sent = [m for m in messages[index+1:] if m["mod"]]
    if body is None and sent:
        body = sent[-1]["text"]
    if when is None and sent and sent[-1].get("date"):
        when = datetime.fromisoformat(sent[-1]["date"])
    if thread.get("archived") and "Closed" not in label:
        label += " · Closed"
    if "Closed" not in label and "unconfirmed" not in label:
        label += " · Open"
    subject = " ".join(plain(thread.get("subject") or "(no subject)").split())
    data = discord.Embed(title=subject[:240], timestamp=when or datetime.now(timezone.utc),
                         colour=discord.Colour.green() if "Closed" in label else discord.Colour.blue())
    data.set_author(name=f"r/{sub}  •  u/{plain(thread['member'])}")
    link_mail(data,thread)
    if original and not body and "Closed" in label:
        data.description = "**Duplicate closed** · No second reply sent.\n[See the original conversation]("+original+")"
        data.colour=discord.Colour.light_grey()
        return data
    prior = next((i for i in range(index-1,-1,-1) if messages[i]["mod"]), None)
    lines=[f"**{label}**"]
    if prior is not None:
        opening=next((m for m in messages[:prior] if not m["mod"]),None)
        if opening:
            lines.append("**Member** · "+excerpt(opening["text"],220))
        lines.append("**Earlier team reply** · "+excerpt(messages[prior]["text"],300))
    speaker="Member follow-up" if prior is not None else "Member"
    question=" ".join(member_turn(messages[:index+1]).split())
    lines.append(f"**{speaker}** · "+(question[:359]+"…" if len(question)>360 else question))
    data.description = "\n\n".join(lines)
    if body:
        actual = plain(body).strip()
        # The history button shows the rest of long replies.
        text = actual if len(actual)<=900 else actual[:896].rstrip()+"…"
        data.add_field(name="Mod team replied",value=text,inline=False)
    for item in thread.get("context",[])[:2]:
        key = item["id"]
        if re.fullmatch(r"t3_[a-z0-9]+",key):
            url = "https://redd.it/"+key[3:]
        elif item.get("path"):
            url = "https://www.reddit.com"+item["path"]
        else:
            continue
        title = plain(item["label"])[:135] or "View on Reddit"
        data.add_field(name="Approved post" if "Approved" in label and len(thread["context"])==1 and key.startswith("t3_") else "Related item",
                       value=f"[{title}]({url})",inline=False)
    if "Closed" not in label:
        data.set_footer(text="Archive unconfirmed" if "unconfirmed" in label else "Waiting for member")
    elif not body:
        data.set_footer(text="No further reply sent" if prior is not None else "No reply sent")
    return data


def recipient(message):
    embeds=getattr(message,"embeds",[])
    return (embeds[0].author.name or "").split("•")[-1].strip() if embeds else "member"


def closing_note(embed):
    return next((f.value for f in embed.fields if f.name == topics.NOTE_FIELD), None)


def alternative(message):
    # Only called for a bot-authored, current card. Never use the restoration text here.
    embeds = getattr(message, "embeds", [])
    if embeds:
        return next((f.value for f in embeds[0].fields if f.name=="Reply without approval"),None)


LIFT_COPY = "Hey! We took another look and lifted your ban. You can post and comment again."


def verified_ban(thread):
    key = thread.get("banKey")
    if (not thread.get("accountRules") and not thread.get("visibility") and thread.get("canReply") and (thread.get("appealInfo") or {}).get("banned") is True
            and re.fullmatch("[a-f0-9]{24}", key or "")):
        return key


def conditional(row):
    action = (row["decision"] or "").split("/")[0]
    return action=="lift" or action.startswith(("t3_","t1_")) or (not action and "/t3_" in (row["revision"] or "") and
                                        ":removed:" in (row["revision"] or ""))


def binding(thread,plan):
    item_state = [(x["id"],x.get("filter"),x.get("history")) for x in thread.get("context",[])]
    if same_versions(thread.get("context",[])):
        item_state.append(("versions",[(x["label"],x.get("excerpt")) for x in thread["context"]]))
    if thread.get("accountRules"):
        item_state.append(("rules",tuple(thread["accountRules"]),sorted((thread.get("examples") or {}).items())))
    if thread.get("visibility"):
        item_state.append(("visibility",tuple(thread["visibility"]["ids"]),thread["visibility"]["total"]))
    action = "lift" if plan.overturn else plan.post or ("ack" if plan.archive_first else "close" if plan.close else "reply")
    key = verified_ban(thread) if not plan.post else None
    return action + "/" + hashlib.sha256(repr(item_state).encode()).hexdigest()[:20] + ("/"+key if key else "")


async def evidence_changed(store,setup,thread,row):
    """The moderation log can move from a hold to a final decision without a new message."""
    items=thread.get("context",[])
    if not items and "accountRules" not in thread:
        return False
    await add_history(store,setup,thread)
    if any(x.get("restoreBlock") for x in items) and not thread.get("accountRules") and not thread.get("appealInfo"):
        outcome=plan_for(thread)
        return binding(thread,outcome)!=row["decision"] or outcome.draft!=row["suggestion"]
    if thread.get("accountRules") or thread.get("visibility"):
        return binding(thread,plan_for(thread))!=row["decision"]
    # Compare the evidence digest alone. A fresh read can't reproduce the moderator's
    # suggested action, and a failed log lookup shouldn't invalidate a draft every poll.
    if row["decision"] and (any(x.get("history") for x in items) or same_versions(items)):
        return binding(thread,Plan("")).split("/")[1:2]!=row["decision"].split("/")[1:2]
    return False


def fingerprint(cid, revision, draft, decision=None):
    if decision:
        return hashlib.sha256(repr((cid,revision,draft,decision)).encode()).hexdigest()[:20]
    return hashlib.sha256(repr((cid,revision,draft)).encode()).hexdigest()[:20]


class Decision(discord.ui.DynamicItem[discord.ui.Button],
               template=r"case:(?P<op>close|approve|explain|restore|archive|unban|note|noteclose|follow|waitnote|reopen):(?P<tag>[0-9a-f]{20})"):
    def __init__(self, op, tag, row=0):
        label = {"follow":"Follow up…","waitnote":"Private note…","reopen":"Reopen","note":"Private note","noteclose":"Note + close","unban":"Unban + reply + close","archive":"Close only", "close":"Close only", "approve":"Approve only", "explain":"Reply + close",
                 "restore":"Approve + reply + close"}[op]
        style = discord.ButtonStyle.success if op in ("approve","restore","unban") else discord.ButtonStyle.primary
        if op in ("archive","follow","waitnote","reopen"):
            style=discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=label,style=style,custom_id=f"case:{op}:{tag}",row=row))
        self.op, self.tag = op, tag

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["op"], match["tag"])

    async def callback(self, interaction):
        await interaction.client.mail_cards.decide(interaction, self.op, self.tag)


class DecisionReply(discord.ui.Modal):
    def __init__(self, cards, owner, mid, op, tag, draft, member, sub, *, thread_note=None):
        verb = {"follow":"Follow up","waitnote":"Private note","note":"Private note","noteclose":"Private note + close","unban":"Unban, reply & close","restore":"Approve, reply & close","explain":"Reply & close"}[op]
        super().__init__(title=f"{verb} · {member}"[:45], timeout=300)
        self.started = time.monotonic()
        self.cards, self.owner, self.mid, self.op, self.tag = cards, owner, mid, op, tag
        label=f"Send as r/{sub} and archive"
        if op=="follow":
            label=f"Send as r/{sub} · keep open"
        private = op in ("note","noteclose","waitnote")
        if private:
            label="Mods only · no reply to member"
        self.body = discord.ui.TextInput(label=label[:45], max_length=1500 if private else 1800,
                                         style=discord.TextStyle.paragraph,default=draft)
        self.add_item(self.body)
        self.note = None
        self.thread_note=bool(thread_note)
        if thread_note:
            self.note=discord.ui.TextInput(label="Private modmail note · mods only (optional)", required=False,
                max_length=1000, style=discord.TextStyle.paragraph, default=thread_note)
            self.add_item(self.note)
        elif op=="unban":
            self.note=discord.ui.TextInput(label="Private Reddit mod note (optional)", required=False,
                placeholder="Why you overturned the ban", max_length=220, style=discord.TextStyle.paragraph)
            self.add_item(self.note)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner or not self.body.value.strip():
            await interaction.response.send_message("Reopen the latest card.",ephemeral=True)
            return
        await self.cards.decide(interaction,self.op,self.tag,mid=self.mid,
                                usage=mail_metrics.form_usage(self.started,self.body.default,self.body.value),
                                body=self.body.value.strip(), **({"thread_note" if self.thread_note else "note": self.note.value.strip()} if self.note is not None else {}))


logger = logging.getLogger("reddit_mod_from_discord")
MARKER = re.compile(r"rmfd:mail1 (\w+) ([a-z0-9]{1,32}) ([a-z0-9]{1,32})", re.ASCII | re.I)


class MailCards:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.notes_lock = asyncio.Lock()
        # Discord forms expire in five minutes. Only bridge revisions which
        # this process verified were one private discussion note apart.
        self.note_changes = {}
        self.offset = {}
        self.copy_checks = {}
        self.asked = set()  # conversations where we already checked whether "your post is up" answers everything

    def view(self, *, reply=True, draft=False, plan=None, tag=None, page=None, count=0, register=False, unban=False):
        view = discord.ui.View(timeout=None)
        actions = reply and plan and tag
        def add(label, key, callback, row=0, style=discord.ButtonStyle.secondary):
            button = discord.ui.Button(label=label,custom_id="inbox:"+key,row=row,style=style)
            button.callback=callback
            view.add_item(button)
        if reply:
            post = bool(plan and plan.post)
            def decision(op, row, primary=False):
                button = Decision(op,tag,row)
                if op=="explain" and not (plan.other_reply or (draft and not plan.post)):
                    button.item.label="Custom reply + close"
                if not primary:
                    button.item.style=discord.ButtonStyle.secondary
                view.add_item(button)
            if actions and unban and plan.overturn:
                decision("unban",0,True)
            elif actions and plan.archive_first:
                if plan.closing_note:
                    decision("noteclose",0,True)
                decision("close",0,not plan.closing_note)
                if draft:
                    decision("explain",0)
            elif actions and post:
                decision("restore",0,not plan.manual)
                if not plan.manual:
                    decision("approve",2)
            if actions and plan.other_reply:
                decision("explain",1)
            if actions and unban and not plan.overturn:
                decision("unban",1)
            label = "Custom reply" if plan and plan.overturn else "Reply" if (draft and not post) or (plan and plan.other_reply) else "Custom reply"
            add(label,"reply",self.compose,row=1 if post else 0,
                style=discord.ButtonStyle.secondary if plan and (plan.overturn or plan.archive_first or plan.close or (post and not plan.manual)) else discord.ButtonStyle.primary)
            if actions and not plan.archive_first:
                if not post and not plan.overturn and not plan.other_reply:
                    decision("explain",0,plan.close)
                decision("close",2)
            if actions:
                decision("note",3)
                if not (plan.archive_first and plan.closing_note):
                    decision("noteclose",3)
        if page is None:
            add("Conversation","open",self.open,row=2 if actions and plan.post else 1 if actions else 0)
        if register or page is not None:
            if register or page>0:
                add("Earlier","older",self.open,row=2)
            if register or page<count-1:
                add("Later","newer",self.open,row=2)
            add("Hide history","collapse",self.open,row=2)
        if reply and (register or (plan and not draft and not plan.archive_first)):
            view.add_item(quick_replies(self.compose))
        return view

    def receipt_view(self, cid, revision, page=None, count=0, *, closed_event=None, follow=True):
        view = self.view(reply=False,page=page,count=count)
        if closed_event:
            view.add_item(Decision("reopen",fingerprint(cid,closed_event,None,"closed")))
        elif revision:
            tag=fingerprint(cid,revision,None,"after")
            if follow:
                view.add_item(Decision("follow",tag))
            view.add_item(Decision("archive",tag))
            view.add_item(Decision("waitnote",tag))
        return view

    def stored_view(self,cid,row,embed,page=None,count=0):
        if dict(row).get("closed") and not dict(row).get("duplicate_of"):
            return self.receipt_view(cid,None,page,count,closed_event=row["event"])
        if row["answered"] and not row["closed"] and row["decision"]=="after":
            return self.receipt_view(cid,row["revision"],page,count)
        if row["answered"] or not row["revision"]:
            return self.view(reply=False,page=page,count=count)
        draft = row["suggestion"]
        action = (row["decision"] or "").split("/")[0]
        plan = Plan("",draft,overturn=action=="lift",post=action if action.startswith(("t3_","t1_")) else None,close=action=="close", archive_first=action=="ack",
                    closing_note=closing_note(embed) if action=="ack" else None,
                    manual=any(f.name=="Reply if you approve" for f in embed.fields),
                    other_reply=next((f.value for f in embed.fields if f.name=="Reply without approval"),None))
        tag = fingerprint(cid,row["revision"],draft,row["decision"])
        return self.view(draft=bool(draft),plan=plan,tag=tag,page=page,count=count,
                         unban=len((row["decision"] or "").split("/"))==3)

    def prior_revisions(self,setup,cid,latest):
        now=time.monotonic()
        self.note_changes={k:v for k,v in self.note_changes.items() if v[0]>now}
        seen=set()
        while (setup,cid,latest) in self.note_changes and latest not in seen:
            seen.add(latest)
            latest=self.note_changes[setup,cid,latest][1]
            yield latest

    async def discussion(self, message):
        """Only linked moderators in a known case can add internal mail notes."""
        room=message.channel
        if room.locked:
            return
        for runtime in self.bot._get_runtimes_for_guild(message.guild.id):
            cfg=runtime.settings
            if room.parent_id!=cfg.discord_mail_channel_id or not room.parent:
                continue
            setup=runtime.setup_id
            cid=await self.bot.store.mail_for_card(setup,room.id)
            if not cid:
                continue
            topic=await self.bot.store.mail_topic(setup,cid)
            if not topic or topic["starter"]!=room.id:
                continue
            error="I couldn't confirm the private note. Check Reddit before trying again."
            saved=False
            try:
                if not await private_inbox(room.parent,runtime,message.guild,self.bot.user.id):
                    return
                owner=message.author.id
                member=await message.guild.fetch_member(owner)
                account=cfg.reddit_mod_accounts.get(owner)
                text=message.content.strip()
                prefix=re.match(rf"^<@!?{self.bot.user.id}>\s*",text)
                if not topics.mirroring(self.bot) and not prefix:
                    if re.search(rf"<@!?{self.bot.user.id}>", text):
                        await message.reply("This stays in Discord. Start with my mention to save a private note on Reddit.",
                                            mention_author=False,allowed_mentions=topics.SAFE,silent=True)
                    return
                if prefix:
                    text=text[prefix.end():].strip()
                if not account or member.bot or not runtime.allowed_role_ids.intersection(r.id for r in member.roles):
                    error="Discord only. A linked moderator account is required to save private notes."
                elif not text or message.attachments or message.stickers:
                    error="Discord only. Send a text message without attachments to save a private note."
                elif len(text.encode("utf-16-le"))//2>9800:
                    error="Discord only. Split this into shorter messages to save private notes."
                else:
                    token=acting_discord_user.set(owner)
                    try:
                        async with self.notes_lock:
                            if not await self.bot.store.claim_note(message.id):
                                return
                            row=await self.bot.store.mail_card(setup,cid)
                            thread=await runtime.reddit.open_mail(cid)
                            if not row or row["card"]!=room.id or thread["id"]!=cid:
                                return
                            if thread.get("archived") or row["closed"]:
                                error="Discord only. This conversation is archived on Reddit."
                            elif (thread.get("lastMemberId")!=row["event"] or thread["revision"]!=row["revision"]
                                  or not (thread["canReply"] or thread.get("canArchive"))):
                                error="Discord only. The conversation changed or is read only."
                            else:
                                result=await runtime.reddit.private_mail_note(
                                    cid,thread["revision"],f"u/{account} (Discord)\n\n{text}",close=False)
                                if result.get("noted"):
                                    error="Private note saved. The case changed. Check the latest controls before replying."
                                    saved=await self.sync_note(runtime,cid,row,topic,room)
                    finally:
                        acting_discord_user.reset(token)
            except Exception as exc:
                logger.warning("Discussion sync failed (%s)",type(exc).__name__)
            if saved:
                try:
                    await message.add_reaction("✅")
                except discord.HTTPException:
                    pass
            else:
                await message.reply(error,mention_author=False,allowed_mentions=topics.SAFE,silent=True)
            return

    async def sync_note(self,runtime,cid,row,topic,room):
        # A note advances the Reddit revision. Rebind existing controls only
        # when the public turn, subject of moderation and recommendation match.
        client=runtime.reddit
        fresh=await client.open_mail(cid)
        revision=fresh["revision"].split("/")
        previous=row["revision"].split("/")
        if (len(revision)<4 or not revision[3].startswith("note:") or len(previous)<3
                or int(revision[1])!=int(previous[1])+1
                or fresh.get("lastMemberId")!=row["event"] or fresh.get("archived")):
            return
        setup=runtime.setup_id
        async with self.lock:
            current=await self.bot.store.mail_card(setup,cid)
            if not current or dict(current)!=dict(row):
                return
            panel=await room.fetch_message(topic["panel"])
            if panel.author.id!=self.bot.user.id or not panel.embeds:
                return
            if row["answered"]:
                if not fresh.get("canArchive") or row["decision"]!="after":
                    return
                await self.bot.store.mark_mail_answered(setup,cid,row["event"],revision=fresh["revision"])
            else:
                if not fresh["canReply"] or not row["decision"]:
                    return
                await add_history(self.bot.store,setup,fresh)
                action=row["decision"].split("/")[0]
                plan=Plan("",overturn=action=="lift",post=action if action.startswith(("t3_","t1_")) else None,
                          close=action=="close",archive_first=action=="ack")
                if (binding(fresh,plan)!=row["decision"] or
                    [x for x in fresh["revision"].split("/")[2:] if not x.startswith("note:")]!=
                    [x for x in (row["revision"] or "").split("/")[2:] if not x.startswith("note:")]):
                    return
                await self.bot.store.update_mail_plan(setup,cid,row["event"],fresh["revision"],row["suggestion"],row["decision"],dict(row).get("note_kind"))
            updated=await self.bot.store.mail_card(setup,cid)
            buttons=topics.controls(self.stored_view(cid,updated,panel.embeds[0]))
            await panel.edit(view=buttons,allowed_mentions=topics.SAFE)
            list(self.prior_revisions(setup,cid,row["revision"]))
            self.note_changes[setup,cid,fresh["revision"]]=(time.monotonic()+305,row["revision"])
            return True

    async def entry(self, interaction, runtime, mid, *, submitted=False):
        parent=runtime.settings.discord_mail_channel_id
        sub=runtime.settings.reddit_subreddit
        owner=interaction.user.id
        if not mid or not parent:
            return None
        if interaction.channel_id==parent:
            if resolve(self.bot,interaction,sub,owner) is not runtime:
                return None
            return mid
        if not isinstance(getattr(interaction,"channel",None),discord.Thread):
            return None
        room=interaction.channel
        if (topics.location(interaction,parent)!=parent or not room.parent or room.locked
                or resolve(self.bot,interaction,sub,owner,starter=room.id) is not runtime
                or not await private_inbox(room.parent,runtime,interaction.guild,self.bot.user.id)):
            return None
        cid=await self.bot.store.mail_for_card(runtime.setup_id,room.id)
        saved=await self.bot.store.mail_topic(runtime.setup_id,cid) if cid else None
        if (saved and saved["starter"]==room.id and
                mid==(room.id if submitted else saved["panel"])):
            return room.id
        return None

    async def decide(self, interaction, op, tag, *, mid=None, body=None, note=None, thread_note=None, usage=None):
        owner = interaction.user.id
        modal = op in ("explain","restore","unban","note","noteclose","follow","waitnote") and mid is None
        if not modal:
            await interaction.response.defer()
        submitted=mid is not None
        if mid is None and interaction.message and interaction.message.author.id==self.bot.user.id:
            mid = interaction.message.id
        message = "This card changed or is unavailable. Open the latest conversation."
        try:
            for r in self.bot._get_runtimes_for_guild(interaction.guild_id or 0):
                cfg = r.settings
                root=await self.entry(interaction,r,mid,submitted=submitted)
                if not root:
                    continue
                cid = await self.bot.store.mail_for_card(r.setup_id,root)
                row = await self.bot.store.mail_card(r.setup_id,cid) if cid else None
                if not row or row["card"] != root:
                    continue
                if op=="reopen":
                    if (not row["answered"] or not row["closed"] or row["duplicate_of"] or
                            tag!=fingerprint(cid,row["event"],None,"closed")):
                        continue
                elif (dict(row).get("closed") or not row["revision"] or
                      bool(row["answered"])!=(op in ("archive","follow","waitnote")) or
                      (row["answered"] and row["decision"]!="after")):
                    continue
                elif (fingerprint(cid,row["revision"],row["suggestion"],row["decision"]) != tag
                        and not (submitted and op in ("restore","explain","unban") and any(
                            fingerprint(cid,rev,row["suggestion"],row["decision"])==tag
                            for rev in self.prior_revisions(r.setup_id,cid,row["revision"])))):
                    continue
                parts=(row["decision"] or "").split("/")
                if op=="unban" and len(parts)!=3:
                    continue
                if op in ("note","noteclose","waitnote","reopen","follow") and not await private_inbox(getattr(interaction.channel,"parent",None) or interaction.channel,r,interaction.guild,self.bot.user.id):
                    continue
                if modal:
                    if op in ("follow","waitnote"):
                        draft=None
                    elif op in ("note","noteclose"):
                        draft=mail_history.private_draft(dict(row).get("note_kind"),op=="noteclose")
                        # The current bot panel is the preview. A private draft never occupies
                        # the member suggestion column or a reply editor.
                        if op=="noteclose" and parts[0]=="ack" and interaction.message.embeds:
                            draft=closing_note(interaction.message.embeds[0]) or draft
                    elif op=="unban":
                        draft=row["suggestion"] if parts[0]=="lift" else LIFT_COPY
                    else:
                        draft = alternative(interaction.message) if conditional(row) and op!="restore" else row["suggestion"]
                    if ((op,parts[0]) in (("unban","lift"),("explain","close"))
                            and len(parts)==3 and getattr(interaction.message,"embeds",None)):
                        thread_note=closing_note(interaction.message.embeds[0])
                    await interaction.response.send_modal(DecisionReply(
                        self,owner,root,op,tag,draft,recipient(interaction.message),cfg.reddit_subreddit,
                        thread_note=thread_note))
                    return
                pressed(interaction,op)
                token = acting_discord_user.set(owner)
                try:
                    async with mail_metrics.measure(self.bot.store,op,usage,card=root):
                        message = await self.apply_decision(r,interaction.guild,cid,row,op,body,**({"thread_note":thread_note} if thread_note else {"note":note} if op=="unban" else {}))
                finally:
                    acting_discord_user.reset(token)
                break
        except Exception as exc:
            logger.warning("Inbox action could not be confirmed (%s, %s)",type(exc).__name__,getattr(exc,"status","unknown"))
            message = "Couldn’t verify the outcome. Check Reddit modmail before retrying."
        if message is None:
            return
        send = interaction.response.send_message if modal else interaction.followup.send
        await send(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none(),**({} if message.startswith(("Replied","Reply sent","Approved · Replied","Unbanned · Replied")) else saved_text(body,note)))

    async def apply_decision(self, runtime, guild, cid, row, op, body, *, note=None, thread_note=None, rechecked=False):
        private=op in ("note","noteclose","waitnote")
        if body and not private and PRIVATE_SIGNAL.search(body):
            return "Remove private account signals from the reply. Nothing sent."
        try:
            thread = await runtime.reddit.open_mail(cid)
        except Exception as exc:
            if getattr(exc, "status", None) != 429 or rechecked:
                raise
            mail_metrics.event("preflight_limited", error=exc)
            return "Reddit is rate limiting this conversation. I couldn’t load it, so I didn’t take any action."
        if op=="reopen":
            if (not row["closed"] or row["duplicate_of"] or body or note or not thread.get("archived")
                    or thread.get("lastMemberId")!=row["event"]):
                return "The conversation changed. Nothing reopened."
            try:
                await runtime.reddit.reopen_mail(cid,thread["revision"],row["event"])
            except Exception:
                mail_metrics.checking()
            fresh=await runtime.reddit.open_mail(cid)
            if fresh.get("archived") is not False or fresh.get("lastMemberId")!=row["event"]:
                return "I couldn’t verify the reopen. No reply sent."
            mail_metrics.delivery(True)
            if await self.resume(runtime,guild,cid,row,fresh):
                return None
            return "Reopened on Reddit. No reply sent. The controls haven’t refreshed yet."
        if op in ("follow","waitnote"):
            if (not row["answered"] or row["closed"] or row["decision"]!="after" or
                not thread.get("canArchive") or thread.get("archived") or not body or note or
                thread.get("lastMemberId")!=row["event"] or thread["revision"]!=row["revision"]):
                return "The conversation changed. Nothing sent."
            if op=="follow":
                if not thread.get("canFollowup") or len(body)>1800:
                    return "Reddit won’t accept a follow-up here. Nothing sent."
                confirmed=False
                try:
                    result=await runtime.reddit.followup_mail(cid,row["revision"],row["event"],body)
                    confirmed=result.get("sent")
                except Exception:
                    mail_metrics.checking()
                try:
                    fresh=await runtime.reddit.open_mail(cid)
                    tail=fresh["messages"][-1]
                    if (fresh.get("lastMemberId")==row["event"] and fresh["revision"]!=thread["revision"]
                        and tail["mod"] and tail["text"].strip()==body.strip()
                        and tail.get("date")!=thread["messages"][-1].get("date")):
                        mail_metrics.delivery(True)
                        if await self.answered(runtime,guild,cid,row["event"],thread=fresh,body=body):
                            return None
                        confirmed=True
                except Exception as exc:
                    logger.warning("Follow-up receipt unavailable (%s)",type(exc).__name__)
                if confirmed:
                    return "Reply sent. The card will sync separately. Don’t resend."
                return "I couldn’t confirm delivery. Check the latest reply before retrying."
            if len(body)>1500:
                return "Shorten the private note to 1,500 characters."
            return await self.save_note(runtime,guild,cid,row,op,body,thread)
        if op in ("archive","close"):
            # Close targets a member turn. A new sample, item edit or private
            # note isn't another turn. Public replies and new mail still win.
            archive=op=="archive"
            rev=thread["revision"]
            parts=rev.split("/")
            current=thread.get("lastMemberId") or (parts[2] if len(parts)>=3 else None)
            valid=(thread.get("canArchive") and row["decision"]=="after" and rev==row["revision"]
                   if archive else thread.get("canReply") and len(parts)>=3 and parts[2]==row["event"])
            if (body is not None or note is not None or bool(row["answered"])!=archive
                    or dict(row).get("closed") or thread.get("archived")
                    or current!=row["event"] or not valid):
                return "The conversation changed. Nothing closed."
            result=await runtime.reddit.resolve_mail(cid,rev,close=True,body=None,post=None)
            if not result.get("closed"):
                if result.get("changed"):
                    return "New activity in this conversation. I stopped before closing it."
                return "Reddit still shows this conversation open. I couldn’t confirm the archive."
            label="Replied · Closed" if archive else "Closed"
            if not await self.answered(runtime,guild,cid,row["event"],label,thread=thread,body=None):
                return "Closed. The card changed, check the latest message."
            return None
        await add_history(self.bot.store,runtime.setup_id,thread)
        approve = op in ("approve","restore")
        post = eligible_item(thread) if approve else None
        decision = row["decision"]
        if (approve and not post and thread.get("lastMemberId")==row["event"] and
                any(x.get("restoreBlock") for x in thread.get("context",[]))):
            await self.refresh(runtime,guild,cid,row)
            return "I stopped before approving. " + plan_for(thread).why
        if decision:
            action = decision.split("/")[0]
            current = binding(thread,Plan("",overturn=action=="lift",post=action if action.startswith(("t3_","t1_")) else None,close=action=="close",archive_first=action=="ack"))
            if op!="unban" and len(decision.split("/"))==2:
                # Older cards have no ban control. Keep their ordinary actions working.
                current="/".join(current.split("/")[:2])
            valid = decision==current and (not approve or (post and action==post))
        else:
            # Cards already on Discord used only the stored revision and draft.
            valid = bool(post and row["suggestion"] and row["suggestion"].endswith("https://redd.it/"+post[3:])) if approve else plan_for(thread).close
        if (not thread["canReply"] or thread["revision"] != row["revision"] or
                not valid or
                bool(body) != (private or op in ("restore","explain","unban"))):
            if rechecked:
                return "The case changed again during review. Nothing sent."
            if (op=="explain" and thread.get("canReply") and not thread.get("archived")
                    and thread.get("lastMemberId")==row["event"] and thread.get("messages") and not thread["messages"][-1].get("mod")
                    and (thread["revision"]!=row["revision"] or not valid)):
                try:
                    refreshed=await self.refresh(runtime,guild,cid,row)
                except Exception as exc:
                    logger.warning("Could not refresh changed mail (%s)",type(exc).__name__)
                    refreshed=False
                if refreshed:
                    # The log can catch up with an already removed post. Only carry
                    # through the exact text the moderator just submitted, once.
                    if (not valid and decision and decision.startswith("close/") and decision.count("/")==1
                            and not note and not thread_note and not verified_ban(thread)
                            and thread["revision"]==row["revision"] and body and body==dict(row).get("suggestion")
                            and not thread.get("accountRules") and not thread.get("visibility")
                            and len(thread.get("context",[]))==1 and thread["context"][0].get("history")):
                        updated=await self.bot.store.mail_card(runtime.setup_id,cid)
                        if (updated and updated["decision"]==current and not updated["answered"]
                                and not updated["closed"] and not updated["duplicate_of"]
                                and all(updated[k]==row[k] for k in ("event","card","source","revision","suggestion"))):
                            return await self.apply_decision(runtime,guild,cid,updated,op,body,rechecked=True)
                    return "The case changed. I refreshed the card. Nothing sent. Review the updated reply before sending."
                return "The post or its moderation history changed. Nothing sent. Reopen the conversation to see the latest decision."
            return "The conversation or post changed. No action taken."
        if private:
            if (not decision or not body.strip() or len(body)>1500 or
                    thread.get("lastMemberId")!=row["event"] or row["answered"]):
                return "The conversation changed. No note added."
            return await self.save_note(runtime,guild,cid,row,op,body,thread)
        if thread_note:
            if (not decision or not verified_ban(thread) or decision.split("/")[-1]!=thread["banKey"]
                    or thread.get("lastMemberId")!=row["event"] or note or thread_note.strip()==body.strip()
                    or (op,decision.split("/")[0]) not in (("unban","lift"),("explain","close"))):
                return "Ban or conversation changed. Nothing sent."
            result=await runtime.reddit.appeal_reply(cid,row["revision"],thread["banKey"],body,thread_note,lift=op=="unban")
            mail_metrics.delivery(all(result.get(k) for k in ("sent","noted","closed"))
                                  and (op!="unban" or result.get("unbanned")))
            if op=="unban" and not result.get("unbanned"):
                return "Couldn’t verify the unban. No reply sent. Check Reddit before retrying."
        elif op=="unban":
            if (not decision or not verified_ban(thread) or decision.split("/")[-1]!=thread["banKey"]
                    or thread.get("lastMemberId")!=row["event"]):
                return "Ban or conversation changed. Nothing sent."
            result=await runtime.reddit.lift_ban(cid,row["revision"],thread["banKey"],body,note)
            mail_metrics.delivery(all(result.get(k) for k in ("unbanned","sent","closed")) and (not note or result.get("noted")))
            if not result.get("unbanned"):
                return "Couldn’t verify the unban. No reply sent. Check Reddit before retrying."
        else:
            result = await runtime.reddit.resolve_mail(cid, row["revision"], close=op!="approve",
                                                       body=body,post=post)
        done = [label for key,label in [("unbanned","Unbanned"),("approved","Approved"),("sent","Replied"),("closed","Closed")]
                if result.get(key)]
        if (op=="unban" and note) or (thread_note and result.get("sent")):
            done.append("Note saved" if result.get("noted") else "Note not confirmed")
        if not done:
            if result.get("changed"):
                await self.refresh(runtime,guild,cid,row)
                return "Reddit changed while I was checking. I stopped to avoid sending a duplicate."
            if result.get("claimed"):
                return "This action was already started. I couldn’t confirm the outcome. Don’t send it again."
            if result.get("blocked"):
                if post and body:
                    return "The post still isn’t approved. I found no new reply and the conversation is open. Your draft is below."
                return "The action didn’t go through. Reddit still shows the conversation open."
            return "I checked Reddit after retrying. The action still isn’t confirmed. Don’t resubmit yet."
        label = " · ".join(done)
        try:
            person = guild and guild.get_member(acting_discord_user.get() or 0)
            if post and result.get("approved") and person:
                await self.bot.store.note_post_action(runtime.setup_id,post,person.display_name,"approved from modmail")
        except Exception as exc:
            logger.warning("Queue card not credited (%s)",type(exc).__name__)
        try:
            if result.get("sent") or result.get("closed"):
                if not result.get("closed"):
                    label += " · Archive unconfirmed"
                updated = await self.answered(runtime,guild,cid,row["event"],label,thread=thread,
                                              body=body if result.get("sent") else None)
                if not updated:
                    return label+". Discord hasn’t caught up. Don’t resend."
                if thread_note and not result.get("noted"):
                    return label+". Don’t resend the reply. Check private notes in the conversation."
                return None
            elif result.get("unbanned"):
                await self.refresh(runtime,guild,cid,row,approved=None)
                return label+". Reply unconfirmed. Check the conversation before sending again."
            elif result.get("approved"):
                await self.refresh(runtime,guild,cid,row,approved=post)
                if body:
                    return "Approved. I couldn’t verify the reply. Check the latest message before sending again."
                return None
        except Exception as exc:
            mail_metrics.event("unsynced", error=exc)
            label += ". Discord hasn’t caught up. Don’t repeat the action."
        return label

    async def save_note(self,runtime,guild,cid,row,op,body,thread):
        result=await runtime.reddit.private_mail_note(cid,row["revision"],body,close=op=="noteclose")
        mail_metrics.delivery(result.get("noted") and (op!="noteclose" or result.get("closed")))
        if not result.get("noted"):
            return "Check the private notes before retrying. No member reply sent."
        if result.get("closed"):
            updated=await self.answered(runtime,guild,cid,row["event"],"Private note saved · Closed",thread=thread)
            return None if updated else "Note saved and closed. Card refresh failed."
        synced=False
        if guild and (topic:=await self.bot.store.mail_topic(runtime.setup_id,cid)):
            channel=guild.get_channel(runtime.settings.discord_mail_channel_id)
            room=await topics.room_for(channel,topic["starter"])
            if room:
                synced=await self.sync_note(runtime,cid,row,topic,room)
                await room.send(content="🔒 **Private note saved on Reddit**\n>>> "+plain(body)[:1800],
                                allowed_mentions=topics.SAFE,suppress_embeds=True,silent=True)
        if not synced:
            await self.refresh(runtime,guild,cid,row,approved=None)
        return None if op!="noteclose" else "Private note saved. Archive unconfirmed. No member reply sent."

    async def resume(self,runtime,guild,cid,row,thread):
        if (thread.get("archived") is not False or thread.get("lastMemberId")!=row["event"]
                or row["duplicate_of"] or not row["closed"]):
            return False
        if thread.get("canArchive"):
            return await self.answered(runtime,guild,cid,row["event"],thread=thread)
        if thread.get("canReply"):
            return await self.refresh(runtime,guild,cid,row,reopening=True)
        return False

    async def post_decided(self,setup,fullname,guild_id):
        """Bring open modmail about a post up to date as soon as a moderator handles it."""
        try:
            guild=self.bot.get_guild(guild_id)
            runtime=next((r for r in self.bot._get_runtimes_for_guild(guild_id) if r.setup_id==setup),None)
            if guild and runtime and await self.about(runtime,{fullname}):
                entries=await runtime.reddit.fetch_recent_modlog_entries(runtime.settings.reddit_subreddit,limit=100)
                await self.bot.store.save_modlog_entries(setup,entries)
                await self.posts_changed(runtime,guild,{fullname})
        except Exception as exc:
            logger.warning("Modmail about %s not refreshed (%s)",fullname,type(exc).__name__)

    async def about(self,runtime,names):
        """Unanswered modmail that concerns any of these posts or comments."""
        if not runtime.settings.discord_mail_channel_id:
            return []
        return [r for r in await self.bot.store.tracked_mail(runtime.setup_id)
                if not r["answered"] and any(f"/{x}:" in (r["revision"] or "").replace(",","/") for x in names)]

    async def posts_changed(self,runtime,guild,names):
        for row in await self.about(runtime,names):
            try:
                await self.refresh(runtime,guild,row["cid"],row)
                await self.send_up_now(runtime,guild,row["cid"])
            except Exception as exc:
                logger.warning("Modmail %s not refreshed (%s)",row["cid"],type(exc).__name__)

    async def refresh(self,runtime,guild,cid,row,*,approved=None,reopening=False):
        async with self.lock:
            current = await self.bot.store.mail_card(runtime.setup_id,cid)
            if not current or dict(current)!=dict(row) or (not current["closed"] if reopening else current["answered"]):
                return
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            card = await topics.current_message(self.bot.store,runtime.setup_id,cid,channel,row["card"])
            if card.author.id!=self.bot.user.id or not card.embeds:
                return
            incoming={}
            result = await self.content(runtime,guild,channel,cid,row["event"],card.embeds[0].timestamp,
                                        approved=approved,incoming=incoming)
            if not result:
                return
            data,view,revision,draft,decision = result
            if reopening and not incoming["thread"].get("canReply"):
                return False
            if approved:
                data.set_footer(text="Approved · No reply sent · Mail open")
            if isinstance(channel,discord.TextChannel) and not row["duplicate_of"] and "thread" in incoming:
                if not await self.bot.store.mail_topic(runtime.setup_id,cid):
                    if card.id!=row["card"] or card.thread or card.flags.has_thread:
                        return
                    await self.bot.store.set_topic(runtime.setup_id,cid,card.id)
                await topics.render(self.bot.store,runtime.setup_id,cid,channel,incoming["thread"],data,view,update=True,mirror=topics.mirroring(self.bot))
            else:
                await card.edit(embeds=[data],view=view,allowed_mentions=discord.AllowedMentions.none())
            kind=mail_history.note_kind(incoming.get("thread",{}))
            if reopening:
                await self.bot.store.save_mail_card(runtime.setup_id,cid,row["event"],row["source"],row["card"],
                    revision=revision,suggestion=draft,decision=decision,note_kind=kind)
            else:
                await self.bot.store.update_mail_plan(runtime.setup_id,cid,row["event"],revision,draft,decision,kind)
            return True

    async def compose(self, interaction):
        message = interaction.message
        if message and interaction.guild_id and message.author.id == self.bot.user.id:
            for runtime in self.bot._get_runtimes_for_guild(interaction.guild_id):
                sub = runtime.settings.reddit_subreddit
                owner = interaction.user.id
                root=await self.entry(interaction,runtime,message.id)
                if not root:
                    continue
                cid = await self.bot.store.mail_for_card(runtime.setup_id, root)
                if not cid:
                    continue
                row = await self.bot.store.mail_card(runtime.setup_id, cid)
                if not row or row["card"] != root or row["answered"] or not row["revision"]:
                    break
                draft = alternative(message) if conditional(row) else row["suggestion"]
                if interaction.data.get("custom_id")=="inbox:templates":
                    key=interaction.data["values"][0]
                    draft=TEMPLATES[key][1]
                await interaction.response.send_modal(Reply(self.bot, sub, owner, cid, row["revision"], draft, card_id=root, member=recipient(message)))
                return
        await interaction.response.send_message("Open the latest conversation with your linked mod account.", ephemeral=True)

    async def content(self, runtime, guild, channel, cid, event, created, *, approved=None, incoming=None):
        cfg = runtime.settings
        # The linked owner authorizes inbox reads and the internal-only first
        # application note. Member replies still require the submitting moderator.
        owner = guild.owner_id
        if (owner not in cfg.reddit_mod_accounts or not await private_inbox(channel, runtime, guild, self.bot.user.id)):
            return None
        member = await guild.fetch_member(owner)
        if not runtime.allowed_role_ids.intersection(r.id for r in member.roles):
            return None
        token = acting_discord_user.set(owner)
        try:
            thread = await runtime.reddit.open_mail(cid)
            if (incoming and incoming.get("first_delivery") and thread.get("id") == cid
                    and moderator_application(thread)):
                from .applications import annotate
                alone=cause.set(dict(by="bot",rule="application note"))
                try:
                    thread = await annotate(runtime, self.bot.store, thread, event, created)
                finally:
                    cause.reset(alone)
        finally:
            acting_discord_user.reset(token)
        if thread["id"] != cid or thread["revision"].split("/")[2] != event or not thread["messages"]:
            return None
        if incoming is not None:
            incoming["thread"]=thread
        fixed=None
        if incoming is not None and "source" in incoming and thread.get("canReply") and not thread["messages"][-1]["mod"]:
            # They may be asking about a post they've fixed since we removed it.
            asked={ref for ref,_ in mail_sources.references(thread,cfg.reddit_subreddit)}|{x["id"] for x in thread.get("context",[])}
            try:
                fixed=next(iter(await fixed_posts.check(runtime,self.bot.store,actor=owner,only=asked)),None) if asked else None
            except Exception as exc:
                logger.warning("Could not check whether a post was fixed (%s)",type(exc).__name__)
            if fixed:
                token=acting_discord_user.set(owner)
                try:
                    thread=incoming["thread"]=await runtime.reddit.open_mail(cid)
                finally:
                    acting_discord_user.reset(token)
        if incoming is not None and "source" in incoming and not moderator_application(thread) and (digest:=repeat_key(thread)):
            previous=await self.bot.store.find_repeat(runtime.setup_id,cid,digest,incoming["source"])
            if previous:
                incoming["duplicate_of"],original_card=previous
                url=f"https://discord.com/channels/{guild.id}/{cfg.discord_mail_channel_id}/{original_card}"
                data,link=repeat_card(cfg.reddit_subreddit,thread,created,url)
                await add_history(self.bot.store,runtime.setup_id,thread)
                decision=binding(thread,Plan("",close=True))
                view=discord.ui.View(timeout=None)
                view.add_item(link)
                view.add_item(Decision("close",fingerprint(cid,thread["revision"],None,decision)))
                return data,view,thread["revision"],None,decision
            incoming["digest"]=digest
        await add_history(self.bot.store, runtime.setup_id, thread)
        if thread.get("before") and thread["canReply"]:
            token = acting_discord_user.set(owner)
            try:
                saved=await self.bot.store.mail_topic(runtime.setup_id,cid)
                while thread.get("before"):
                    cursor=thread["before"]
                    previous = await runtime.reddit.open_mail(cid,before=cursor)
                    if previous["revision"] != thread["revision"] or (previous.get("before") or 0)>=cursor:
                        return None
                    thread["messages"][:0] = previous["messages"]
                    thread["before"] = previous.get("before")
                    caught_up=not saved or not saved["tail"] or any(topics.identity(m)==saved["tail"] for m in thread["messages"])
                    if caught_up and (len(thread.get("context",[]))<2 or len(thread["messages"])>=24):
                        break
            finally:
                acting_discord_user.reset(token)
        token = acting_discord_user.set(owner)
        try:
            if not approved:
                related=[]
                if (thread.get("appealInfo") or {}).get("banned"):
                    for other in self.bot._get_runtimes_for_guild(guild.id):
                        if (other.setup_id!=runtime.setup_id and other.settings.discord_mail_channel_id==channel.id
                                and owner in other.settings.reddit_mod_accounts
                                and await private_inbox(channel,other,guild,self.bot.user.id)):
                            related.append(other)
                thread["community"]=cfg.reddit_subreddit
                await mail_sources.gather(runtime,self.bot.store,thread,related)
                await mail_sources.background(runtime,self.bot.store,thread,lambda:self.bot._get_runtimes_for_guild(guild.id))
            plan = Plan("They added what Rule 11 asks for, so I put it back up.",
                        f"Hey! Your post is up now! https://redd.it/{fixed[3:]}",close=True) if fixed else plan_for(thread,just_approved=approved) if approved else await recommend(runtime,self.bot.store,thread,live=True)
        finally:
            acting_discord_user.reset(token)
        if (plan.draft or plan.post or plan.archive_first or thread.get("sources")) and thread["canReply"]:
            # An automatic answer or a human reply may have arrived during assessment.
            token = acting_discord_user.set(owner)
            try:
                fresh = await runtime.reddit.open_mail(cid)
            finally:
                acting_discord_user.reset(token)
            if not fresh["canReply"] or fresh["revision"]!=thread["revision"] or verified_ban(fresh)!=verified_ban(thread):
                return None
        embed, draft = inbox_embed(cfg.reddit_subreddit, thread, created, plan)
        decision = binding(thread,plan)
        revision = thread["revision"] if thread["canReply"] else None
        return embed, self.view(reply=bool(revision), draft=bool(draft), plan=plan,
                                tag=fingerprint(cid,revision,draft,decision),unban=bool(verified_ban(thread) and not plan.post)), revision, draft, decision

    async def open(self, interaction):
        message = interaction.message
        await interaction.response.defer()
        error = "Open the latest card with your linked mod account."
        try:
            if message and interaction.guild_id and message.author.id == self.bot.user.id:
                for rt in self.bot._get_runtimes_for_guild(interaction.guild_id):
                    cfg = rt.settings
                    if (interaction.channel_id!=cfg.discord_mail_channel_id or
                            resolve(self.bot,interaction,cfg.reddit_subreddit,interaction.user.id) is not rt):
                        continue
                    cid = await self.bot.store.mail_for_card(rt.setup_id,message.id)
                    if not cid:
                        continue
                    channel = interaction.guild.get_channel(interaction.channel_id)
                    if not channel or not await private_inbox(channel,rt,interaction.guild,self.bot.user.id):
                        break
                    action = interaction.data["custom_id"]
                    row = await self.bot.store.mail_card(rt.setup_id,cid)
                    page, count = None, 0
                    extra = []
                    if action!="inbox:collapse":
                        token = acting_discord_user.set(interaction.user.id)
                        try:
                            thread = await full_thread(rt.reddit,cid)
                        finally:
                            acting_discord_user.reset(token)
                        if thread.get("lastMemberId",row["event"]) != row["event"]:
                            break
                        pages = conversation_pages(thread)
                        count = len(pages)
                        page = count-1
                        if action in ("inbox:older","inbox:newer"):
                            index = int(message.embeds[1].footer.text.split("/")[0])-1
                            page = max(0,min(count-1,index+(-1 if action=="inbox:older" else 1)))
                        part = discord.Embed(title="Conversation",description=pages[page],colour=discord.Colour.blurple())
                        part.set_footer(text=f"{page+1}/{count}")
                        extra = [part]
                    async with self.lock:
                        current = await self.bot.store.mail_card(rt.setup_id,cid)
                        if dict(current or {})!=dict(row):
                            break
                        fresh = await channel.fetch_message(message.id)
                        if fresh.author.id!=self.bot.user.id or not fresh.embeds:
                            break
                        view = self.stored_view(cid,row,fresh.embeds[0],page,count)
                        await fresh.edit(embeds=[fresh.embeds[0],*extra],view=view,
                                         allowed_mentions=discord.AllowedMentions.none())
                    return
        except Exception as exc:
            logger.warning("Inline history unavailable (%s)",type(exc).__name__)
            error = "Couldn't open the conversation. No changes made."
        await interaction.followup.send(error,ephemeral=True)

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
        try:
            signals=await runtime.reddit.mail_signals()
        except Exception as exc:
            logger.warning("Mail listing unavailable (%s)",type(exc).__name__)
            signals=[]
        for item in signals:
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

        await self.sync_known(runtime,guild)

    async def sync_archive(self, channel, setup, row, thread):
        """Reconcile active Discord threads during the existing closed mail check."""
        if (not row["closed"] or thread.get("archived") is not True
                or thread.get("id") != row["cid"] or thread.get("lastMemberId") != row["event"]):
            return False
        async with self.lock:
            current = await self.bot.store.mail_card(setup,row["cid"])
            if dict(current or {}) != dict(row):
                return False
            topic = await self.bot.store.mail_topic(setup,row["cid"])
            if not topic or topic["starter"] != row["card"] or not topic["panel"]:
                return False
            room = channel.guild.get_thread(topic["starter"])
            if not room or room.id != topic["starter"] or room.parent_id != channel.id:
                return False
            # Leave later Discord discussion alone. A deleted superseded panel
            # can still be listed as last_message_id, so check actual history.
            if room.last_message_id != topic["panel"]:
                async for message in room.history(limit=1):
                    if message.id != topic["panel"]:
                        return False
                    break
                else:
                    return False
            return await topics.archive_room(channel,room)

    async def copy_arrived(self,runtime,thread,row):
        # Copying runs separately from removal. Only revisit the pending
        # redirect draft, at most five times, without polling the model.
        items=thread.get("context",[])
        if (len(items)!=1 or items[0].get("removal_rule")!="8a"
                or row["suggestion"]!=question_plan(items[0]).draft):
            return False
        key=(runtime.setup_id,items[0]["id"])
        count,due=self.copy_checks.get(key,(0,0))
        now=time.monotonic()
        if count>=5 or now<due:
            return False
        if len(self.copy_checks)>=500 and key not in self.copy_checks:
            self.copy_checks.pop(next(iter(self.copy_checks)))
        self.copy_checks[key]=(count+1,now+180)
        return bool(await question_link(runtime.reddit,items[0]["id"]))

    async def sync_known(self,runtime,guild):
        # Reddit's new-mail listing omits archived threads and older turns.
        # Rotate through existing open cards with a bounded number of reads.
        setup=runtime.setup_id
        rows=await self.bot.store.tracked_mail(setup)
        closed=await self.bot.store.recently_closed_mail(setup)
        if not rows and not closed:
            return
        channel=guild.get_channel(runtime.settings.discord_mail_channel_id)
        if (guild.owner_id not in runtime.settings.reddit_mod_accounts or not channel or
                not await private_inbox(channel,runtime,guild,self.bot.user.id)):
            return
        member=await guild.fetch_member(guild.owner_id)
        if not runtime.allowed_role_ids.intersection(role.id for role in member.roles):
            return
        batch=[]
        # Open cards come first, so that a stale suggestion doesn't wait behind weeks of answered mail.
        for name,group in (("open",[r for r in rows if not r["answered"]]),("answered",[r for r in rows if r["answered"]])):
            start=self.offset.get((setup,name),0)%max(len(group),1)
            self.offset[setup,name]=start+4
            batch+=(group[start:]+group[:start])[:4]
        # A member can reopen archived mail. Check one older case per pass
        # without crowding out the open queue or bringing back closed cards.
        if closed:
            key=(setup,"closed")
            cursor=self.offset.get(key,0)
            previous=next((r for r in closed if r["card"]<cursor),closed[0])
            self.offset[key]=previous["card"]
            batch.append(previous)
        token=acting_discord_user.set(guild.owner_id)
        try:
            for row in batch:
                try:
                    cid=row["cid"]
                    thread=await runtime.reddit.open_mail(cid)
                    if thread.get("id")!=cid or not thread.get("messages"):
                        continue
                    event=thread.get("lastMemberId")
                    if event!=row["event"]:
                        tail=thread["messages"][-1]
                        if (thread.get("canReply") is True and not thread.get("archived")
                                and tail.get("mod") is False and isinstance(event,str)
                                and re.fullmatch("[a-zA-Z0-9]{1,32}",event)
                                and thread.get("revision","").split("/")[2:3]==[event]):
                            created=datetime.fromisoformat(tail.get("date","").replace("Z","+00:00"))
                            if created.tzinfo and 0<=time.time()-created.timestamp()<14*86400:
                                source=discord.utils.time_snowflake(created)
                                if source>row["source"]:
                                    await self.publish(runtime,guild,cid,event,source,created)
                        continue
                    if row["closed"]:
                        if thread.get("archived") is True:
                            await self.sync_archive(channel,setup,row,thread)
                            continue
                        await self.resume(runtime,guild,cid,row,thread)
                        continue
                    sent=thread["messages"][-1]["mod"]
                    changed=thread.get("revision")!=row["revision"]
                    if (not changed and not sent and thread.get("canReply")
                            and not row["answered"] and not row["duplicate_of"]):
                        changed=await evidence_changed(self.bot.store,setup,thread,row)
                        if not changed:
                            changed=await self.copy_arrived(runtime,thread,row)
                    if (isinstance(channel,discord.TextChannel) and not changed and not sent
                            and not row["answered"] and thread["canReply"] and not row["duplicate_of"]):
                        topic=await self.bot.store.mail_topic(setup,cid)
                        changed=not topic or not topic["panel"]
                    if not thread.get("archived") and changed:
                        if (sent and row["answered"] and thread.get("canArchive")):
                            await self.answered(runtime,guild,cid,row["event"],thread=thread)
                            continue
                        if (not sent and not row["answered"] and thread["canReply"] and not row["duplicate_of"]):
                            await self.refresh(runtime,guild,cid,row,approved=None)
                            await self.send_up_now(runtime,guild,cid)
                            continue
                    elif not sent and not row["answered"]:
                        await self.send_up_now(runtime,guild,cid)
                    if not thread.get("archived") and (not sent or row["answered"]):
                        continue
                    if row["answered"]:
                        # A later archive should retain any previous approval receipt.
                        async with self.lock:
                            current=await self.bot.store.mail_card(setup,cid)
                            if dict(current or {})!=dict(row):
                                continue
                            card=await topics.current_message(self.bot.store,setup,cid,channel,row["card"])
                            if card.author.id!=self.bot.user.id or not card.embeds:
                                continue
                            if isinstance(channel,discord.TextChannel) and await self.bot.store.mail_topic(setup,cid):
                                await topics.render(self.bot.store,setup,cid,channel,thread,card.embeds[0],self.receipt_view(cid,None,closed_event=row["event"]),
                                                    outcome="Replied · Closed",community=runtime.settings.reddit_subreddit)
                                await self.bot.store.mark_mail_answered(setup,cid,row["event"],closed=True)
                                continue
                            data=card.embeds[0]
                            data.description=data.description.replace(" · Open**"," · Closed**").replace("Archive unconfirmed**","Closed**")
                            data.set_footer(text="Archived")
                            data.colour=discord.Colour.green()
                            await card.edit(embeds=[data],view=self.view(reply=False),allowed_mentions=discord.AllowedMentions.none())
                            await self.bot.store.mark_mail_answered(setup,cid,row["event"],closed=True)
                    else:
                        await self.answered(runtime,guild,cid,row["event"],"Replied" if sent else "Closed",thread=thread)
                except Exception as exc:
                    logger.warning("Inbox state check failed (%s)",type(exc).__name__)
        finally:
            acting_discord_user.reset(token)

    async def publish(self, runtime, guild, cid, event, source, created):
        cfg = runtime.settings
        sub = cfg.reddit_subreddit
        channel = guild.get_channel(cfg.discord_mail_channel_id)
        if not (channel and runtime.allowed_role_ids and cfg.reddit_mod_accounts and
                hasattr(runtime.reddit, "inbox")) or channel.permissions_for(guild.default_role).view_channel:
            logger.warning("Mail cards need a private channel and linked moderators")
            return False
        closing = None
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or (old["event"] != event and source > old["source"]):
                # Keep a burst of followups on one card. A reply after a
                # decision or a long silence gets a new spot in the queue.
                recent = old and not old["answered"] and old["changed"] > time.time() - 900
                card = channel.get_partial_message(old["card"]) if recent else None
                try:
                    incoming={"source":source, "first_delivery":old is None}
                    content = await self.content(runtime, guild, channel, cid, event, created, incoming=incoming)
                except Exception:
                    logger.warning("Private inbox read failed")
                    return False
                if not content:
                    return False
                data, view, revision, draft, decision = content
                thanked=(old and old["answered"] and not incoming.get("duplicate_of") and incoming.get("thread")
                         and await self.close_thanks(runtime,guild,cid,event,incoming["thread"]))
                if isinstance(channel,discord.TextChannel) and not incoming.get("duplicate_of") and "thread" in incoming:
                    card=await topics.render(self.bot.store,runtime.setup_id,cid,channel,incoming["thread"],data,view,bump=bool(old and not recent and not thanked),mirror=topics.mirroring(self.bot))
                elif card:
                    try:
                        await card.edit(embeds=[data], view=view, allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        card = None
                if not card:
                    card = await channel.send(embed=data, view=view, silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                await self.bot.store.save_mail_card(runtime.setup_id, cid, event, source, card.id,
                                                    revision=revision, suggestion=draft,decision=decision,
                                                    duplicate_of=incoming.get("duplicate_of"),note_kind=mail_history.note_kind(incoming.get("thread",{})))
                if incoming.get("digest"):
                    await self.bot.store.remember_digest(runtime.setup_id,cid,event,incoming["digest"])
                if old and card.id != old["card"]:
                    # The store tracks the current card. Retire the old controls
                    # and keep a way to find the active exchange from its receipt.
                    try:
                        prior = await channel.fetch_message(old["card"])
                        if prior.author.id == self.bot.user.id and prior.embeds:
                            url = f"https://discord.com/channels/{guild.id}/{cfg.discord_mail_channel_id}/{card.id}"
                            await prior.edit(embeds=[superseded(prior.embeds[0],url)],view=None,
                                             allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        logger.warning("Could not link previous inbox card")
                if thanked:
                    closing=incoming["thread"]
        if closing:
            await self.answered(runtime,guild,cid,event,"Closed",thread=dict(closing,archived=True))
        else:
            await self.send_up_now(runtime,guild,cid)
        return True

    async def send_up_now(self,runtime,guild,cid):
        """Send the suggested reply without a press when all it has to say is that their post is up."""
        row=await self.bot.store.mail_card(runtime.setup_id,cid)
        if not row or row["answered"] or row["duplicate_of"] or not row["revision"] or "redd.it/" not in (row["suggestion"] or ""):
            return
        key=(cid,row["event"],row["suggestion"])
        if key in self.asked:
            return
        token=acting_discord_user.set(guild.owner_id)
        try:
            thread=await runtime.reddit.open_mail(cid)
            post=up_now(thread,row["suggestion"])
            if not post or thread.get("lastMemberId")!=row["event"]:
                return
            state=await runtime.reddit.review_state(post)
            if (state.get("removed") or state.get("removed_by_category") or state.get("locked")
                    or (state.get("author") or "").casefold()!=thread["member"].casefold()):
                return
            if len(self.asked)>=500:
                self.asked.clear()
            self.asked.add(key)
            sure=await settled_by(thread,row["suggestion"])
            if sure<.9:
                return
            alone=cause.set(dict(by="bot",rule="post is up reply",sure=sure,post=post,state=state,asked=thread["messages"][0]["text"][:500]))
            try:
                problem=await self.apply_decision(runtime,guild,cid,row,"explain",row["suggestion"])
            finally:
                cause.reset(alone)
            logger.info("Told someone their post is up (%s)%s",cid,": "+problem if problem else "")
        except Exception as exc:
            logger.warning("Could not tell someone their post is up (%s, %s)",cid,type(exc).__name__)
        finally:
            acting_discord_user.reset(token)

    async def close_thanks(self,runtime,guild,cid,event,thread):
        """Archive a conversation that ended with a plain thank you, so nobody has to press Close."""
        if (not plain_thanks(thread) or thread.get("lastMemberId")!=event or not thread.get("canReply")
                or thread.get("archived")):
            return False
        token=acting_discord_user.set(acting_discord_user.get() or guild.owner_id)
        alone=cause.set(dict(by="bot",rule="ended with thanks",asked=thread["messages"][-1]["text"][:200]))
        try:
            result=await runtime.reddit.resolve_mail(cid,thread["revision"],close=True,body=None,post=None)
            if result.get("closed"):
                logger.info("Closed a modmail that ended with thanks (%s)",cid)
            return bool(result.get("closed"))
        except Exception as exc:
            logger.warning("Could not close a finished modmail (%s)",type(exc).__name__)
            return False
        finally:
            cause.reset(alone)
            acting_discord_user.reset(token)

    async def answered(self, runtime, guild, cid, previous_event, label="Replied", *, thread=None, body=None):
        if not guild or not previous_event:
            mail_metrics.event("unsynced")
            return False
        # A confirmed delivery is final. Retry just the receipt, never the write.
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            try:
                if delay:
                    fresh=await runtime.reddit.open_mail(cid)
                    if fresh.get("lastMemberId")!=previous_event:
                        mail_metrics.event("new_turn")
                        return False
                    if "Closed" in label and not fresh.get("archived"):
                        continue
                    if body and (not fresh["messages"][-1]["mod"] or
                                 fresh["messages"][-1]["text"].strip()!=body.strip()):
                        continue
                    thread=fresh
                ok = await self.render_receipt(runtime,guild,cid,previous_event,label,thread,body)
                mail_metrics.event("synced" if ok else "unsynced")
                return ok
            except Exception as exc:
                mail_metrics.event("receipt_retry", error=exc)
                logger.warning("Inbox receipt retry (%s, %s)",type(exc).__name__,
                               getattr(exc,"sqlite_errorname",getattr(exc,"status","unknown")))
        mail_metrics.event("unsynced")
        return False

    async def render_receipt(self,runtime,guild,cid,previous_event,label,thread,body):
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or old["event"] != previous_event:
                return False
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            if not channel or not await private_inbox(channel,runtime,guild,self.bot.user.id):
                return False
            if thread is None:
                token = acting_discord_user.set(acting_discord_user.get() or guild.owner_id)
                try:
                    thread = await full_thread(runtime.reddit,cid)
                finally:
                    acting_discord_user.reset(token)
            if thread["id"]!=cid or thread.get("lastMemberId",previous_event)!=previous_event:
                return False
            if not body and "Replied" in label and not thread["messages"][-1]["mod"]:
                return False
            original=None
            if dict(old).get("duplicate_of") and "Closed" in label and not body:
                anchor=await self.bot.store.mail_card(runtime.setup_id,old["duplicate_of"])
                if anchor:
                    original=f"https://discord.com/channels/{guild.id}/{channel.id}/{anchor['card']}"
            data = receipt(runtime.settings.reddit_subreddit,thread,label,body,original=original)
            card = channel.get_partial_message(old["card"])
            closed=bool(thread.get("archived") or "Closed" in label)
            revision=thread["revision"] if not closed and thread.get("canArchive") else None
            view=self.receipt_view(cid,revision,closed_event=previous_event if closed and not dict(old).get("duplicate_of") else None,
                                   follow=bool(thread.get("canFollowup")))
            if isinstance(channel,discord.TextChannel) and await self.bot.store.mail_topic(runtime.setup_id,cid):
                actor=None
                if body:
                    actor=(runtime.settings.reddit_mod_accounts.get(acting_discord_user.get()) if by_moderator()
                           else mail_format.AUTOMATIC)
                await topics.render(self.bot.store,runtime.setup_id,cid,channel,thread,data,
                                    view,actor=actor,outcome=label,body=body,mirror=topics.mirroring(self.bot),community=runtime.settings.reddit_subreddit)
            else:
                await card.edit(embeds=[data], view=view,allowed_mentions=discord.AllowedMentions.none())
            await self.bot.store.mark_mail_answered(runtime.setup_id,cid,previous_event,closed=closed,revision=revision)
            return True
