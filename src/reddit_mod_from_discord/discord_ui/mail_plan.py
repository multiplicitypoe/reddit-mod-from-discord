"""Moderator-facing suggestions. Never fed to the automatic reply job."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace
from datetime import datetime

from .mail import PRIVATE_SIGNAL, ASK_LINK, draft_for, offer_link_request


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
    first = first_reply(thread)
    return replace(plan, draft=member_copy(plan.draft, first),
                   other_reply=member_copy(plan.other_reply, first))


def appeal(thread):
    prior = next((m for m in reversed(thread["messages"][:-1]) if m["mod"]), None)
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
    if (not item.get("differentAuthor") and item.get("restorable") and item.get("filter") and item["status"] in ("removed","filtered")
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


def next_step(thread):
    items=thread.get("context",[])
    if network_case(thread):
        return Plan("AutoMod matched the network rule. Is this a connection problem or did the title trip the filter by mistake?")
    if (thread.get("appealInfo") or {}).get("banned"):
        return Plan("I’d compare what they’re disputing with the original ban message before changing the ban.")
    return _plan_for(thread)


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
            why=("They’re on our ban evasion list. I’d leave it in place if they’re still going after people. "
                 f"Here are {recent}. Please keep the flag private.")
        elif rules and "conduct" in rules:
            why=("We’re still filtering their comments for repeated rule breaks. It won’t wear off. "
                 f"I’d look at {recent} before lifting it.")
        elif rules:
            why=f"AutoMod’s still catching everything they post here. I’d check {recent} before lifting it."
        elif rules==[]:
            why="AutoMod caught them before, but I couldn’t find them on our current lists. Check their latest removal."
        elif pattern:
            why=f"Our ban-evasion rule caught {len(pattern['ids'])} of {pattern['total']} recent items. " if pattern.get("evasion") else "AutoMod caught them before. "
            why+=f"I couldn’t verify the current list. Here are {recent}."
        else:
            why=f"Our filter caught this one. I’d check {recent} and make sure it’s off before asking them to try again."
        return Plan(why,archive_first=True)
    messages = thread.get("messages", [])
    last = messages[-1]["text"] if messages and not messages[-1]["mod"] else ""
    ban = thread.get("appealInfo") or {}
    notice = thread.get("banNotice") or {}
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
        ban.get("banned") and last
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
        return Plan("Check the original ban message before answering. We couldn't verify the reason from the member's message.")

    if len(items) != 1:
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
                f"AutoMod read “{match[1]}” as a referral code. Check the sentence. It looks like a name.",
                f"Hey, sorry about that! AutoMod thought “{match[1]}” was a referral code. We've put your comment back up. "
                + item_url(item),
                item["id"],
            )
    if (
        item["status"] == "locked"
        and item.get("auto_lock")
        and item["id"].startswith("t3_")
    ):
        why = "The bot locked the thread after removals from several people."
        if re.search(
            r"(?i)\b(?:shot|shoot|kill|murder|executed|hanged|stabbed)\b",
            item.get("excerpt", ""),
        ):
            why += " Check the post itself for violent language before considering an unlock."
        return Plan(
            why,
            "Hey, we had to remove comments from several people so the thread locked automatically. "
            + item_url(item),
        )
    return None


def confirmed_update(item):
    # Only after a moderator chose approval on this card. Incoming mail still
    # needs a decision about what the person is actually asking.
    if item["status"]=="approved" and (item["id"].startswith("t3_") or item.get("path")):
        kind = "post" if item["id"].startswith("t3_") else "comment"
        link = item_url(item)
        log = (item.get("history") or "").casefold()
        if "reddit removed" in log:
            return Plan(
                "Reddit removed it. It's approved now. The log doesn't explain why Reddit flagged it.",
                f"Hey! Sorry, looks like Reddit itself removed your {kind}. Not sure why, but it's approved now! {link}",
                close=True,
            )
        if "automoderator removed" in log:
            why = "AutoMod caught it and it's already approved."
            message = f"Hey, sorry about that! Our filter caught your {kind}, but it's approved now. {link}"
            match = re.search(
                r"(?i)possible accusation: ([a-z]{3,20})$",
                item.get("previous_filter", ""),
            )
            if match and match[1].lower() in ("cheat", "cheater", "hack", "hacker"):
                why += f" The filter matched “{match[1]}”."
                message = f"Hey, sorry about that! Our filter caught the word “{match[1]}”. Your {kind} is approved now! {link}"
            return Plan(why,message,close=True)
    return None


def plan_for(thread, *, just_approved=None):
    items=thread.get("context",[])
    if (just_approved and thread["canReply"] and len(items)==1 and not restricted(thread)
            and items[0]["id"]==just_approved and not items[0].get("differentAuthor") and (plan:=confirmed_update(items[0]))):
        return addressed(thread,plan)
    return addressed(thread, _plan_for(thread))


def _plan_for(thread):
    if not thread["canReply"]:
        return Plan("This conversation is read only.")
    if known:=clear_outcome(thread):
        return known
    if any(item.get("differentAuthor") for item in thread.get("context",[])):
        return Plan("The link works. Answer the content question without assuming the sender owns the other account.")
    account=thread.get("appealInfo",{})
    if account.get("banned") is False:
        return Plan("No current ban shown here. Check whether the member means another community.",
                    "Hey, we don’t see an active ban here. Could you share the message you’re seeing?")
    previous = appeal(thread)
    if previous:
        return previous
    if account and not any(m["mod"] for m in thread["messages"]) and len(thread["messages"][-1]["text"])<150:
        return Plan("Ask what changed before deciding the appeal.",
                    "Hey, what would you like us to reconsider, and what’s changed since the ban?")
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
        if not item["linked"] and key.startswith("t3_"):
            return Plan("One recent post matches the author. Confirm it before taking action.",
                        "Hey, is this the post you mean? https://redd.it/"+key[3:])
        return Plan("Check the linked item and its removal history before deciding.")
    if same_versions(items):
        return Plan("Both versions hit the same filter. If it got this wrong, put just one version back up.")
    if items:
        return Plan("These are different items. Match their question to the right one before taking action.")
    draft = draft_for(thread) or (ASK_LINK if offer_link_request(thread) else None)
    if draft:
        return Plan("No matching item found. Ask for the permalink.",draft)
    if any(m["mod"] for m in thread["messages"]):
        return Plan("I couldn’t match their follow-up to a post or comment. The last team reply is above.")
    if thread.get("messages"):
        return Plan("No linked item or prior decision here. If they’re asking about a removal, get the permalink first.")
    return Plan("No member message on this turn. I’d close it without replying.")
