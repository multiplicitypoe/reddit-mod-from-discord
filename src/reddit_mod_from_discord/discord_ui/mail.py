"""Private modmail. A channel role alone never grants access to mail."""
from __future__ import annotations

import re
from typing import Any

import discord
from discord import app_commands

from reddit_mod_from_discord.acting import acting_discord_user

DENIED = "You need the configured mod channel, a mod role and a linked Reddit account with mail permission."
UNCERTAIN = "Reply unconfirmed. Check the thread in Reddit before trying again."
PRIVATE = dict(ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)


def resolve(bot, interaction, sub: str, owner: int):
    member = interaction.user
    if not isinstance(member, discord.Member) or member.id != owner or not interaction.guild_id:
        return None
    roles = {r.id for r in member.roles}
    matches = [r for r in bot._get_runtimes_for_guild(interaction.guild_id)
               if r.settings.reddit_subreddit.casefold() == sub.casefold()
               and r.settings.discord_mod_channel_id and r.settings.discord_mod_channel_id == interaction.channel_id
               and r.allowed_role_ids.intersection(roles) and r.settings.reddit_mod_accounts.get(owner)
               and hasattr(r.reddit, "inbox")]
    return matches[0] if len(matches) == 1 else None


def plain(value: str) -> str:
    # Keep quoted user content separate from controls. Disable link previews and pings.
    text = re.sub(r"[\x00-\x09\x0b-\x1f\u202a-\u202e\u2066-\u2069]", "", value)
    return discord.utils.escape_markdown(text.replace("@", "@\u200b").replace("<", "‹"), ignore_links=False)


def render(sub, thread):
    parts = [f"r/{sub} • u/{plain(thread['member'])} • {plain(thread['subject'] or '(no subject)')[:200]}"]
    room = 1600
    messages = []
    for m in reversed(thread["messages"]):
        text = plain(m["text"]).replace("\n", "\n> ")
        line = ("Mod team" if m["mod"] else "Member") + "\n> " + text
        if room < 100:
            break
        messages.append(line if len(line) <= room else line[:room - 1] + "…")
        room -= len(messages[-1]) + 2
    return "\n\n".join(parts + list(reversed(messages)))


def suggestion(text: str) -> str | None:
    # A narrow editable prompt, never an automatic decision about the content.
    if re.fullmatch(r"(?i)\s*(?:hi[,! ]+)?(?:why (?:was|is) my (?:post|comment) (?:removed|hidden)|"
                    r"my (?:post|comment) (?:was removed|is hidden|isn't showing up))[?.! ]*", text):
        return "Hey, could you send a link to the post or comment so we can check what happened?"
    return None


async def dispatch(bot, interaction, sub: str, owner: int, *, appeals=False, conversation=None, reply=None):
    await interaction.response.defer(ephemeral=True, thinking=True)
    runtime = resolve(bot, interaction, sub, owner)
    if not runtime:
        await interaction.followup.send(DENIED, **PRIVATE)
        return
    token = acting_discord_user.set(owner)
    try:
        if reply is not None:
            revision, body = reply
            sent = await runtime.reddit.reply_to_mail(conversation, revision, body)
            text = "Replied as the mod team. The thread stays open." if sent else UNCERTAIN
            view = None
        elif conversation:
            thread = await runtime.reddit.open_mail(conversation)
            text = render(sub, thread)
            view = thread_view(bot, sub, owner, thread)
        else:
            items = (await runtime.reddit.inbox(appeals=appeals))["items"]
            folder = "Appeals" if appeals else "Inbox"
            text = f"r/{sub} • {folder} • {len(items)} recent conversations. Opening one leaves it unread."
            view = inbox_view(bot, sub, owner, items) if items else None
    except Exception:
        # Never log private bodies or exception payloads from the mail API.
        text = UNCERTAIN if reply is not None else "Mail unavailable. Check access or open the thread in Reddit."
        view = None
    finally:
        acting_discord_user.reset(token)
    await interaction.followup.send(text, **({"view": view} if view else {}), **PRIVATE)


def inbox_view(bot, sub, owner, items):
    view = discord.ui.View(timeout=300)
    options = [discord.SelectOption(label=" ".join(plain(i["subject"] or "").split())[:90] or "(no subject)",
                description=(i["updated"] or "")[:16], value=i["id"]) for i in items[:25]]
    menu = discord.ui.Select(placeholder="Open a conversation privately", options=options)

    async def select(interaction):
        await dispatch(bot, interaction, sub, owner, conversation=menu.values[0])

    menu.callback = select
    view.add_item(menu)
    return view


def thread_view(bot, sub, owner, thread):
    view = discord.ui.View(timeout=300)
    cid = thread["id"]
    view.add_item(discord.ui.Button(label="Full thread in Reddit", url=f"https://mod.reddit.com/mail/all/{cid}"))
    if thread["canReply"] and thread["messages"]:
        button = discord.ui.Button(label="Write reply", style=discord.ButtonStyle.primary)
        revision = thread["revision"]
        draft = suggestion(thread["messages"][-1]["text"]) if thread.get("single") and "http" not in (thread["subject"] or "").lower() else None

        async def compose(interaction):
            if not resolve(bot, interaction, sub, owner):
                await interaction.response.send_message(DENIED, ephemeral=True)
                return
            await interaction.response.send_modal(Reply(bot, sub, owner, cid, revision, draft))

        button.callback = compose
        view.add_item(button)
    return view


class Reply(discord.ui.Modal):
    def __init__(self, bot, sub, owner, cid, revision, draft):
        super().__init__(title=f"Send as r/{sub} mod team", timeout=300)
        self.bot, self.sub, self.owner, self.cid, self.revision = bot, sub, owner, cid, revision
        self.body = discord.ui.TextInput(label="Submit sends this reply to the member",
                                        style=discord.TextStyle.paragraph, max_length=1800, default=draft)
        self.add_item(self.body)

    async def on_submit(self, interaction):
        await dispatch(self.bot, interaction, self.sub, self.owner, conversation=self.cid,
                       reply=(self.revision, self.body.value))


def mail_command(bot: Any) -> app_commands.Command:
    @app_commands.describe(subreddit="Community to check", appeals="Open appeals instead of the main inbox")
    async def callback(interaction: discord.Interaction, subreddit: str, appeals: bool = False):
        sub = subreddit.strip().removeprefix("/").removeprefix("r/").lower()
        await dispatch(bot, interaction, sub, interaction.user.id, appeals=appeals)

    return app_commands.Command(name="modmail", description="Open your private modmail inbox.", callback=callback)
