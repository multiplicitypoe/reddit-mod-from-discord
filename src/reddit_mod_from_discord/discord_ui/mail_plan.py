"""Moderator-facing suggestions. Never fed to the automatic reply job."""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime

from .mail import ASK_LINK, draft_for, offer_link_request


@dataclass(frozen=True)
class Plan:
    why: str
    draft: str | None = None
    post: str | None = None
    close: bool = False
    manual: bool = False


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
                f"Hey, sorry for the confusion. The mod team reviewed your appeal on {stamp}. "
                f"The ban still stands. You can ask us to review it again on {next_date}.", close=True)


def item_url(item):
    if item["id"].startswith("t3_"):
        return "https://redd.it/"+item["id"][3:]
    return "https://www.reddit.com"+item["path"]


def eligible_item(thread):
    items = thread.get("context",[])
    if len(items)!=1 or not thread.get("canReply"):
        return None
    item=items[0]
    if (item.get("restorable") and item.get("filter") and item["status"] in ("removed","filtered")
            and not re.search(r"shadowban|ban evasion",item["filter"],re.I)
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
                f"Hey, thanks for flagging this. I’ve reviewed your {kind} and put it back up. "
                +item_url(thread["context"][0]),post,manual=True)


def plan_for(thread):
    if not thread["canReply"]:
        return Plan("This conversation is read only.")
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
        if key.startswith("t1_") and item.get("path") and item["status"]=="approved":
            return Plan("Comment approved. Confirm the link before replying.",
                        "Hey, your comment is back up. "+item_url(item),close=True)
        if re.fullmatch(r"t3_[a-z0-9]+", key):
            url = "https://redd.it/"+key[3:]
            if item["status"]=="approved":
                return Plan("The post is approved. Confirm the link and close if this resolves it.",
                            f"Hey, this post is approved now. Let us know if you still can’t see it. {url}",close=True)
        draft = draft_for(thread)
        if draft:
            return Plan("The linked item has a confirmed status. Send an update.", draft)
        if not item["linked"] and key.startswith("t3_"):
            return Plan("One recent post matches the author. Confirm it before taking action.",
                        "Hey, is this the post you mean? https://redd.it/"+key[3:])
        return Plan("Check the linked item and its removal history before deciding.")
    if items:
        return Plan("Multiple matches. Confirm which item the member means before acting.")
    draft = draft_for(thread) or (ASK_LINK if offer_link_request(thread) else None)
    if draft:
        return Plan("No matching item found. Ask for the permalink.",draft)
    if any(m["mod"] for m in thread["messages"]):
        return Plan("Check the follow-up against the last team reply. Close only if nothing needs an answer.")
    return Plan("No reliable draft. Check the request before replying or choose a quick reply to edit.")
