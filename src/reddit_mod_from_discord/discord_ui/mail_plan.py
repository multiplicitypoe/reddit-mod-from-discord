"""Moderator-facing suggestions. Never fed to the automatic reply job."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace
from datetime import datetime

from .mail import _minutes, REPUTATION_HOLD, SENSITIVE, PRIVATE_SIGNAL, ASK_LINK, draft_for, offer_link_request


@dataclass(frozen=True)
class Plan:
    why: str
    draft: str | None = None
    post: str | None = None
    close: bool = False
    manual: bool = False
    archive_first: bool = False
    other_reply: str | None = None
    overturn: bool = False
    superseded: bool = False
    process_reply: bool = False
    return_evidence: str | None = None
    closing_note: str | None = None
    keep_removed: bool = False


def moderator_application(thread):
    return (thread.get("subject") or "").strip().casefold() == "[apply] mod application"


def first_reply(thread):
    # The opening notice in an appeal isn't a response to the member.
    member = False
    for m in thread.get("messages", []):
        if not m["mod"]:
            member = True
        elif member:
            return False
    return not thread.get("before")


def member_copy(text, first):
    if not text:
        return text
    body = text.strip()
    opener = re.match(r"(?i)^(?:hey|hi|hello)(?: there)?(?:[!,.]+|\s)\s*", body)
    if opener:
        body = body[opener.end():]
    if not body:
        return text
    body = body[0].upper() + body[1:]
    return ("Hey! " if first else "") + body


def addressed(thread, plan):
    first = plan.process_reply or first_reply(thread)
    return replace(plan, draft=member_copy(plan.draft, first),
                   other_reply=member_copy(plan.other_reply, first))


def review_window(prior):
    if not prior or not prior.get("date"):
        return None
    text = prior["text"].casefold()
    if not (re.search(r"can(?:'|’)t unban|cannot unban", text)
            and re.search(r"(?:request|appeal)(?: it)? again in (?:6|six) months", text)):
        return None
    try:
        when = datetime.fromisoformat(prior["date"])
        year, month = when.year + (when.month+5)//12, (when.month+5)%12+1
        later = when.replace(year=year,month=month,day=min(when.day,calendar.monthrange(year,month)[1]))
    except ValueError:
        return None
    return when, later


def appeal(thread):
    prior = next((m for m in reversed(thread["messages"][:-1]) if m["mod"]), None)
    window = review_window(prior)
    if not window:
        return None
    when, later = window
    stamp = when.strftime("%b %d, %Y")
    next_date = later.strftime("%b %d, %Y")
    if datetime.now(when.tzinfo) >= later:
        return Plan("The six months from the last decision have passed. Review the appeal again.")
    return Plan(f"The team declined the appeal on {stamp} and invited another in six months. "
                "If nothing new needs review, clarify the date and close. The ban won’t change.",
                f"Sorry for the confusion. We reviewed your appeal on {stamp} and decided to keep the ban. "
                f"You can appeal again on {next_date}.", close=True)


def item_url(item):
    if item["id"].startswith("t3_"):
        return "https://redd.it/"+item["id"][3:]
    return "https://www.reddit.com"+item["path"]


def eligible_item(thread):
    items = thread.get("context",[])
    if len(items)!=1 or not thread.get("canReply"):
        return None
    item=items[0]
    if (not item.get("differentAuthor") and not item.get("restoreBlock") and item.get("restorable") and item.get("filter") and item["status"] in ("removed","filtered")
            and not restricted(thread)
            and (re.fullmatch(r"t3_[a-z0-9]+",item["id"]) or
                 (re.fullmatch(r"t1_[a-z0-9]+",item["id"]) and item.get("linked") and item.get("path")))):
        return item["id"]
    return None


def inspect_removal(thread):
    post = eligible_item(thread)
    if not post:
        return None
    kind="comment" if post.startswith("t1_") else "post"
    return Plan(f"Check the matched rule against this {kind}. Approve only if the filter got it wrong.",
                f"Hey! Your {kind} is back up! "
                +item_url(thread["context"][0]),post,manual=True)


def restricted(thread):
    return bool(thread.get("visibility") or thread.get("accountRules")) or any(
        PRIVATE_SIGNAL.search(str(item.get(field) or ""))
        for item in thread.get("context", [])
        for field in ("filter", "previous_filter")
    )


def same_versions(items):
    if len(items)!=2:
        return False
    a,b=items
    return (a.get("label") and a.get("filter") and a["id"]!=b["id"] and
            all(re.fullmatch(r"t3_[a-z0-9]+",x["id"]) and not x.get("differentAuthor")
                and not x.get("edited") and x["status"]=="removed" for x in items)
            and a["label"]==b.get("label") and a["filter"]==b.get("filter"))


def network_case(thread):
    """A matched removal reason from our log, never a guess from member wording."""
    items=thread.get("context",[])
    return (thread.get("community") in ("pathofexile","pathofexile2") and thread.get("single")
            and not (thread.get("appealInfo") or restricted(thread))
            and (len(items)==1 or same_versions(items))
            and all(x["id"].startswith("t3_") and x["status"]=="removed"
                    and not x.get("differentAuthor") and not x.get("edited")
                    and re.fullmatch(r"(?i)\[Warning\] Network issues: .{1,40}",x.get("filter") or "")
                    for x in items))


def network_response(thread):
    sequel=thread["community"]=="pathofexile2"
    support="https://pathofexile2.com/support" if sequel else "https://www.pathofexile.com/forum/view-forum/support"
    why=("Both posts hit the same network filter." if len(thread["context"])==2 else "AutoMod caught this under network issues.")
    return Plan(why+" I’d point them to the Questions Thread for player advice and leave the removal in place.",
                "Sorry you’re still running into this! We keep connection issues out of standalone posts, "
                "but feel free to ask in the pinned Questions Thread. I’d include your gateway "
                "and what you’ve tried so far. You can also reach GGG here: "+support,close=True)


def bug_forum(thread):
    return {"pathofexile":"https://www.pathofexile.com/forum/view-forum/bug-reports",
            "pathofexile2":"https://pathofexile2.com/community/feedback"}.get(thread.get("community","").lower())


def direct_request(thread):
    # No earlier moderation decision or reply to accidentally override.
    messages=thread.get("messages", [])
    return bool(thread.get("canReply") and messages and not thread.get("before")
                and not any(m["mod"] for m in messages) and not restricted(thread)
                and not any(thread.get(k) for k in ("context","sources","appealInfo","citations","prior"))
                and len(messages)<=8 and all(len(m["text"])<=1300 for m in messages)
                and bug_forum(thread))


def game_bug_plan(thread):
    game="PoE 2" if thread["community"].lower()=="pathofexile2" else "PoE 1"
    url=bug_forum(thread)
    return Plan(f"I’d point them to GGG’s {game} bug forum. We can’t fix in-game issues through Reddit modmail.",
                f"Hey! Sorry you ran into that. Could you post this on [GGG’s {game} bug forum]({url})? "
                "That’s where the devs look for bug reports.",close=True)


def bug_redirect(thread):
    url=bug_forum(thread)
    if not url or thread.get("appealInfo") or thread.get("context") or len(thread.get("sources",[]))!=1:
        return None
    source=thread["sources"][0]
    latest=thread["messages"][-1]["text"]
    team=next((m["text"] for m in reversed(thread["messages"]) if m["mod"]), "")
    if (source["id"].startswith("t3_") and source["status"]=="deleted" and source.get("cited_by_mod")
            and re.search(r"(?i)\brule\s*5\b",team) and re.search(r"(?i)\bshort\b",team)
            and re.search(r"(?i)\b(?:bug|glitch|crash)\w*\b",latest)
            and not re.search(r"(?i)\b(?:already (?:reported|posted)|workaround|exploit|warning|guide|forum|fix for)\b",latest)):
        return Plan("I’d send them to GGG. Rule 5 was about the post’s length. We don’t know how common the bug is.",
                    "Sorry, we weren’t clear! We meant the post was short. We don’t know how common the bug is. "
                    "I’d post it on [GGG’s bug report forum]("+url+"). That’s where they read bug reports.",close=True)


def ban_facts(thread):
    """Only structured signals from the active record. Never pass raw mod notes."""
    ban = thread.get("appealInfo") or {}
    if not ban.get("banned"):
        return {}
    reason = str(ban.get("reason") or "").splitlines()
    header = re.split(r'(?i)examples? of|include comments like|["“]', reason[0] if reason else "")[0]
    return dict(
        conduct=bool(re.search(r"(?i)\b(?:rule\s*3[ab]?|be kind|harassment)\b", header)),
        related_history=bool(re.search(r"(?i)\b(?:past|prior|previous) bans? (?:on|in) (?:other|related) (?:subreddits?|subs)\b", header)),
    )


def appeal_review(thread):
    facts = ban_facts(thread)
    if facts.get("conduct"):
        if facts["related_history"]:
            return Plan("Rule 3 triggered this. Prior bans on related subs affected the length. "
                        "I’d check who the comment was aimed at and whether we counted the same incident twice.")
        return Plan("This was for Rule 3. I’d read the comment in context. Was it aimed at a person or the game?")
    return Plan("I’d compare the cited comment with the ban notice and check whether any prior strikes overlap.")


def next_step(thread):
    items=thread.get("context",[])
    if network_case(thread):
        return Plan("AutoMod matched the network rule. Is this a connection problem or did the title trip the filter by mistake?")
    if (thread.get("appealInfo") or {}).get("banned"):
        return appeal_review(thread)
    return _plan_for(thread)


def linked_approval(thread):
    """A verified status update for a single member link. No action on the item."""
    items = thread.get("context", [])
    if (len(items) != 1 or not thread.get("single") or thread.get("before")
            or not thread.get("canReply") or thread.get("appealInfo") or thread.get("sources")
            or len(thread.get("messages", [])) != 1 or thread["messages"][0]["mod"]
            or moderator_application(thread) or restricted(thread)):
        return None
    item = items[0]
    if (not item.get("linked") or item.get("differentAuthor") or item.get("restorable")
            or item.get("restoreBlock") or item.get("cited_by_mod")):
        return None
    return approved_update(item)


def crossed_approval(thread):
    """The post went back up around the time they wrote, so they were asking about the earlier hold."""
    items = thread.get("context", [])
    if (len(items) != 1 or not thread.get("canReply") or thread.get("appealInfo") or restricted(thread)
            or not thread.get("messages") or thread["messages"][-1]["mod"] or moderator_application(thread)):
        return None
    item = items[0]
    if (type(item.get("approved_after")) is not int or item["status"] != "approved" or not item["id"].startswith("t3_")
            or item.get("differentAuthor") or item.get("cited_by_mod")):
        return None
    text = (thread["subject"] or "") + " " + thread["messages"][-1]["text"]
    asked = re.sub(r"(?i)https?://\S+", "", text)
    if (not re.search(r"(?i)\b(?:remov\w*|filter\w*|hid(?:den|ing)|delet\w*|blocked|taken down|visible|show\w*|approv\w*|aprov\w*|restor\w*)\b", asked)
            or (not item.get("linked") and (asked != text or not re.search(r"(?i)\bposts?\b", asked)))):
        return None
    update = approved_update(dict(item, linked=True))
    after = item["approved_after"]
    if after < 0:
        why = f"Their post was approved {_minutes(after)} before they sent this, so they may not have seen it yet."
    else:
        why = "Their post was down when they wrote this. It was approved " + (f"{_minutes(after)} later." if after else "within a minute.")
    if not item.get("linked"):
        why += " They didn’t link it, but the timing fits."
    if re.search(r"(?i)\b(?:wh(?:at|ich)\S* .{0,12}\brules?|how (?:do|can|to|should)|avoid|prevent|(?:the|in) future|next time)\b", asked):
        return replace(update, why=why + " I’d send them the link and answer their other question.", close=False)
    return replace(update, why=why + " I’d send them the link.")


def filter_status(thread):
    """Confirm an observed hold when the only request is to get that item up."""
    update = linked_approval(thread)
    if not update:
        return None
    log = (thread["context"][0].get("history") or "").casefold()
    if not any(event in log for event in (REPUTATION_HOLD.casefold(), "reddit removed", "automoderator removed")):
        return None
    # A permalink slug can itself contain a question or an unrelated rule.
    request = re.sub(r"(?i)https?://\S+", "", (thread.get("subject") or "")+" "+thread["messages"][0]["text"])
    if (len(request) > 900 or "?" in request or SENSITIVE.search(request)
            or re.search(r"(?i)\b(?:how|what|when|where|who|future|change|edit|next|other|another|prevent|avoid|"
                         r"why|rules?|still|repost\w*|different|previous|earlier|explain|already|posts|comments)\b", request)):
        return None
    if (re.search(r"(?i)\b(?:removed|filtered|filters?|blocked|hidden)\b", request)
            and re.search(r"(?i)\b(?:approve|approval|help|assist\w*|restore|put .{1,20} up)\b", request)):
        return update


def approved_status(thread):
    """A single status request. Never turn an approval into advice about another rule."""
    if (not thread.get("single") or thread.get("before") or thread.get("appealInfo")
            or thread.get("sources") or len(thread["messages"])!=1 or len(thread.get("context",[]))!=1):
        return None
    item=thread["context"][0]
    if item["status"]!="approved" or item.get("differentAuthor"):
        return None
    text=re.sub(r"https?://\S+", "", thread["messages"][0]["text"], flags=re.I).strip()
    request=(thread["subject"]+" "+text).lower()
    kind="post" if item["id"].startswith("t3_") else "comment"
    if len(request)>275 or text.count("?")>1 or not re.search(rf"\b{kind}\b",request):
        return None
    # Only an introduction and one request for approval/status. Anything else goes to review.
    ask=re.sub(r"(?i)^(?:(?:hey|hi|hello|mods|there|just|wondering|please|thanks)[ ,.!]+)+","",text)
    ask=re.sub(r"(?i)[ ,.!?]*(?:thank you|thanks)(?: very much)?[.! ]*$","",ask)
    direct = re.fullmatch(
        rf"(?i)(?:(?:why (?:was |is |has |did )?)?my {kind} (?:(?:was|got|has|been|gotten|is|did|get) )*(?:removed|filtered)"
        r"|(?:(?:can|will|could|would) you )?(?:please )?approve (?:my post|my comment|it))[.!? ]*",ask)
    if not direct:
        return None
    if item.get("linked") or "removed" in item.get("history","").lower():
        return approved_update(item)


def review_focus(thread):
    """Explain conflicting results without granting an action on an inferred target."""
    items=thread.get("context",[])
    if len(items)!=2 or any(x.get("differentAuthor") or not x["id"].startswith("t3_") for x in items):
        return None
    down=[x for x in items if x["status"]=="removed"]
    if len(down)==1 and any(x["status"]=="approved" for x in items):
        return down[0]


def shared_sections(thread):
    """Quote matching headings, without inferring novelty from a missing term."""
    focus=review_focus(thread)
    if not focus or not focus.get("cited_by_mod"):
        return []
    other=next(x for x in thread["context"] if x is not focus)
    words=lambda s:re.findall(r"[a-zA-Z0-9]+",s.lower())
    earlier=" "+" ".join(words(other.get("excerpt","")))+" "
    shared=[]
    for line in focus.get("excerpt","").splitlines():
        line=line.strip().replace(chr(92),"")
        if not line.startswith(("#","**")) or len(line)>100:
            continue
        title=re.split(r"[:(&,|]",line)[0]
        phrase=" ".join(words(title))
        if (6<=len(phrase)<=40 and " "+phrase+" " in earlier and phrase not in shared
                and not PRIVATE_SIGNAL.search(phrase)):
            shared.append(phrase)
    return shared[:4]


def acknowledged_approval(thread):
    """Require agreement between Reddit, the team reply and the whole member turn."""
    items=thread.get("context") or []
    if (thread.get("appealInfo") or thread.get("sources") or len(items)!=1
            or items[0].get("differentAuthor") or items[0]["status"]!="approved"):
        return None
    messages=thread.get("messages",[])
    index=next((i for i in reversed(range(len(messages))) if messages[i]["mod"]),-1)
    if index<=0 or index==len(messages)-1 or not any(not m["mod"] for m in messages[:index]):
        return None
    answer=messages[index]["text"].casefold()
    if (not re.search(r"\b(?:approved|restored|back up|visible again)\b",answer)
            or re.search(r"\?|\b(?:if you|once you|waiting|pending|send us|let us know when|"
                         r"we['’]ll|we will|need to review|(?:isn['’]t|not|hasn['’]t) (?:been )?(?:approved|restored|back up|visible))\b",answer)):
        return None
    parts=[]
    for message in messages[index+1:]:
        text=re.sub(r"[.,! 🙂👍🙏😊]+"," ",message["text"].strip().casefold()).strip()
        parts.append(text)
    if (len(parts)>3 or not any(parts) or any(len(part)>70 or not re.fullmatch(
        r"(?:ok(?:ay)?|will do|got it|sounds good|all good|understood|thank you(?: so much)?|"
        r"thanks(?: a lot)?|cheers|appreciate it|i see it now|that worked|perfect|great|ty)"
        r"(?: (?:thanks|thank you|will do|appreciate it|got it|that worked|cheers)){0,2}",part)
        for part in parts)):
        return None
    kind="post" if items[0]["id"].startswith("t3_") else "comment"
    return Plan(f"I’d close this. The {kind}’s up and they’ve acknowledged our reply.",
                archive_first=True)


def lifted_ban(thread):
    """Match a completed decision in the last team turn, never the subject alone."""
    if (thread.get("appealInfo") or {}).get("banned") is not False:
        return None
    messages = thread.get("messages", [])
    for i in range(len(messages)-1, -1, -1):
        if not messages[i]["mod"]:
            continue
        text = " ".join(line for line in messages[i]["text"].splitlines()
                        if not line.lstrip().startswith(">"))
        if re.search(r"(?i)\b(?:we|i)(?:['’]ve| have)? (?:[a-z ]{0,35} and )?(?:now |just )?(?:lifted (?:your|the) ban|unbanned you)\b|\byou(?:['’]re| are| have been) (?:now )?unbanned\b",text):
            return [m["text"] for m in messages[i+1:]]
        break
    return None


def unban_ack(thread):
    turns = lifted_ban(thread)
    if not turns or len(turns) != 1 or thread.get("privateUpdate"):
        return False
    text = turns[0].strip()
    # Keep a fresh issue open, even when it starts by thanking us.
    if len(text)>320 or re.search(
            r"(?i)[?？]|https?://|\b(?:but|except|however|why|what|when|how|could|would|can|unable|still|again|yet|another|request|review|appeal|please|issue|help|problem|report|disagree|mistake|wrong|remove\w*|ban\w*|restrict\w*|unable|cannot|won['’]?t|can['’]?t|didn['’]?t|need|want|also|history|strike\w*)\b", text):
        return False
    return bool(re.match(r"(?i)^(?:(?:okay|ok|awesome|great|hey)[!,. ]+)?(?:thank(?:s| you)|cheers|(?:i )?appreciate (?:it|that))\b",text))


# The fixed replies for a post that a filter held and that's up now. Nothing else goes out without a moderator.
UP_NOW=re.compile(r"(?s)(?:Hey! )?(?:Sorry [^\n]{5,200}? )?(?:Your (?:newer )?post is up now!(?: It only got held for a quick check, sorry about that\.)?"
                  r"|It’s approved and back up now!) https://redd\.it/([a-z0-9]{1,16})")


def up_now(thread, reply):
    """The post a first message asked about, when the reply only has to say that it's up."""
    messages=thread.get("messages") or []
    if (not messages or any(m["mod"] for m in messages) or thread.get("before") or not thread.get("canReply")
            or thread.get("archived") or thread.get("appealInfo") or thread.get("accountRules")
            or restricted(thread) or moderator_application(thread)):
        return None
    match=UP_NOW.fullmatch((reply or "").strip())
    return "t3_"+match[1] if match else None


THANKS=re.compile(r"(?i)\b(?:thanks?|thank you|thx|thnx|ty|tysm|tyvm|tyty|cheers|appreciate(?:d| it| that| you| the)|much appreciated|gracias|obrigad[oa]|danke|merci)\b")
OPEN_ISSUE=re.compile(
    r"(?i)[?？]|https?://|\b(?:but|except|however|why|what|when|how|could|would|can|unable|again|another|also|request|"
    r"review|appeal|please|pls|issue|help|problem|disagree|mistake|wrong|remove\w*|delet\w*|ban(?:ned|s)?|unban\w*|"
    r"cannot|can['’]?t|won['’]?t|didn['’]?t|still|need|want|nothing|no thanks|sarcas\w*|joke|useless|pathetic|power|censor\w*)\b")


def plain_thanks(thread):
    """The member only thanked us for our last reply. Nothing is left to answer."""
    if thread.get("privateUpdate"):
        return False
    messages=thread.get("messages") or []
    index=next((i for i in reversed(range(len(messages))) if messages[i]["mod"]),-1)
    later=messages[index+1:]
    # A question from us makes even a polite answer worth reading.
    if index<0 or not 0<len(later)<=3 or re.search(r"[?？]",re.sub(r"https?://\S+","",messages[index]["text"])):
        return False
    text=" ".join(m["text"].strip() for m in later)
    rest=re.sub(r"(?i)\b(?:for|with) (?:(?:the|your|all|all the|all your|clarifying|explaining) )?(?:quick )?(?:help|review|reviewing)\b","",text)
    return 0<len(text)<=200 and bool(THANKS.search(text)) and not OPEN_ISSUE.search(rest)


def clear_outcome(thread):
    if not thread.get("canReply"):
        return None
    items = thread.get("context", [])
    if restricted(thread):
        member = thread.get("member", "")
        recent = (f"[their recent comments](https://www.reddit.com/user/{member}/comments/)"
                  if re.fullmatch(r"[a-zA-Z0-9_-]{3,20}", member) else "their recent comments")
        rules=thread.get("accountRules")
        pattern=thread.get("visibility")
        if rules and "evasion" in rules:
            why=("I’d close without replying. This account is on our AutoMod shadowban list for ban evasion. "
                 f"See {recent}.")
        elif rules and "conduct" in rules:
            why=("I’d close without replying. Our AutoMod shadowban for repeated rule breaks won’t wear off. "
                 f"See {recent}.")
        elif rules:
            why=f"AutoMod’s still catching everything they post here. I’d check {recent} before lifting it."
        elif rules==[]:
            why="AutoMod caught them before, but I couldn’t find them on our current lists. Check their latest removal."
        elif pattern:
            why=f"Our ban-evasion rule caught {len(pattern['ids'])} of {pattern['total']} recent items. " if pattern.get("evasion") else "AutoMod caught them before. "
            why+=f"I couldn’t verify the current list. See {recent}."
        else:
            why=f"Our filter caught this one. I’d check {recent} and make sure it’s off before asking them to try again."
        return Plan(why,archive_first=True)
    messages = thread.get("messages", [])
    last = messages[-1]["text"] if messages and not messages[-1]["mod"] else ""
    ban = thread.get("appealInfo") or {}
    notice = thread.get("banNotice") or {}
    if len(items)==1 and not ban.get("banned") and not notice and not items[0].get("differentAuthor"):
        item=items[0]
        block=item.get("restoreBlock")
        other=item.get("replacement") or ""
        if (block=="duplicate" and re.fullmatch(r"t3_[a-z0-9]+",other) and other!=item.get("id")):
            url="https://redd.it/"+other[3:]
            match={"same":"the same title and text","title":"the same title but different text"}.get(
                item.get("match"),"similar wording")
            return Plan(f"I’d leave the original down. Their [newer post]({url}) is live with {match}.",
                        f"Hey! I can see your newer post is up. We’ll leave the first one down so the discussion stays in one place. {url}",
                        close=True)
        if block=="frequent":
            return Plan("They posted several times in one day. Check for a live version before restoring this one.")
        if block=="duplicate":
            return Plan("Another submission matches this one. I couldn’t verify that it’s live, so I’d compare the two before restoring either.")
        if block=="unavailable" and not network_case(thread):
            return Plan("Reddit didn’t return their recent posts. Check for a live copy before approving the original.")
    if unban_ack(thread):
        return Plan("I’d close this. We lifted the ban and they thanked us. Nothing left to answer.",archive_first=True)
    if (
        ban.get("banned")
        and not ban.get("permanent")
        and ban.get("until")
        and (len(messages) > 1 or notice)
        and re.search(
            r"(?i)\b(?:saw|read|found|got|it was in)\b.{0,40}\b(?:notice|notification|message|requests?)\b",
            last,
        )
        and re.search(
            r"(?i)\b(?:thanks|thank you|appreciate|understandable|understood|fair enough|fair play|makes sense)\b", last
        )
        and not re.search(
            r"(?i)\?|\b(?:but|except|appeal|however|please|unban|what|review|when|could|can you|would you|help|unfair|disagree|still|why|how|reconsider|mistake)\b",
            last,
        )
    ):
        return Plan(
            "They found the temporary ban notice and acknowledged it. No open question. Close, or send a quick thanks.",
            "Thanks for understanding!",
            archive_first=True,
        )
    if (
        ban.get("banned") and not ban.get("permanent") and last
        and not re.search(r"(?i)\b(?:review|dispute|appeal|reassess|mistake|unfair|incorrect|overturn)\b", last)
        and re.search(r"(?i)\b(?:ban(?:ned)?|suspension)\b", thread.get("subject", "") + " " + last)
        and re.search(r"(?i)\b(?:why|what (?:did|was|caused|triggered|led|rule|is|for)|reason|explanation|explain|no notice|what happened)\b", last)
        and not re.search(r"(?i)\b(?:appeal|unban|lift|reconsider|disagree|mistake|unfair|reverse)\b", last)
    ):
        if notice.get("conduct") and not ban.get("permanent") and type(notice.get("days")) is int and notice["days"]>0:
            days = notice["days"]
            draft = f"Hey, the {days}-day ban was for personal attacks under our be kind rule."
            if notice.get("examples"):
                draft += " We included examples in the original ban message."
            return Plan("The original ban message explains the conduct rule. They’re asking why, so point them to it.",
                        draft, close=True)
        if ban_facts(thread).get("conduct"):
            return appeal_review(thread)
        return Plan("I’d use the original notice for the reason and the end date on the active ban for the timing.")

    if status:=acknowledged_approval(thread) or approved_status(thread) or filter_status(thread):
        return status
    if len(items) != 1 or thread.get("sources"):
        return None
    item = items[0]
    if item.get("differentAuthor"):
        return None
    if item.get("notice") and eligible_item(thread) and item["id"].startswith("t1_"):
        match = re.fullmatch(r"(?i).*referral code: ([a-z]{8})", item.get("filter", ""))
        if (
            match
            and re.fullmatch(r"(?:[A-Z][a-z]+){2}", match[1])
            and match[1] in item["label"]
            and not re.search(
                r"(?i)\b(?:referr?al|ref|codes?|invite)\b|https?://", item["label"]
            )
        ):
            return Plan(
                f"AutoMod read “{match[1]}” as a referral code. It looks like a name. I’d put the comment back.",
                f"Hey, sorry about that! AutoMod thought “{match[1]}” was a referral code. We've put your comment back up. "
                + item_url(item),
                item["id"],
            )
    if (
        item["status"] == "locked"
        and item.get("auto_lock")
        and item["id"].startswith("t3_")
    ):
        previous=next((m["text"] for m in reversed(messages) if m["mod"]),None)
        if previous and re.search(r"(?i)\block(?:ed|ing)?\b",previous):
            turn=[]
            for message in reversed(messages):
                if message["mod"]:
                    break
                turn.append(message["text"])
            answer=" ".join(reversed(turn))
            if (len(answer)<180 and "?" not in answer and
                    re.search(r"(?i)\b(?:all good|understood|fair enough|got it|thanks|thank you)\b",answer)
                    and not re.search(r"(?i)\b(?:unlock|reopen|please|why|how|can you|could you|want|still|except|help|appeal|remove|restore)\b",answer)):
                return Plan("I’d close this. We explained the lock and they’re fine leaving it there.",archive_first=True)
            # A follow-up needs a fresh assessment, not the original lock notice.
            return None
        why = "The bot locked the thread after removals from several people."
        # An automatic lock explains the replies, not the post itself.
        # Only suggest addressing violence when directed at people.
        if re.search(
            r"(?i)\b(?:whoever (?:designed|made|built|coded)|(?:the |these )?(?:devs?|developers?|designers?|players?|mods?))"
            r"\b[^.!?\n]{0,65}\b(?:should|needs? to|deserves? to) be (?:taken [^.!?\n]{0,30}and )?"
            r"(?:shot|killed|hanged|stabbed|executed)\b",
            item.get("excerpt",""),
        ):
            return Plan(
                why+" I’d keep it locked and review the post for calling for someone to be hurt under Rule 3.",
                "Hey! The thread locked automatically after we removed several comments. "
                "It’s fine to criticize the game, but please don’t call for someone to get hurt. "+item_url(item),
            )
        return Plan(
            why,
            "Hey, we had to remove comments from several people so the thread locked automatically. "
            + item_url(item),
        )
    return None


def approved_update(item):
    if item["status"]=="approved" and (item["id"].startswith("t3_") or item.get("path")):
        kind = "post" if item["id"].startswith("t3_") else "comment"
        link = item_url(item)
        log = (item.get("history") or "").casefold()
        if REPUTATION_HOLD.casefold() in log:
            return Plan(
                f"Reddit’s reputation filter held the {kind}. It’s approved now. I’d send them the link.",
                f"Hey! Sorry your {kind} got caught in Reddit’s filters. It’s approved and back up now! {link}",
                close=True,
            )
        if "reddit removed" in log:
            return Plan(
                "Reddit caught this one. It’s already up, so I’d send them the link.",
                f"Hey! Looks like Reddit itself caught your {kind}. It’s approved now! {link}",
                close=True,
            )
        if "automoderator removed" in log:
            why = "AutoMod caught it. It’s already up."
            message = f"Hey, sorry about that! Our filter caught your {kind}, but it's approved now. {link}"
            match = re.search(
                r"(?i)possible accusation: ([a-z]{3,20})$",
                item.get("previous_filter", ""),
            )
            if match and match[1].lower() in ("cheat", "cheater", "hack", "hacker"):
                why += f" The filter matched “{match[1]}”."
                message = f"Hey, sorry about that! Our filter caught the word “{match[1]}”. Your {kind} is approved now! {link}"
            return Plan(why,message,close=True)
        if item.get("linked"):
            return Plan(f"The {kind} is approved. I’d send them the link.",
                        f"Hey! Your {kind} is approved now. Here’s the link! {link}", close=True)
    return None


def plan_for(thread, *, just_approved=None):
    if moderator_application(thread):
        if thread.get("applicationReview"):
            return Plan(thread["applicationReview"])
        return Plan("Mod application. Leave it open until a mod has reviewed it. "
                    "Use a private note to discuss it with the other mods.")
    items=thread.get("context",[])
    if (just_approved and thread["canReply"] and len(items)==1 and not restricted(thread)
            and items[0]["id"]==just_approved and not items[0].get("differentAuthor") and (plan:=approved_update(items[0]))):
        return addressed(thread,plan)
    return addressed(thread, _plan_for(thread))


def offline_guidance(thread):
    """Local help when assessment isn't available. Never offer an account or post action."""
    messages=thread["messages"]
    last=messages[-1]["text"] if messages and not messages[-1]["mod"] else ""
    items=thread.get("context",[])
    ban=thread.get("appealInfo") or {}
    if (
        ban.get("banned") and ban.get("permanent") is False and ban.get("until")
        and len(messages)==2 and messages[0]["mod"] and not thread.get("before")
        and not items and len(last)<240 and ban_facts(thread).get("conduct")
        and re.search(r"(?i)\b(?:understand|fair enough|i (?:can )?see|i get|i accept|acknowledged)\b",last)
        and re.search(r"(?i)\b(?:your (?:call|decision)|you(?:’re|'re| are) (?:in charge|the boss)|i(?:’ll|'ll| will) (?:wait|sit it out|be more careful)|i accept (?:it|that))\b[^\w?]*$",last)
        and not re.search(r"(?i)\?|\b(?:please|appeal|why|(?:how|what|when) (?:can|do|did|would|could|should|is|was|will|to)|unfair|wrong|mistake|error|review|unban|reverse|reduce|lift|reconsider|request|threat|report|could|would|can you|abuse|harass\w*)\b",last)
    ):
        return Plan("I’d close this. They’ve acknowledged the ban and haven’t asked us to change anything.",archive_first=True)
    if (not thread.get("single") or ban or thread.get("sources") or items
            or thread.get("community") not in ("pathofexile","pathofexile2")):
        return None
    text=(thread.get("subject","")+" "+last).casefold()
    if re.search(r"\b(?:subreddit ban|banned (?:from|on) (?:here|this sub)|reddit account|hacked (?:client|item)|discord)\b",text):
        return None
    if (re.search(r"\b(?:my|game|poe ?2?|path of exile ?2?) account\b.{0,35}\b(?:hack(?:ed)?|stolen|compromised|locked out)\b",text)
            or re.search(r"\b(?:game|poe ?2?|path of exile ?2?) account\b.{0,32}\b(?:banned|suspended)\b",text)):
        return Plan("This sounds like a game account issue. I’d point them to GGG support.",
                    "Sorry you’re dealing with that! We can’t help with game accounts here. Please contact GGG support directly.")
    if (re.search(r"\b(?:self[ -]?promot\w*|rule 9)\b",text) and
            re.search(r"\b(?:share|sharing|post|posting)\b",text) and
            not re.search(r"\b(?:remov\w*|deleted|banned|violation|warn\w*|appeal|other user|report)\b",text)):
        return Plan("They’re asking before posting. I’d explain Rule 9 without promising approval.",
                    "Hey! We ask that you take part in about 10 discussions outside your own posts each time you promote something, with a maximum of 2 promo posts a week. Give people a reason to check it out in the title, too.")
    return None


def _plan_for(thread):
    if not thread["canReply"]:
        return Plan("This conversation is read only.")
    if known:=clear_outcome(thread):
        return known
    if guidance:=offline_guidance(thread):
        return guidance
    if any(item.get("differentAuthor") for item in thread.get("context",[])):
        return Plan("The link works. Answer the content question without assuming the sender owns the other account.")
    account=thread.get("appealInfo",{})
    if account.get("banned") is False:
        if lifted_ban(thread):
            return Plan("We lifted the ban. I’d answer their follow-up separately and leave the ban off.")
        return Plan("There’s no active ban in this sub. If they’re still blocked, ask what happens when they try to post.",
                    "Hey! You’re not banned here. What happens when you try to post or comment?")
    previous = appeal(thread)
    if previous:
        return previous
    if account.get("banned") and (account.get("permanent") or ban_facts(thread).get("conduct")):
        from .mail_history import audit
        if why:=audit(thread):
            return Plan(why)
        if account.get("permanent") and thread.get("sources"):
            return Plan("I’d pause the permanent ban decision. Judge the linked comment in context, then separate prior bans from any that were reversed.")
        if not account.get("permanent") and account.get("until") and thread.get("sources"):
            return Plan("The notice links the comment below. I’d judge that exchange separately from the prior bans that determined the length.")
        return appeal_review(thread)
    if account and not any(m["mod"] for m in thread["messages"]) and len(thread["messages"][-1]["text"])<150:
        return Plan("Ask what changed before deciding the appeal.",
                    "Hey, what would you like us to reconsider, and what’s changed since the ban?")
    if crossed := crossed_approval(thread):
        return crossed
    if thread.get("sources"):
        if redirect:=bug_redirect(thread):
            return redirect
        if any(item.get("differentAuthor") and item["status"]!="deleted" for item in thread["sources"]):
            return Plan("The linked post is from another account. I’d only answer questions about the public rules here.")
        return Plan("The earlier link is for reference. Approval is unavailable from this conversation.")
    manual = inspect_removal(thread)
    if manual:
        return manual
    items = thread.get("context", [])
    if len(items) == 1:
        item = items[0]
        key = item["id"]
        if item["status"]=="approved":
            if not item.get("linked"):
                return Plan("This one’s up, but they didn’t link it. Is it the one they mean or a repost?")
            if not thread.get("single"):
                return Plan("The linked item’s up. I’d answer their follow-up before closing this.")
            return Plan("The linked item’s up. If they asked about the removal, explain what triggered it.")
        draft = draft_for(thread)
        if draft:
            return Plan("The linked item has a confirmed status. Send an update.", draft)
        if "cited_by_mod" in item:
            if item.get("edited"):
                return Plan("The linked post has been edited and is still down. Compare the edit with our last request before restoring it.")
            return Plan("The earlier link matches the removed item. The removal still stands.")
        if not item["linked"] and key.startswith("t3_"):
            return Plan("One recent post matches the author. Confirm it before taking action.",
                        "Hey, is this the post you mean? https://redd.it/"+key[3:])
        return Plan("Check the linked item and its removal history before deciding.")
    if same_versions(items):
        return Plan("Both versions hit the same filter. If it got this wrong, put just one version back up.")
    if focus:=review_focus(thread):
        if focus.get("cited_by_mod"):
            if ("removal reason added" in focus.get("history","") and
                    any(re.search(r"(?i)\brule\s*5\b",m["text"]) for m in thread["messages"] if not m["mod"])):
                if (len(focus.get("excerpt","").split())>=175 and len(shared:=shared_sections(thread))>=2 and not thread.get("appealInfo") and not thread.get("sources")
                        and re.search(r"(?i)\bupdate\b",focus.get("label",""))
                        and not re.search(r"(?i)\b(?:what.s new|what.s changed|since (?:my )?last|changelog|changes since)\b",
                                          focus.get("excerpt","")[:550])):
                    examples=" and ".join(shared[:2])
                    return Plan(f"I wouldn’t call this short under Rule 5. Both posts cover {examples}. I’d suggest leading with what changed.",
                                f"You're right, you put real detail into this. Sorry the removal message made it sound like you hadn't! "
                                f"Your earlier post already covers {examples}. Could you lead with what’s changed since that post?")
                return Plan("They’re appealing Rule 5 on the removed post we linked. Leave the approved post alone.")
            return Plan("The post we linked is down. The other one’s up. I’d review the removal on the one we linked.")
        return Plan("One post is still down. I’d review that removal separately from the approved post.")
    if items:
        return Plan("These are different items. Match their question to the right one before taking action.")
    draft = draft_for(thread) or (ASK_LINK if offer_link_request(thread) else None)
    if draft:
        return Plan("No matching item found. Ask for the permalink.",draft)
    if any(m["mod"] for m in thread["messages"]):
        return Plan("Manual reply needed. No matching post or comment was available for this follow-up.")
    if thread.get("messages"):
        return Plan("I’d handle this one directly. There’s no verified item to act on.")
    return Plan("No member message on this turn. I’d close it without replying.")
