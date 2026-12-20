"""One opt-in, silent review list per mod channel. Never make a Reddit decision."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re

import discord

from .held import candidates

log = logging.getLogger(__name__)
_ID = re.compile(r"t3_[a-z0-9]{1,20}")
_SIGNAL = re.compile(r"(removed|game|replies):(t3_[a-z0-9]{1,20})")
_LABEL = {"removed": "Check removal", "game": "Check game", "replies": "Check replies"}
_HELD = {"automod_filtered", "reddit"}


def _inputs(rows, page, now):
    """The log supplies hold times. The queue also catches unknown rules and log gaps."""
    items = {}
    logged = {key: (stamp, label) for key, stamp, label in candidates(rows)}
    for key, (stamp, label) in logged.items():
        if stamp <= now - 900:
            items[key] = [stamp, label, False, ""]
    for row in page.get("held", [])[:100]:
        if not isinstance(row, dict):
            continue
        key = row.get("id")
        if not isinstance(key, str) or not _ID.fullmatch(key):
            continue
        stamp, label = logged.get(key, (row.get("created"), "Filtered"))
        if type(stamp) is int and 0 < stamp <= now - 900:
            items[key] = [stamp, label, row.get("busy") is True, ""]
    for entry in page.get("entries", [])[:50]:
        if not isinstance(entry, dict) or not isinstance(entry.get("member"), str):
            continue
        match = _SIGNAL.fullmatch(entry["member"])
        score = entry.get("score")
        if not match or type(score) not in (int, float) or not (now - 21600 < score / 1000 <= now):
            continue
        action, key = match.groups()
        existing = items.setdefault(key, [int(score / 1000), "", True, ""])
        existing[2] = True
        if not existing[3] or action == "removed":
            existing[3] = action
    return items


def _describe(item, state):
    _, label, _, action = item
    if not state.get("author") or state["author"] == "[deleted]":
        return ""
    category = state.get("removed_by_category")
    if category in {"deleted", "author", "content_takedown", "anti_evil_ops"}:
        return ""
    if not state.get("approved") and category in _HELD:
        return label or "Filtered"
    hidden = state.get("removed") or category
    if action == "removed" and hidden and not state.get("approved"):
        return _LABEL[action]
    if not hidden and action in {"game", "replies"}:
        return _LABEL[action]
    return ""


async def _section(runtime, store, cache, now):
    # Cache terminal checks until a new signal. Keep unresolved items across
    # log expiry and restart. Failures are retried, oldest check first.
    rows = await store.recent_post_actions(runtime.setup_id, now - 86400)
    try:
        page = await runtime.reddit.review_attention()
    except Exception:
        log.warning("Could not read discussion checks for %s", runtime.setup_id)
        page = None
    items = _inputs(rows, page or {}, now)
    # A cold start can expose months of stale queue entries. Keep them
    # visible as a separate count without making hundreds of Reddit calls.
    # Never age a pending check off the list merely because it turned a day old.
    older = [key for key, (stamp, _, busy, _) in items.items()
             if stamp < now - 86400 and not busy and key not in cache]
    for key in older:
        del items[key]
    for key, old in list(cache.items()):
        if key not in items:
            if old["result"] != "" and old["item"][1]:
                items[key] = old["item"][:3] + [""]
            else:
                del cache[key]
    for key, item in items.items():
        if key not in cache or cache[key]["item"] != item:
            cache[key] = {"item": item, "checked": 0, "result": None}
    queue_ids = {row.get("id") for row in (page or {}).get("held", [])[:100]
                 if isinstance(row, dict) and isinstance(row.get("id"), str)}
    due = sorted(
        (key for key, old in cache.items()
         if old["result"] != "" and now - old["checked"] >= 60),
        key=lambda key: (cache[key]["checked"], not items[key][2], key not in queue_ids, items[key][0]),
    )
    for i, key in enumerate(due[:8]):
        if i:
            await asyncio.sleep(0.5)
        old = cache[key]
        old["checked"] = now
        try:
            state = await runtime.reddit.review_state(key)
            if "approved" not in state:
                raise ValueError("Missing state")
            old["result"] = _describe(items[key], state)
            title = re.sub(r"[^a-z0-9]", "", str(state.get("title") or "").casefold())
            old.pop("group", None)
            if old["result"] and len(title) >= 24 and state.get("author"):
                # Group related links visually. Never deduplicate decisions.
                old["group"] = hashlib.sha256(f"{state['author']}:{title}".encode()).hexdigest()
            old["active"] = (state.get("num_comments") or 0) >= 50
            old["failed"] = False
        except Exception:
            old["failed"] = True
    lines = []
    outstanding = 0
    for key, old in cache.items():
        stamp, _, busy, _ = old["item"]
        if old["result"] is None or old.get("failed"):
            outstanding += 1
        if not old["result"]:
            continue
        busy = busy or old.get("active")
        mark = "**Busy** · " if busy else ""
        lines.append((not busy, stamp, f"{mark}[{old['result']}](https://redd.it/{key[3:]}) · <t:{stamp}:R>",
                      old.get("group", key), key))
    sub = runtime.settings.reddit_subreddit
    queue = f"[r/{sub}](https://www.reddit.com/r/{sub}/about/modqueue/)"
    tail = []
    if older:
        tail.append(f"{len(older)} older in queue")
    if page and page.get("full"):
        tail.append("Queue snapshot full")
    if not page and lines:
        tail.append("Queue snapshot unavailable")
    if outstanding and (lines or tail or any(c.get("failed") for c in cache.values())):
        tail.append(f"{outstanding} awaiting checks")
    if not lines and not tail:
        return ""
    header = f"**{queue}** · {len(lines)}" + "".join(f" · {s}" for s in tail)
    groups = {}
    shown_count = 0
    for _, _, text, group, key in sorted(lines):
        if group in groups:
            if len(groups[group]) > 260:
                continue
            groups[group] += f" · [same title](https://redd.it/{key[3:]})"
        elif len(groups) < 10:
            groups[group] = text
        else:
            continue
        shown_count += 1
    shown = list(groups.values())
    if len(lines) > shown_count:
        shown.append(f"+ {len(lines) - shown_count} more. Open the queue above.")
    return "\n".join([header, *shown])


async def update_review(channel, runtimes, store, now):
    message_id, previous, checks = await store.review_card(channel.id)
    sections = []
    for runtime in runtimes:
        section = await _section(runtime, store, checks.setdefault(runtime.setup_id, {}), now)
        if section:
            sections.append(section)
    body = "\n\n".join(sections) or "No outstanding checks on this list."
    if len(body) > 4000:
        body = body[:3900].rsplit("\n", 1)[0] + "\nOpen the mod queues for the full list."
    if (sections or message_id) and body != previous:
        embed = discord.Embed(title="Posts to check", description=body)
        embed.set_footer(text="Filtered posts after 15 min · Busy thread checks for 6h · Review on Reddit")
        mentions = discord.AllowedMentions.none()
        if message_id:
            try:
                await channel.get_partial_message(message_id).edit(embed=embed, allowed_mentions=mentions)
            except discord.NotFound:
                message_id = None
        if not message_id and sections:
            sent = await channel.send(embed=embed, allowed_mentions=mentions, silent=True)
            message_id = sent.id
    await store.save_review_card(channel.id, message_id, body, checks)
