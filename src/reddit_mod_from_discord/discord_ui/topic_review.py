"""A private, read-only review of just the posts in a topic alert."""

import asyncio
import io
import re

import discord


def alert_posts(embeds, subreddit):
    if not embeds:
        return None
    head = re.fullmatch(
        r"r/(\w+) · (\d+) of today's top posts\n([^\n]{3,80})", embeds[0].title or ""
    )
    if not head or head[1].casefold() != subreddit.casefold():
        return None
    ids = [
        i
        for e in embeds
        for i in re.findall(
            r"\]\(https://redd\.it/([a-z0-9]{3,16})\)", e.description or ""
        )
    ]
    if not 5 <= len(ids) <= 50 or len(ids) != int(head[2]) or len(set(ids)) != len(ids):
        return None
    return head[3], ids


async def open_posts(runtime, ids):
    rows = []
    # Pace the starts, not the ends. Slow RPCs no longer add their full
    # latency to every subsequent post. Keep concurrency small on the relay.
    pool = asyncio.Semaphore(3)

    async def read(key):
        try:
            async with pool:
                p = await runtime.reddit.review_state("t3_" + key)
            if (
                p.get("kind") != "submission"
                or p.get("name") != "t3_" + key
                or p.get("removed")
                or p.get("removed_by_category")
                or p.get("locked")
                or p.get("spam")
                or p.get("nsfw")
                or not p.get("author")
                or p["author"] == "[deleted]"
                or p.get("body") in ("[deleted]", "[removed]")
            ):
                return None
            title = " ".join(
                re.sub(r"[^\w ,!?.'’:+/-]", " ", p["title"]).replace("_", " ").split()
            )
            if title:
                return key, title, int(p["num_comments"])
        except Exception:
            return None

    async with asyncio.TaskGroup() as tasks:
        for key in ids:
            if rows:
                await asyncio.sleep(0.4)
            rows.append(tasks.create_task(read(key)))
    return sorted((t.result() for t in rows if t.result()), key=lambda r: -r[2])


def link(post, limit=84):
    key, title, _ = post
    label = title.encode("utf-16-le")[: 2 * limit].decode("utf-16-le", "ignore")
    if label != title:
        label = label.rstrip() + "…"
    return f"[{label}](https://redd.it/{key})"


def draft(topic, rows, anchors):
    main = [p for p in rows if p[0] in anchors]
    other = [p for p in rows if p[0] not in anchors]
    title = f"Feedback thread · {topic}"
    body = (
        "Hey! A few threads about this have come up today. If you’re running into the same thing, "
        "please share your experience here. What happened, and what would you like to see change?"
        "\n\n**Join an existing discussion**\n\n"
        + "\n".join("- " + link(p) for p in main)
    )
    if other:
        body += "\n\n**More from the community**\n\n" + "\n".join(
            "- " + link(p) for p in other
        )
    return title, body


def preview(topic, rows, count, anchors=None):
    anchors = anchors or [p[0] for p in rows[:3]]
    card = discord.Embed(title=topic, colour=discord.Colour.blurple())
    if len(rows) < 5:
        card.description = "I’d skip a feedback thread. Fewer than five linked posts are still open and readable."
    else:
        card.description = (
            "**Keep these discussions open.** Point new repeats here. "
            "Keep posts that add examples or fixes, even when the topic overlaps."
        )
    for p in rows:
        if p[0] in anchors:
            card.add_field(
                name=f"{p[2]:,} comment{'s' if p[2] != 1 else ''}",
                value=link(p),
                inline=False,
            )
    card.set_footer(text=f"{len(rows)} of {count} open · No changes made")
    if len(rows) < 5:
        return [card], []
    title, body = draft(topic, rows, anchors)
    # Show the complete post, split at Markdown line boundaries on large alerts.
    pages = [""]
    for line in body.splitlines(keepends=True):
        if len((pages[-1] + line).encode("utf-16-le")) > 7300:
            pages.append("")
        pages[-1] += line
    embeds = [card] + [
        discord.Embed(
            title=title if i == 0 else "Continued",
            description=part,
            colour=discord.Colour.green(),
        )
        for i, part in enumerate(pages)
    ]
    embeds[1].set_author(name="Reddit draft · Private preview")
    # Discord's total embed cap is shared across the message. A large set still
    # gets the full, copyable Markdown attachment and every source link.
    if sum(len(str(e.to_dict()).encode("utf-16-le")) for e in embeds) > 11600:
        embeds = [
            card,
            discord.Embed(
                title=title,
                description=body.split("**More from")[0]
                + f"All {len(rows)} links are in the attached draft.",
            ),
        ]
    return embeds, [
        discord.File(
            io.BytesIO((title + "\n\n" + body).encode()), filename="feedback.txt"
        )
    ]


class Focus(discord.ui.View):
    def __init__(self, topic, rows, count, allowed):
        super().__init__(timeout=840)
        # Discord selects hold 25 entries. Larger groups still include every post in the file.
        picks = {}
        for offset in range(0, len(rows), 25):
            group = rows[offset : offset + 25]
            menu = discord.ui.Select(
                placeholder="Choose discussions to feature"
                + (f" · {offset + 1}–{offset + len(group)}" if len(rows) > 25 else ""),
                min_values=1,
                max_values=min(3, len(group)),
                options=[
                    discord.SelectOption(
                        label=f"{p[2]} · "
                        + p[1].encode("utf-16-le")[:156].decode("utf-16-le", "ignore"),
                        value=p[0],
                    )
                    for p in group
                ],
            )

            async def update(click, selector=menu, page=offset):
                await click.response.defer()
                if not await allowed(click):
                    return
                picks[page] = list(selector.values)
                featured = [k for group_picks in picks.values() for k in group_picks]
                if len(featured) > 3:
                    # Retain the current choice and as many previous selections as fit.
                    other_keys = [k for k in featured if k not in selector.values]
                    featured = (list(selector.values) + other_keys)[:3]
                    for page_id, values in picks.items():
                        picks[page_id] = [k for k in values if k in featured]
                for child in self.children:
                    for option in child.options:
                        option.default = option.value in featured
                embeds, files = preview(topic, rows, count, featured)
                await click.edit_original_response(
                    embeds=embeds,
                    attachments=files,
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            menu.callback = update
            self.add_item(menu)
