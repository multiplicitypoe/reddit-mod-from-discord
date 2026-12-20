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


def plan_for(thread):
    if not thread["canReply"]:
        return Plan("This conversation is read only.")
    previous = appeal(thread)
    if previous:
        return previous
    items = thread.get("context", [])
    if len(items) == 1:
        item = items[0]
        key = item["id"]
        if re.fullmatch(r"t3_[a-z0-9]+", key):
            url = "https://redd.it/"+key[3:]
            reason = (item.get("filter") or "").casefold()
            excerpt = item.get("excerpt", "").casefold()
            title = item["label"].casefold()
            if item.get("restorable") and thread.get("single"):
                if (reason == "short question" and len(title)>80 and
                        re.search(r"\b(?:psa|tip|guide)\b",excerpt+" "+title) and
                        re.search(r"\b(?:will|can|gives|allows)\b",title)):
                    return Plan("Approve if this is the right post. AutoMod caught a short question, "
                                "but the title also explains a mechanic other players can use.",
                                "Hey, thanks for pointing this out. The question filter caught your post, "
                                f"but the tip is useful on its own. I’ve put it back up. {url}",key)
                if (re.fullmatch(r"(?:\[warning\] )?price check thread: this is worth",reason)
                        and re.search(r"this is worth it\b",excerpt) and
                        re.search(r"\b(?:pob|build|passive tree)\b",excerpt)
                        and not re.search(r"how much|price check|worth selling|what.s it worth",title+" "+excerpt)):
                    return Plan("Approve if this is the right post. The price check filter matched "
                                "“this is worth” in “this is worth it” in a build explanation.",
                                "Hey, sorry about that. Our price check filter picked up “this is worth” "
                                f"in your build explanation. I’ve put the post back up. {url}",key)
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
    return Plan("No confirmed match or prior decision. Read the conversation before replying.")
