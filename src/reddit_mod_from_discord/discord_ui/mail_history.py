"""Look up previous decisions. An index hit is only a pointer, never evidence."""
from __future__ import annotations

import asyncio
import hashlib
import re

from datetime import date, datetime, timedelta

from .mail_plan import restricted, review_window


def route(sub, member):
    return hashlib.sha256(f"{sub.casefold()}:{member.casefold()}".encode()).hexdigest()


async def gather_history(runtime, store, thread, related, load):
    if not (thread.get("appealInfo") or {}).get("banned") or not thread.get("id") or restricted(thread):
        return
    current = runtime.settings.reddit_subreddit
    member = thread["member"]
    cid = thread["id"]
    try:
        async with asyncio.timeout(18):
            data = await runtime.reddit._call("mailOpen", subreddit=current, id=cid, history=True)
        if data.get("revision") != thread["revision"] or data.get("id") != cid:
            return
    except Exception:
        data = {}
    primary = {x["id"] for x in thread.get("sources", [])+thread.get("context", [])}
    candidates = {x["id"]: (runtime,x) for x in data.get("prior", [])}
    lookup = []
    for rt in [runtime,*related]:
        sub = rt.settings.reddit_subreddit
        key = route(sub,member)
        try:
            saved = await store.notice_ids(key)
            if rt is runtime and re.search(r"(?i)\bbanned from r/",thread.get("subject","")):
                await store.remember_notice(key,cid,thread["messages"][0].get("date","")[:10])
        except Exception:
            continue
        for pointer in saved:
            if pointer != cid and pointer not in candidates:
                lookup.append((rt,pointer))

    limit=asyncio.Semaphore(3)
    async def resolve(rt, pointer):
        try:
            async with limit, asyncio.timeout(12):
                result=await rt.reddit._call("mailOpen",subreddit=rt.settings.reddit_subreddit,
                                             id=pointer,noticeFor=member)
                if result["notice"]["id"]==pointer:
                    candidates[pointer]=(rt,result["notice"])
        except Exception:
            return

    await asyncio.gather(*(resolve(*pair) for pair in lookup[:8]))
    ordered=sorted(candidates.values(),key=lambda pair:pair[1]["date"],reverse=True)
    cutoff=thread["messages"][0].get("date","")[:10]
    if cutoff and not thread.get("before") and thread["messages"][0]["mod"]:
        # They often answer an old notice. The ban they're under now can be a later one.
        newer=next((x for rt,x in ordered if rt is runtime and x["date"]>cutoff and not x.get("unban") and not x.get("reversed")),None)
        if newer:
            thread["activeNotice"]=active_notice(thread["appealInfo"],newer)
        ordered=[(rt,x) for rt,x in ordered if x["date"]<=cutoff]
    refs = {x:runtime for x in data.get("cited",[]) if x not in primary}
    for rt,x in ordered[:8]:
        if x.get("target") and x["target"] not in primary:
            refs[x["target"]]=rt

    async def read(target,rt):
        async with limit:
            return target,await load(target,True,rt)
    reads=dict(await asyncio.gather(*(read(k,v) for k,v in refs.items())))
    thread["citations"]=[reads[k] for k in data.get("cited",[]) if reads.get(k)]
    prior=[]
    seen=set(primary)
    for rt,x in ordered[:8]:
        target=x.get("target")
        earlier=dict(x, sub=rt.settings.reddit_subreddit, repeat=bool(target and target in seen))
        if target and target not in seen:
            earlier["item"]=reads.get(target)
            seen.add(target)
        prior.append(earlier)
    thread["prior"]=prior
    await appeal_terms(runtime, thread)


def active_notice(state, notice):
    """The newer notice, if it's the one for the ban that's in force."""
    if not notice.get("comments"):
        return None
    try:
        if state.get("permanent"):
            matches = notice["duration"]=="permanent"
        else:
            ends = date.fromisoformat(notice["date"])+timedelta(days=int(re.fullmatch(r"(\d+)d", notice["duration"])[1]))
            matches = abs((datetime.fromisoformat(state["until"]).date()-ends).days)<=1
    except (KeyError, TypeError, ValueError):
        return None
    return {k: notice[k] for k in ("id", "date", "duration", "comments")} if matches else None


async def appeal_terms(runtime, thread):
    """Verify the original terms locally. A reminder does not start a new wait."""
    if (not thread.get("appealInfo", {}).get("permanent") or not thread["appealInfo"].get("banned") or thread.get("before")
            or not thread.get("canReply") or thread.get("privateUpdate") or audit(thread)):
        return
    member = thread["member"]
    settings = runtime.settings
    linked = {name.casefold() for name in getattr(settings,"reddit_mod_accounts",{}).values()}
    messages = thread["messages"]
    if not linked or not messages or messages[-1]["mod"]:
        return
    for i in range(len(messages)-2, -1, -1):
        msg = messages[i]
        if not msg["mod"] or not (window := review_window(msg)):
            continue
        when, later = window
        if ((msg.get("moderator") or "").casefold() not in linked
                or datetime.now(when.tzinfo) >= later or not any(not m["mod"] for m in messages[:i])
                or not re.search(r"(?i)\b(?:i|we) reviewed your (?:recent )?comments\b", msg["text"])):
            return
        break
    else:
        return
    notice = next((x for x in thread["prior"]
                   if x["sub"].casefold()==settings.reddit_subreddit.casefold()), None)
    if (not notice or notice["duration"]!="permanent" or notice["unban"]
            or notice["date"]>when.date().isoformat()):
        return
    try:
        async with asyncio.timeout(5):
            source = thread if notice["id"]==thread["id"] else await runtime.reddit.open_mail(notice["id"])
        if (source["id"]!=notice["id"] or source["member"].casefold()!=member.casefold()
                or source.get("before") or not source["messages"][0]["mod"]):
            return
        text = source["messages"][0]["text"]
    except Exception:  # Optional notice lookup must not block the card.
        return
    if not re.search(r"(?i)you can (?:request to be unbanned|appeal) after (?:a|one|1) year\b", text):
        return
    thread["appealReview"] = dict(index=i, date=when.date().isoformat(), next=later.date().isoformat(),
                                  eligibility="after one year", reviewed="recent comments",
                                  notice=notice["id"])



def audit(thread):
    earlier=thread.get("prior",[])
    overturned=sum(bool(x.get("reversed")) for x in earlier)
    if overturned:
        count={1:"one earlier ban",2:"two earlier bans"}.get(overturned,f"{overturned} earlier bans")
        action="permanent ban" if (thread.get("appealInfo") or {}).get("permanent") else "ban length"
        return f"I’d reconsider the {action}. We overturned {count}. I wouldn’t count them toward a longer ban."
    if any(x["repeat"] for x in earlier):
        return "The same item came up twice. I’d count it once and reconsider the length."
    return None


def note_kind(thread):
    rules=thread.get("accountRules") or []
    if "evasion" in rules:
        return "evasion"
    if "conduct" in rules:
        cited=any(m["mod"] and re.search(r"(?i)\b(?:broke|violated) (?:our )?rule 3\b",m["text"])
                  for m in thread.get("messages",[]))
        return "conduct3" if cited else "conduct"
    if audit(thread):
        return "reversed" if any(x.get("reversed") for x in thread["prior"]) else "duplicate"
    return None


def private_draft(kind,closing):
    # A record for moderators, never advice copied from the visible panel.
    facts={
        "evasion":"they’re shadowbanned here for ban evasion.",
        "conduct":"they’re shadowbanned here for repeated rule breaks.",
        "conduct3":"they’re shadowbanned here for repeated rule breaks. We already explained the Rule 3 removal.",
        "reversed":"we overturned an earlier ban in this history. It shouldn’t count toward escalation.",
        "duplicate":"the same item appears more than once in the ban history.",
    }
    text=facts.get(kind)
    if text:
        return "Closing, "+text if closing else text[:1].upper()+text[1:]


def short_link(item):
    path=item.get("path","")
    if item["id"].startswith("t1_") and path:
        path=re.sub(r"(/comments/[^/]+/)[^/]+/",r"\1_/",path)
        return "https://www.reddit.com"+path
    return "https://redd.it/"+item["id"][3:]


def history_fields(data,thread):
    from .mail import plain
    links=[]
    for x in [*thread.get("sources",[]),*thread.get("citations",[])]:
        url=short_link(x)
        words=re.findall(r"[\w’'-]+",x.get("label",""))[:4]
        label=" ".join(words)[:29] or "Item "+str(len(links)+1)
        entry=f"[{plain(label)}…]({url})"
        if len(" · ".join([*links,entry]))>1024:
            break
        links.append(entry)
    if links:
        data.add_field(name="Originals",value=" · ".join(links),inline=False)
    rows=[]
    for x in thread.get("prior",[]):
        outcome=("reversed" if x["reversed"] else "unbanned" if x["unban"] else "ban notice")
        if x.get("repeat"):
            outcome+=" · same item"
        sub=""
        if x["sub"].lower()!=thread.get("community","").lower():
            sub={"pathofexile":"PoE 1","pathofexile2":"PoE 2"}.get(x["sub"].lower(),plain(x["sub"]))+" "
        line=f"{x['date']} · {sub}{x['duration']} · [{outcome}](https://mod.reddit.com/mail/perma/{x['id']})"
        item=x.get("item")
        if item:
            url=short_link(item)
            line+=" · [comment]("+url+")" if item["id"].startswith("t1_") else " · [post]("+url+")"
        if sum(map(len,rows))+len(line)+len(rows)>1024:
            break
        rows.append(line)
    if rows:
        data.add_field(name="Earlier bans" if len(rows)==len(thread["prior"]) else f"Earlier bans · latest {len(rows)} of {len(thread['prior'])}",value="\n".join(rows),inline=False)


async def return_terms(runtime, thread):
    """An invitation to request review isn't an expiry or a promise to unban."""
    from datetime import timezone
    from .mail_plan import first_reply, ban_facts
    state = thread.get("appealInfo") or {}
    messages = thread.get("messages", [])
    if (not state.get("permanent") or not state.get("banned") or state.get("muted")
            or not thread.get("canReply") or not re.fullmatch(r"[a-f0-9]{24}",thread.get("banKey") or "")
            or thread.get("privateUpdate") or thread.get("appealReview") or restricted(thread)
            or not messages or messages[-1]["mod"] or not first_reply(thread)
            or thread.get("context") or audit(thread)
            or not ban_facts(thread).get("conduct")):
        return
    sub = runtime.settings.reddit_subreddit.casefold()
    notice = next((n for n in thread.get("prior",[]) if n["sub"].casefold()==sub),None)
    # The index covers earlier cases. An appeal often replies directly to
    # the current ban notice, which takes precedence over an older temporary ban.
    opening = messages[0]
    if (opening["mod"] and not thread.get("before") and opening.get("date")
            and re.search(r"(?i)^Hello,\s+You have been permanently banned from participating in "
                          r"\[?/?r/" + re.escape(sub) + r"\b", opening["text"])):
        stamp = datetime.fromisoformat(opening["date"])
        if stamp.tzinfo is None:
            return
        notice = dict(id=thread["id"], duration="permanent", date=stamp.astimezone(timezone.utc).date().isoformat())
    if (sub not in ("pathofexile","pathofexile2") or not notice or notice.get("unban")
            or notice["duration"]!="permanent"):
        return
    when = date.fromisoformat(notice["date"])
    if when > datetime.now(timezone.utc).date():
        return
    try:
        eligible = when.replace(year=when.year+1)
    except ValueError:
        eligible = date(when.year+1,3,1)
    source = thread if notice["id"]==thread["id"] else await runtime.reddit.open_mail(notice["id"])
    if (source["id"]!=notice["id"] or source.get("before")
            or source["member"].casefold()!=thread["member"].casefold()
            or source.get("privateUpdate") or not source["messages"][0]["mod"]
            or any(m["mod"] for m in source["messages"][1:])
            or not re.search(r"(?i)you can (?:request to be unbanned|appeal) after (?:a|one|1) year\b",
                             source["messages"][0]["text"])):
        return
    return dict(eligible=eligible, since=notice["date"], notice=notice["id"])
