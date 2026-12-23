"""Read-only evidence from earlier turns. Never expand the set of actionable items."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone

from .mail import _NOTICE, _minutes, add_history
from .mail_history import gather_history
from .mail_plan import moderator_application, restricted, review_focus

LINK = re.compile(
    r"(?i)(?<![\w./])https://(?:redd\.it/(?P<short>[a-z0-9]{1,16})"
    r"|(?:(?:www|old|new)\.)?reddit\.com/(?:r/(?P<sub>\w+)/)?comments/"
    r"(?P<post>[a-z0-9]{1,16})(?:/[^/\s?#)]{0,240}(?:/(?P<comment>[a-z0-9]{1,16}))?)?)"
    r"(?=[/?#\s)\]>.,!]|$)"
)


def references(thread, community):
    known = set()
    for message in reversed(thread["messages"]):
        for match in LINK.finditer(message["text"]):
            if match["sub"] and match["sub"].casefold() != community.casefold():
                continue
            ref = ("t1_" + match["comment"] if match["comment"] else
                   "t3_" + (match["post"] or match["short"])).lower()
            if ref not in known:
                known.add(ref)
                yield ref, message["mod"]


REMOVED = re.compile(r"(?i)\b(?:remov\w*|delet\w*|taken? down|took (?:it|my \w+) down|filter\w*|hid(?:den|e)|censor\w*)\b")


def linked_elsewhere(thread, community):
    """A post they compare theirs with, on a community we also run."""
    for message in reversed(thread.get("messages", [])):
        if not message["mod"]:
            for match in LINK.finditer(message["text"]):
                if match["sub"] and match["post"] and not match["comment"] and match["sub"].casefold() != community.casefold():
                    return match["sub"].casefold(), "t3_" + match["post"].lower()
            return None


async def background(runtime, store, thread, partners=lambda: ()):
    """Which removal they mean, when they didn't link it. Reading only, it never adds something to act on."""
    community = runtime.settings.reddit_subreddit
    last = next((m for m in reversed(thread.get("messages", [])) if not m["mod"]), None)
    if (not last or not thread.get("canReply") or thread.get("appealInfo") or restricted(thread) or moderator_application(thread)
            or thread.get("context") or any(not x.get("differentAuthor") for x in thread.get("sources", []))):
        return
    text = LINK.sub("", (thread.get("subject") or "") + " " + last["text"])
    if not (re.search(r"(?i)\b(?:my|mine|the|own) ?(?:own )?(?:post|thread)?\b", text) and re.search(r"(?i)\b(?:posts?|thread|mine)\b", text)
            and REMOVED.search(text)):
        return
    try:
        wrote = datetime.fromisoformat(last["date"].replace("Z", "+00:00"))
        async with asyncio.timeout(8):
            post = await store.removed_post(runtime.setup_id, thread["member"], wrote.timestamp())
            if not post:
                return
            state = await runtime.reddit.review_state(post["fullname"])
            if state.get("author", "").casefold() != thread["member"].casefold() or not state.get("removed"):
                return
    except Exception:
        return
    notice = next((m for line in reversed(post["action_log"]) if (m := _NOTICE.fullmatch(line))), None)
    own = dict(id=post["fullname"], title=state.get("title") or post["title"], text=(state.get("body") or post["snippet"])[:3500],
               score=post.get("score"), comments=post.get("num_comments"), rule=notice and notice[2], why=(post.get("advice") or {}).get("why"))
    if notice:
        gap = wrote - datetime.strptime(notice[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        own["when"] = f"{_minutes(round(gap.total_seconds() / 60))} before they wrote"
    thread["own_post"] = own
    if other := linked_elsewhere(thread, community):
        partner = next((r for r in partners() if r.settings.reddit_subreddit.casefold() == other[0]), None)
        try:
            async with asyncio.timeout(6):
                item = await partner.reddit.review_state(other[1])
            made = datetime.fromtimestamp(float(item["created_utc"]), timezone.utc)
            thread["compared"] = dict(id=other[1], title=item.get("title"), community=other[0], posted=made.strftime("%B %Y"),
                                      status="removed" if item.get("removed") else "up", text=(item.get("body") or "")[:900])
        except Exception:
            return


async def gather(runtime, store, thread, related=()):
    """Only validate direct permalinks through this installation, never fetch user URLs."""
    if moderator_application(thread) or not thread.get("canReply") or restricted(thread):
        return
    community = runtime.settings.reddit_subreddit
    existing={item["id"]:item for item in thread.get("context",[])}
    refs=[]
    for ref, mod in references(thread,community):
        if ref in existing:
            existing[ref]["cited_by_mod"]=mod
        elif len(refs)<2:
            refs.append((ref,mod))

    async def load(ref, mod, runtime=runtime, *, expanded=False):
        community = runtime.settings.reddit_subreddit
        try:
            async with asyncio.timeout(12):
                item = await runtime.reddit.review_state(ref)
                if item.get("name") != ref or item.get("subreddit", "").casefold() != community.casefold():
                    return None
                if mod and ref.startswith("t3_") and item.get("author")=="[deleted]":
                    # Keep the team's own citation, without attributing the post or recovering deleted text.
                    return dict(id=ref, linked=True, cited_by_mod=True, status="deleted",
                                label="Post linked by the team", differentAuthor=True)
                if not item.get("author") or item["author"] == "[deleted]":
                    return None
                category = item.get("removed_by_category")
                if category in {"author", "deleted", "content_takedown", "anti_evil_ops"}:
                    return None
                different = item["author"].casefold() != thread["member"].casefold()
                # Only carry a member's explicit post link across turns. Never import
                # another account's comments, enforcement history or ban evidence.
                if different and (mod or not ref.startswith("t3_") or thread.get("appealInfo")
                                  or not any(m["mod"] for m in thread["messages"])):
                    return None
                comment = ref.startswith("t1_")
                path = item.get("permalink") or ""
                if comment and not re.fullmatch(r"/r/\w+/comments/[\w/-]+", path):
                    return None
                body = item.get("body") or ""
                if body in ("[deleted]", "[removed]"):
                    return None
                # Edits and disclosures are often appended after the original post.
                limit=6200 if expanded else 3000
                preview = body if len(body)<=limit else body[:limit-1300]+" [middle omitted] "+body[-1200:]
                extra = await runtime.reddit.fetch_comment_extras(ref) if comment else {}
                data = dict(id=ref, linked=True, path=path, cited_by_mod=mod,
                            status="approved" if item.get("approved") else
                            "filtered" if category in {"reddit", "automod_filtered"} else
                            "removed" if item.get("removed") or category else "visible",
                            label=body[:3000] if comment else item.get("title", ""),
                            excerpt="" if comment else preview, parent=extra.get("parent_body"))
                if different:
                    return dict(data, differentAuthor=True)
                evidence = {"context": [data]}
                await add_history(store, runtime.setup_id, evidence)
                if not restricted(evidence):
                    return data
        except Exception:
            # A missing or inaccessible source must never authorize a decision.
            return None
    # The mail API also cuts unedited posts at 1300 characters. Recover the
    # argument behind a disputed title without expanding unrelated history.
    # Keep the original identifier, eligibility and revision for the action check.
    comparison=review_focus(thread)
    for ref,item in list(existing.items())[:2]:
        prefix=item.get("excerpt") or ""
        dispute=(len(existing)==1 and item.get("linked") and not item.get("differentAuthor")
                 and item["status"] in ("removed","filtered") and len(prefix)>=1280)
        if (ref.startswith("t3_") and not thread.get("appealInfo")
                and (len(prefix)>=1280 or item.get("contentHash"))
                and (comparison or dispute or ("cited_by_mod" in item and item.get("edited")))):
            fresh=await load(ref,item.get("cited_by_mod",False),expanded=bool(comparison or dispute))
            if (fresh and fresh.get("label")==item["label"] and
                    (not dispute or fresh["status"]==item["status"]) and
                    fresh.get("excerpt","").startswith(prefix.rstrip()) and
                    bool(fresh.get("differentAuthor"))==bool(item.get("differentAuthor"))):
                item["excerpt"]=fresh["excerpt"]
    thread["sources"] = [row for row in await asyncio.gather(*(load(*ref) for ref in refs)) if row]
    await gather_history(runtime,store,thread,related,load)


def continuation(thread):
    """A second envelope is a lead, never sufficient evidence to close it."""
    messages = thread.get("messages", [])
    if (len(messages) != 1 or messages[0]["mod"] or not thread.get("canReply")
            or thread.get("before") or thread.get("appealInfo") or restricted(thread)
            or thread.get("context") or thread.get("sources")
            or not re.match(r"(?i)^part\s*(?:2|two)\b", thread.get("subject") or "")):
        return
    intro, _, rest = messages[0]["text"].strip().partition("\n")
    subjects = re.findall(r'["“]([^"”]{12,100})["”]', intro)
    if (len(subjects) != 1 or len(intro) > 350 or "?" in intro or len(rest.strip()) < 200
            or not re.search(r"(?i)\b(?:continuation|continued|part (?:two|2))\b", intro)):
        return
    return subjects[0].rstrip(".").casefold(), rest


async def original_request(runtime, store, thread):
    """Only link a continuation fully present in the same sender's linked post."""
    part = continuation(thread)
    if not part:
        return
    subject, text = part
    try:
        async with asyncio.timeout(6):
            items = (await runtime.reddit.inbox(appeals=False))["items"]
            matches = [i["id"] for i in items if (i.get("subject") or "").rstrip(".").casefold() == subject]
            if len(matches) != 1 or matches[0] == thread["id"]:
                return
            cid = matches[0]
            peer = await runtime.reddit.open_mail(cid)
            member = thread["member"].casefold()
            if (not member or peer["id"] != cid or peer["member"].casefold() != member
                    or peer["subject"].rstrip(".").casefold() != subject or not peer.get("canReply")
                    or restricted(peer) or peer.get("appealInfo") or peer.get("before")
                    or len(peer.get("context", [])) != 1 or not peer.get("messages")
                    or any(m["mod"] for m in peer["messages"])):
                return
            item = peer["context"][0]
            if not item.get("linked") or item.get("differentAuthor") or not item["id"].startswith("t3_"):
                return
            raw = await runtime.reddit.review_state(item["id"])
            if (raw["name"] != item["id"] or raw["subreddit"].casefold() != runtime.setup_id
                    or raw["author"].casefold() != member or raw["title"] != item["label"]
                    or raw.get("removed_by_category") in ("deleted", "author", "content_takedown", "anti_evil_ops")):
                return

            def words(body):
                return " ".join(re.findall(r"\w+", body.casefold()))

            fragment = words(text)
            # Reddit's plain-text copy can omit the URLs behind linked words.
            # Keep the link labels. Never drop text from the continuation.
            posted = re.sub(r"\]\(https?://[^)\s]+\)", "]", raw["body"])
            if len(fragment) < 160 or f" {fragment} " not in f" {words(posted)} ":
                return
            row = await store.mail_card(runtime.setup_id, cid)
            topic = await store.mail_topic(runtime.setup_id, cid)
            if (row and not row["closed"] and not row["answered"] and row["revision"] == peer["revision"]
                    and topic and topic["starter"] and topic["panel"]):
                return f"https://discord.com/channels/{runtime.guild_id}/{topic['starter']}/{topic['panel']}"
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, AttributeError):
        return
