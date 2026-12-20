"""A private, read-only review of just the posts in a topic alert."""
import asyncio
import re

import discord


def alert_posts(embeds, subreddit):
    if not embeds:
        return None
    head = re.fullmatch(r"r/(\w+) · (\d+) of today's top posts\n([^\n]{3,80})", embeds[0].title or "")
    if not head or head[1].casefold() != subreddit.casefold():
        return None
    ids = [i for e in embeds for i in re.findall(r"\]\(https://redd\.it/([a-z0-9]{3,16})\)", e.description or "")]
    if not 5 <= len(ids) <= 50 or len(ids) != int(head[2]) or len(set(ids)) != len(ids):
        return None
    return head[3], ids


async def review_topic(runtime, topic, ids):
    rows = []
    for i, key in enumerate(ids):
        if i:
            await asyncio.sleep(.4)
        try:
            p = await runtime.reddit.review_state("t3_" + key)
            if (p.get("kind") != "submission" or p.get("name") != "t3_" + key or
                    p.get("removed") or p.get("removed_by_category") or p.get("author") in (None, "[deleted]")):
                continue
            n = int(p["num_comments"])
            title = " ".join(re.sub(r"[^\w ,!?.'’:+/-]", " ", p["title"]).replace("_", " ").split())
            if not title:
                continue
            rows.append((key, title, n, bool(p.get("locked"))))
        except Exception:
            continue
    active = sorted((r for r in rows if not r[3]), key=lambda r: -r[2])
    keep = [r for r in active if r[2] > 0][:3]
    card = discord.Embed(title=topic, colour=discord.Colour.blurple())
    if keep:
        card.description = (f"**Keep the busiest {'discussion' if len(keep)==1 else 'discussions'} open.** "
                            "Point new repeats here. Leave separate examples and fixes up.")
        for key, title, n, _ in keep:
            label = title if len(title) <= 92 else title[:89].rstrip() + "…"
            card.add_field(name=f"{n:,} comment{'s' if n!=1 else ''}",
                           value=f"[{label}](https://redd.it/{key})", inline=False)
    else:
        card.description = "No open discussion with replies to point people to yet. Leave these alone."
    rest = len(active)-len(keep)
    if rest:
        card.add_field(name=f"{rest} other open thread{'s' if rest!=1 else ''}",
                       value="Sharing a topic alone isn’t enough to remove them.", inline=False)
    notes = [f"{len(active)} of {len(ids)} open"]
    if len(rows)>len(active):
        notes.append(f"{len(rows)-len(active)} locked")
    if len(rows)<len(ids):
        notes.append(f"{len(ids)-len(rows)} hidden or unavailable")
    card.set_footer(text=" · ".join(notes+["No changes made"]))
    return card


def preview_text(markdown, ids):
    """Extract only public lines for the alert, never the moderator checklist."""
    text, marker, checklist = markdown.partition("\nAITOMOD-DUPLICATES-START")
    if not marker or not text.startswith("**This is a dry run.**") or "AITOMOD-DUPLICATES-END" not in checklist:
        return []
    wanted = set(ids)
    reviewed = set(re.findall(r"(?m)^\* \[[ xX]\] https://[^\s]+/comments/([a-z0-9]+)/",checklist))
    if not wanted.issubset(reviewed):
        return []
    heading = last = ""
    lines = []
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
        elif line.lstrip().startswith(("- ", "* ")) and wanted.intersection(
                re.findall(r"/comments/([a-z0-9]+)/",line)):
            if heading and heading != last:
                lines.append("**"+heading+"**")
                last = heading
            lines.append(line)
    if not lines:
        return [discord.Embed(title="No text proposed for these posts",
                              description="All were reviewed. None appears in the public draft.")]
    pages = []
    for line in lines:
        # Keep complete lines and working links together.
        if len(line)>3800:
            return []
        if not pages or len(pages[-1])+len(line)>3800:
            pages.append(line)
        else:
            pages[-1]+="\n"+line
    return [discord.Embed(title="Proposed public text" if i==0 else "Public text continued",
                          description=page,colour=discord.Colour.green()) for i,page in enumerate(pages)]


async def read_preview(runtime, ids, answer=None):
    try:
        if answer is None:
            answer = await runtime.reddit._feedback_page("feedback_request_status")
        if not answer or not answer.get("isDone"):
            return []
        match = re.search(r"/wiki/([a-zA-Z0-9_/]+_preview)\b",answer.get("message",""))
        if not match:
            return []
        raw = await runtime.reddit._call("wiki",page=match[1])
        return preview_text(raw.get("content") or "",ids)
    except Exception:
        return []


async def show_review(interaction, review, drafts):
    # Discord limits the total embed length per message.
    review.title = "Mod recommendation · " + review.title
    items = drafts+[review]
    if len(items)<=10 and sum(map(len,items))<5600:
        await interaction.edit_original_response(content=None,embeds=items,
                                                 allowed_mentions=discord.AllowedMentions.none())
        return
    await interaction.edit_original_response(content=None,embed=items[0],
                                             allowed_mentions=discord.AllowedMentions.none())
    for page in items[1:]:
        await interaction.followup.send(embed=page,allowed_mentions=discord.AllowedMentions.none())
