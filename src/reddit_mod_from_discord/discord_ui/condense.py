"""/condense: see what today's posts would add to the feedback megathread, then publish that with a button.

Another app in the subreddit keeps the megathread. It reads today's posts, groups them by topic and
writes a draft that only mods can see. This asks it for one and says when it's ready. It's a dry run
that can't be published unless the mod picks for-real, and then nothing changes in public until
someone presses the button.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from reddit_mod_from_discord.acting import acting_discord_user
from reddit_mod_from_discord.discord_ui.report_view import _spawn
from reddit_mod_from_discord.permissions import is_allowed_moderator

if TYPE_CHECKING:
    from reddit_mod_from_discord.bot import RedditModBot, SetupRuntime

logger = logging.getLogger("reddit_mod_from_discord")

_POLL_S = 15
# Reading a busy day of posts takes a few minutes. The app gives up on its own before this.
_TIMEOUT_S = 25 * 60


def _runtimes(bot: RedditModBot, interaction: discord.Interaction) -> list[SetupRuntime]:
    """The setups here that take feedback requests from this person."""
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    return [
        runtime for runtime in bot._get_runtimes_for_guild(interaction.guild_id or 0)
        if runtime.settings.feedback_requests and is_allowed_moderator(member, runtime.allowed_role_ids)
    ]


def condense_command(bot: RedditModBot) -> app_commands.Command:
    @app_commands.rename(for_real="for-real")
    @app_commands.describe(
        subreddit="Whose megathread to update",
        for_real="True drafts an update you can publish. Without it, this is a dry run that changes nothing.",
    )
    async def callback(interaction: discord.Interaction, subreddit: str, for_real: bool = False) -> None:
        name = subreddit.strip().removeprefix("/").removeprefix("r/").lower()
        runtime = next((r for r in _runtimes(bot, interaction) if r.settings.reddit_subreddit.lower() == name), None)
        if runtime is None:
            await interaction.response.send_message("You can't do that for this subreddit here.", ephemeral=True)
            return
        perms = interaction.app_permissions
        if not (perms.view_channel and perms.send_messages and perms.read_message_history):
            await interaction.response.send_message("I can't reply in this channel. Use this in one I can see.", ephemeral=True)
            return
        acting_discord_user.set(interaction.user.id)
        await interaction.response.send_message(
            f"{'Drafting' if for_real else 'Dry run: drafting'} the r/{runtime.settings.reddit_subreddit} "
            "feedback megathread from today's posts. I'll reply here when it's ready to read."
        )
        # Interaction messages can only be edited for 15 minutes, and replied to like any other.
        message = await (await interaction.original_response()).fetch()
        _spawn(_run(runtime, message, interaction.user, "draft" if for_real else "preview"), "feedback draft")

    async def autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = [runtime.settings.reddit_subreddit for runtime in _runtimes(bot, interaction)]
        return [app_commands.Choice(name=f"r/{n}", value=n) for n in names if current.lower() in f"r/{n}".lower()]

    command = app_commands.Command(
        name="condense",
        description="See what today's posts would add to the feedback megathread. A dry run unless you pick for-real.",
        callback=callback,
    )
    command.autocomplete("subreddit")(autocomplete)
    return command


class PublishDraftButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"condense:(?P<setup_id>[^:]+):(?P<drafted_at>.+)",
):
    """Carries which draft it publishes, so it works after a restart and never publishes another one."""

    def __init__(self, setup_id: str, drafted_at: str) -> None:
        super().__init__(discord.ui.Button(
            label="Publish and remove duplicates",
            style=discord.ButtonStyle.primary,
            custom_id=f"condense:{setup_id}:{drafted_at}",
        ))
        self.setup_id = setup_id
        self.drafted_at = drafted_at

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> PublishDraftButton:
        return cls(match["setup_id"], match["drafted_at"])

    async def callback(self, interaction: discord.Interaction) -> None:
        runtime = next(
            (r for r in _runtimes(interaction.client, interaction) if r.setup_id == self.setup_id), None  # type: ignore[arg-type]
        )
        if runtime is None or interaction.message is None:
            await interaction.response.send_message("Allowed mod role required.", ephemeral=True)
            return
        acting_discord_user.set(interaction.user.id)
        await interaction.response.edit_message(view=None)
        _spawn(_run(runtime, interaction.message, interaction.user, "publish", self), "feedback publish")


async def _run(
    runtime: SetupRuntime, message: discord.Message, user: discord.abc.User,
    action: str, button: PublishDraftButton | None = None,
) -> None:
    """Send the request, wait for its answer and reply with it."""
    try:
        answer = await _ask(runtime, action, button.drafted_at if button else None)
    except Exception as exc:
        logger.warning("Feedback %s failed for %s: %s", action, runtime.setup_id, exc)
        answer = {"isDone": False, "message": f"That didn't work: {exc}"}

    drafted_at = answer.get("draftedAt")
    if button and not answer.get("isDone"):
        # Put the button back, so a failure doesn't cost the draft.
        await message.edit(view=_publish_view(runtime.setup_id, button.drafted_at))

    text = f"{user.mention} r/{runtime.settings.reddit_subreddit}: {answer.get('message')}"
    if drafted_at:
        text += "\nRead it first, and change anything you like in it. Publishing updates the megathread and removes the posts marked [x]."
    elif action == "preview" and answer.get("isDone"):
        text += "\nTo get a draft you can publish, pick `for-real: True`."
    await message.reply(
        text[:2000], suppress_embeds=True, **({"view": _publish_view(runtime.setup_id, str(drafted_at))} if drafted_at else {}),
        allowed_mentions=discord.AllowedMentions(users=[user], replied_user=False),
    )


def _publish_view(setup_id: str, drafted_at: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(PublishDraftButton(setup_id, drafted_at))
    return view


async def _ask(runtime: SetupRuntime, action: str, drafted_at: str | None) -> dict[str, Any]:
    request_id = await runtime.reddit.request_feedback(action, drafted_at)  # type: ignore[union-attr]
    deadline = time.monotonic() + _TIMEOUT_S
    while time.monotonic() < deadline:
        await asyncio.sleep(_POLL_S)
        try:
            answer = await runtime.reddit.feedback_answer(request_id)  # type: ignore[union-attr]
        except Exception as exc:
            # One failed read costs nothing. The next one is seconds away.
            logger.info("Could not read the feedback answer, trying again: %s", exc)
            continue
        if answer:
            return answer
    raise TimeoutError("no answer from the feedback app. Check its job status on Reddit.")
