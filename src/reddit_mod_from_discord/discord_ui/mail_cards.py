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
from .mail_plan import same_versions, Plan, eligible_item, plan_for
from .mail_advice import recommend
from .mail_tools import TEMPLATES, quick_replies, repeat_card, repeat_key
from .mail import PRIVATE_SIGNAL, Reply, add_history, conversation_pages, full_thread, plain, resolve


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
    if len(revision)>1 and revision[1].isdigit() and int(revision[1])>len(messages)+(thread.get("before") or 0):
        data.description += "\n**Some messages are hidden. Tap the subject to check Reddit for notes.**"
        data.colour=discord.Colour.orange()
    if thread.get("privateUpdate"):
        data.add_field(name="Private note saved", value="Mods only. No reply sent. Tap the subject to read it.",inline=False)
    if pattern:=thread.get("visibility"):
        links=[]
        for name in pattern["ids"][:3]:
            path=pattern["paths"][name]
            if re.fullmatch(r"/r/\w+/comments/[a-zA-Z0-9_/-]+",path):
                label="Comment" if name.startswith("t1_") else "Post"
                preview=excerpt((thread.get("examples") or {}).get(name,""),125)
                links.append(f"[{label} {len(links)+1}](https://www.reddit.com{path})"+(" · "+preview if preview else ""))
        data.add_field(name="Local restriction · AutoModerator", value="\n".join(links)[:1024] or "Check the latest actions.",inline=False)
    account=thread.get("appealInfo")
    if account:
        details=[]
        if account.get("banned"):
            details.append("Permanent ban" if account.get("permanent") else "Banned")
            if account.get("until") and not account.get("permanent"):
                details.append("Until "+plain(account["until"])[:10])
            if account.get("reason"):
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
    items=thread.get("context", [])
    if same_versions(items) and not PRIVATE_SIGNAL.search(items[0]["filter"]):
        links = ["[" + ("Linked post" if item.get("linked") else f"Post {n}") +
                 "](https://redd.it/"+item["id"][3:]+")" for n,item in enumerate(items,1)]
        data.add_field(name="Same title and filter · both removed",
                       value=excerpt(items[0]["label"],165)+"\n"+" · ".join(links)+
                       " · "+excerpt(items[0]["filter"],85),inline=False)
        items=[]
    for item in items[:2]:
        how = "Linked" if item["linked"] else "Possible match"
        if item.get("differentAuthor"):
            how = "Linked post · different account"
        post = item["id"].startswith("t3_")
        label = plain(item["label"])[:300] or "Read item"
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
        preview = "\n"+excerpt(item["excerpt"],210) if post and item.get("excerpt") else ""
        data.add_field(name=f'{how} • {item["status"]}', value=(label+item.get("history","")+reason+preview)[:1024], inline=False)
    plan = plan or plan_for(thread)
    if plan.why:
        data.add_field(name="Why unban" if plan.overturn else "Mod note", value=plan.why, inline=False)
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
        item_state.append(("rules",tuple(thread["accountRules"]),thread.get("privateUpdate",False),sorted((thread.get("examples") or {}).items())))
    if thread.get("visibility"):
        item_state.append(("visibility",tuple(thread["visibility"]["ids"]),thread["visibility"]["total"]))
    action = "lift" if plan.overturn else plan.post or ("ack" if plan.archive_first else "close" if plan.close else "reply")
    key = verified_ban(thread) if not plan.post else None
    return action + "/" + hashlib.sha256(repr(item_state).encode()).hexdigest()[:20] + ("/"+key if key else "")


def fingerprint(cid, revision, draft, decision=None):
    if decision:
        return hashlib.sha256(repr((cid,revision,draft,decision)).encode()).hexdigest()[:20]
    return hashlib.sha256(repr((cid,revision,draft)).encode()).hexdigest()[:20]


class Decision(discord.ui.DynamicItem[discord.ui.Button],
               template=r"case:(?P<op>close|approve|explain|restore|archive|unban|note|noteclose):(?P<tag>[0-9a-f]{20})"):
    def __init__(self, op, tag, row=0):
        label = {"note":"Private note","noteclose":"Note + close","unban":"Unban + reply + close","archive":"Close only", "close":"Close only", "approve":"Approve only", "explain":"Reply + close",
                 "restore":"Approve + reply + close"}[op]
        style = discord.ButtonStyle.success if op in ("approve","restore","unban") else discord.ButtonStyle.primary
        super().__init__(discord.ui.Button(label=label,style=style,custom_id=f"case:{op}:{tag}",row=row))
        self.op, self.tag = op, tag

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["op"], match["tag"])

    async def callback(self, interaction):
        await interaction.client.mail_cards.decide(interaction, self.op, self.tag)


class DecisionReply(discord.ui.Modal):
    def __init__(self, cards, owner, mid, op, tag, draft, member, sub):
        verb = {"note":"Private note","noteclose":"Private note + close","unban":"Unban, reply & close","restore":"Approve, reply & close","explain":"Reply & close"}[op]
        super().__init__(title=f"{verb} · {member}"[:45], timeout=300)
        self.cards, self.owner, self.mid, self.op, self.tag = cards, owner, mid, op, tag
        label=f"Send as r/{sub} and archive"
        private = op in ("note","noteclose")
        if private:
            label="Mods only · no reply to member"
        self.body = discord.ui.TextInput(label=label[:45], max_length=1500 if private else 1800,
                                         style=discord.TextStyle.paragraph,default=draft)
        self.add_item(self.body)
        self.note = None
        if op=="unban":
            self.note=discord.ui.TextInput(label="Private Reddit mod note (optional)", required=False,
                placeholder="Why you overturned the ban", max_length=220, style=discord.TextStyle.paragraph)
            self.add_item(self.note)

    async def on_submit(self, interaction):
        if interaction.user.id != self.owner or not self.body.value.strip():
            await interaction.response.send_message("Reopen the latest card.",ephemeral=True)
            return
        await self.cards.decide(interaction,self.op,self.tag,mid=self.mid,
                                body=self.body.value.strip(), **({"note": self.note.value.strip()} if self.note is not None else {}))


logger = logging.getLogger("reddit_mod_from_discord")
MARKER = re.compile(r"rmfd:mail1 (\w+) ([a-z0-9]{1,32}) ([a-z0-9]{1,32})", re.ASCII | re.I)


class MailCards:
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.offset = {}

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
                decision("close",0,True)
                if draft:
                    decision("explain",0)
            elif actions and post:
                decision("restore",0,not plan.manual)
                if not plan.manual:
                    decision("approve",1)
            elif actions and plan.close:
                decision("explain",0,True)
            if actions and plan.other_reply:
                decision("explain",1)
            if actions and unban and not plan.overturn:
                decision("unban",1)
            label = "Custom reply" if plan and plan.overturn else "Reply" if (draft and not post) or (plan and plan.other_reply) else "Custom reply"
            add(label,"reply",self.compose,row=1 if post else 0,
                style=discord.ButtonStyle.secondary if plan and (plan.overturn or plan.archive_first or plan.close or (post and not plan.manual)) else discord.ButtonStyle.primary)
            if actions and not plan.archive_first:
                if not post and not plan.close and not plan.overturn:
                    decision("explain",0)
                decision("close",2 if post else 1)
            if actions:
                decision("note",3)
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

    def receipt_view(self, cid, revision, page=None, count=0):
        view = self.view(reply=False,page=page,count=count)
        if revision:
            view.add_item(Decision("archive",fingerprint(cid,revision,None,"after")))
        return view

    def stored_view(self,cid,row,embed,page=None,count=0):
        if row["answered"] and not row["closed"] and row["decision"]=="after":
            return self.receipt_view(cid,row["revision"],page,count)
        if row["answered"] or not row["revision"]:
            return self.view(reply=False,page=page,count=count)
        draft = row["suggestion"]
        action = (row["decision"] or "").split("/")[0]
        plan = Plan("",draft,overturn=action=="lift",post=action if action.startswith(("t3_","t1_")) else None,close=action=="close", archive_first=action=="ack",
                    manual=any(f.name=="Reply if you approve" for f in embed.fields),
                    other_reply=next((f.value for f in embed.fields if f.name=="Reply without approval"),None))
        tag = fingerprint(cid,row["revision"],draft,row["decision"])
        return self.view(draft=bool(draft),plan=plan,tag=tag,page=page,count=count,
                         unban=len((row["decision"] or "").split("/"))==3)

    async def decide(self, interaction, op, tag, *, mid=None, body=None, note=None):
        owner = interaction.user.id
        modal = op in ("explain","restore","unban","note","noteclose") and mid is None
        if not modal:
            await interaction.response.defer()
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
                if (not row or row["card"] != mid or bool(row["answered"])!=(op=="archive")
                        or (op=="archive" and (row["closed"] or row["decision"]!="after")) or not row["revision"] or
                        fingerprint(cid,row["revision"],row["suggestion"],row["decision"]) != tag):
                    continue
                parts=(row["decision"] or "").split("/")
                if op=="unban" and len(parts)!=3:
                    continue
                if op in ("note","noteclose") and not await private_inbox(interaction.channel,r,interaction.guild,self.bot.user.id):
                    continue
                if modal:
                    if op in ("note","noteclose"):
                        embed=interaction.message.embeds[0]
                        draft=next((f.value for f in embed.fields if f.name in ("Mod note","Why unban")),None)
                        if draft:
                            # Keep profile links and card instructions out of the private record.
                            draft=re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)",r"\1",draft).strip() or None
                    elif op=="unban":
                        draft=row["suggestion"] if parts[0]=="lift" else LIFT_COPY
                    else:
                        draft = alternative(interaction.message) if conditional(row) and op!="restore" else row["suggestion"]
                    await interaction.response.send_modal(DecisionReply(
                        self,owner,mid,op,tag,draft,recipient(interaction.message),cfg.reddit_subreddit))
                    return
                token = acting_discord_user.set(owner)
                try:
                    message = await self.apply_decision(r,interaction.guild,cid,row,op,body,**({"note":note} if op=="unban" else {}))
                finally:
                    acting_discord_user.reset(token)
                break
        except Exception:
            logger.warning("Inbox action could not be confirmed")
            message = "Couldn’t verify the outcome. Check Conversation before retrying."
        if message is None:
            return
        send = interaction.response.send_message if modal else interaction.followup.send
        await send(message,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def apply_decision(self, runtime, guild, cid, row, op, body, *, note=None):
        private=op in ("note","noteclose")
        if body and not private and PRIVATE_SIGNAL.search(body):
            return "Remove private account signals from the reply. Nothing sent."
        thread = await runtime.reddit.open_mail(cid)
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
                return "Couldn't confirm the archive. Check Conversation."
            label="Replied · Closed" if archive else "Closed"
            if not await self.answered(runtime,guild,cid,row["event"],label,thread=thread,body=None):
                return "Closed. The card changed, check the latest message."
            return None
        await add_history(self.bot.store,runtime.setup_id,thread)
        approve = op in ("approve","restore")
        post = eligible_item(thread) if approve else None
        decision = row["decision"]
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
            return "The conversation or post changed. No action taken."
        if private:
            if (not decision or not body.strip() or len(body)>1500 or
                    thread.get("lastMemberId")!=row["event"] or row["answered"]):
                return "The conversation changed. No note added."
            result=await runtime.reddit.private_mail_note(cid,row["revision"],body,close=op=="noteclose")
            if not result.get("noted"):
                return "Check the private notes before retrying. No member reply sent."
            if result.get("closed"):
                updated=await self.answered(runtime,guild,cid,row["event"],"Private note saved · Closed",thread=thread)
                return None if updated else "Note saved and closed. Card refresh failed."
            await self.refresh(runtime,guild,cid,row,approved=None)
            return None if op=="note" else "Private note saved. Archive unconfirmed. No member reply sent."
        if op=="unban":
            if (not decision or not verified_ban(thread) or decision.split("/")[-1]!=thread["banKey"]
                    or thread.get("lastMemberId")!=row["event"]):
                return "Ban or conversation changed. Nothing sent."
            result=await runtime.reddit.lift_ban(cid,row["revision"],thread["banKey"],body,note)
            if not result.get("unbanned"):
                return "Couldn’t verify the unban. No reply sent. Check Reddit before retrying."
        else:
            result = await runtime.reddit.resolve_mail(cid, row["revision"], close=op!="approve",
                                                       body=body,post=post)
        done = [label for key,label in [("unbanned","Unbanned"),("approved","Approved"),("sent","Replied"),("closed","Closed")]
                if result.get(key)]
        if op=="unban" and note:
            done.append("Note saved" if result.get("noted") else "Note not confirmed")
        if not done:
            return "No action confirmed. Check the conversation before retrying."
        label = " · ".join(done)
        try:
            if result.get("sent") or result.get("closed"):
                if not result.get("closed"):
                    label += " · Archive unconfirmed"
                updated = await self.answered(runtime,guild,cid,row["event"],label,thread=thread,
                                              body=body if result.get("sent") else None)
                if not updated:
                    return label+". The card changed. Check the conversation before trying again."
                return None
            elif result.get("unbanned"):
                await self.refresh(runtime,guild,cid,row,approved=None)
                return label+". Reply unconfirmed. Check the conversation before sending again."
            elif result.get("approved"):
                await self.refresh(runtime,guild,cid,row,approved=post)
                if body:
                    return "Approved. The conversation changed so no reply was sent."
                return None
        except Exception:
            label += ". Card refresh failed. Check Conversation."
        return label

    async def refresh(self,runtime,guild,cid,row,*,approved=None):
        async with self.lock:
            current = await self.bot.store.mail_card(runtime.setup_id,cid)
            if not current or current["answered"] or current["revision"]!=row["revision"]:
                return
            channel = guild.get_channel(runtime.settings.discord_mail_channel_id)
            card = await channel.fetch_message(row["card"])
            if card.author.id!=self.bot.user.id or not card.embeds:
                return
            result = await self.content(runtime,guild,channel,cid,row["event"],card.embeds[0].timestamp,approved=approved)
            if not result:
                return
            data,view,revision,draft,decision = result
            if approved:
                data.set_footer(text="Approved · No reply sent · Mail open")
            await card.edit(embeds=[data],view=view,allowed_mentions=discord.AllowedMentions.none())
            await self.bot.store.update_mail_plan(runtime.setup_id,cid,row["event"],revision,draft,decision)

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
                draft = alternative(message) if conditional(row) else row["suggestion"]
                if interaction.data.get("custom_id")=="inbox:templates":
                    key=interaction.data["values"][0]
                    draft=TEMPLATES[key][1]
                await interaction.response.send_modal(Reply(self.bot, sub, owner, cid, row["revision"], draft, card_id=message.id, member=recipient(message)))
                return
        await interaction.response.send_message("Open the latest conversation with your linked mod account.", ephemeral=True)

    async def content(self, runtime, guild, channel, cid, event, created, *, approved=None, incoming=None):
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
        if incoming is not None and (digest:=repeat_key(thread)):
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
                previous = await runtime.reddit.open_mail(cid,before=thread["before"])
                if previous["revision"] != thread["revision"]:
                    return None
                thread["messages"][:0] = previous["messages"]
                thread["before"] = previous.get("before")
            finally:
                acting_discord_user.reset(token)
        plan = plan_for(thread,just_approved=approved) if approved or thread.get("privateUpdate") else await recommend(runtime,self.bot.store,thread)
        if thread.get("privateUpdate") and thread["canReply"]:
            plan=Plan(plan.why,archive_first=True)
        if (plan.draft or plan.post) and thread["canReply"]:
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

        await self.sync_known(runtime,guild)

    async def sync_known(self,runtime,guild):
        # Reddit's new-mail listing omits archived threads and older turns.
        # Rotate through existing open cards with a bounded number of reads.
        setup=runtime.setup_id
        rows=await self.bot.store.tracked_mail(setup)
        if not rows:
            return
        channel=guild.get_channel(runtime.settings.discord_mail_channel_id)
        if (guild.owner_id not in runtime.settings.reddit_mod_accounts or not channel or
                not await private_inbox(channel,runtime,guild,self.bot.user.id)):
            return
        member=await guild.fetch_member(guild.owner_id)
        if not runtime.allowed_role_ids.intersection(role.id for role in member.roles):
            return
        start=self.offset.get(setup,0)%len(rows)
        self.offset[setup]=start+4
        token=acting_discord_user.set(guild.owner_id)
        try:
            for row in (rows[start:]+rows[:start])[:4]:
                try:
                    cid=row["cid"]
                    thread=await runtime.reddit.open_mail(cid)
                    if thread.get("lastMemberId")!=row["event"] or not thread.get("messages"):
                        continue
                    sent=thread["messages"][-1]["mod"]
                    changed=thread.get("revision")!=row["revision"]
                    if (not changed and len(thread.get("context",[]))==2 and thread.get("canReply")
                            and not row["answered"] and not row["duplicate_of"] and row["decision"]):
                        await add_history(self.bot.store,setup,thread)
                        if same_versions(thread["context"]):
                            changed=(binding(thread,Plan("")).split("/")[1:2]!=row["decision"].split("/")[1:2])
                    if (not changed and "accountRules" in thread and thread["canReply"]
                            and not row["answered"] and not row["duplicate_of"]):
                        await add_history(self.bot.store,setup,thread)
                        if thread.get("accountRules") or thread.get("visibility"):
                            changed=binding(thread,plan_for(thread))!=row["decision"]
                    if not thread.get("archived") and changed:
                        if (sent and row["answered"] and thread.get("canArchive")):
                            await self.answered(runtime,guild,cid,row["event"],thread=thread)
                            continue
                        if (not sent and not row["answered"] and thread["canReply"] and not row["duplicate_of"]):
                            await self.refresh(runtime,guild,cid,row,approved=None)
                            continue
                    if not thread.get("archived") and (not sent or row["answered"]):
                        continue
                    if row["answered"]:
                        # A later archive should retain any previous approval receipt.
                        async with self.lock:
                            current=await self.bot.store.mail_card(setup,cid)
                            if dict(current or {})!=dict(row):
                                continue
                            card=await channel.fetch_message(row["card"])
                            if card.author.id!=self.bot.user.id or not card.embeds:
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
        async with self.lock:
            old = await self.bot.store.mail_card(runtime.setup_id, cid)
            if not old or (old["event"] != event and source > old["source"]):
                # Keep a burst of followups on one card. A reply after a
                # decision or a long silence gets a new spot in the queue.
                recent = old and not old["answered"] and old["changed"] > time.time() - 900
                card = channel.get_partial_message(old["card"]) if recent else None
                try:
                    incoming={"source":source}
                    content = await self.content(runtime, guild, channel, cid, event, created, incoming=incoming)
                except Exception:
                    logger.warning("Private inbox read failed")
                    return False
                if not content:
                    return False
                data, view, revision, draft, decision = content
                if card:
                    try:
                        await card.edit(embeds=[data], view=view, allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        card = None
                if not card:
                    card = await channel.send(embed=data, view=view, silent=True,
                                              allowed_mentions=discord.AllowedMentions.none())
                await self.bot.store.save_mail_card(runtime.setup_id, cid, event, source, card.id,
                                                    revision=revision, suggestion=draft,decision=decision,
                                                    duplicate_of=incoming.get("duplicate_of"))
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
        return True

    async def answered(self, runtime, guild, cid, previous_event, label="Replied", *, thread=None, body=None):
        if not guild or not previous_event:
            return False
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
            await card.edit(embeds=[data], view=self.receipt_view(cid,revision),allowed_mentions=discord.AllowedMentions.none())
            await self.bot.store.mark_mail_answered(runtime.setup_id,cid,previous_event,closed=closed,revision=revision)
            return True
