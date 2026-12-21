"""Read-only evidence from earlier turns. Never expand the set of actionable items."""
from __future__ import annotations

import asyncio
import re

from .mail import add_history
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
