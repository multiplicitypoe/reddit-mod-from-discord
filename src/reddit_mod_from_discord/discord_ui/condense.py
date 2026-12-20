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

from .topic_review import alert_posts, review_topic, read_preview, show_review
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


def _private_options(bot, user_id):
    return [r for r in bot._runtimes.values()
            if r.settings.feedback_requests and r.settings.feedback_dm_user_id == user_id
            and user_id in r.settings.reddit_mod_accounts and r.allowed_role_ids]


async def _still_allowed(bot, runtime, uid):
    if runtime not in _private_options(bot, uid):
        return False
    guild = bot.get_guild(runtime.guild_id)
    if not guild:
        return False
    try:
        member = await guild.fetch_member(uid)
    except discord.HTTPException:
        return False
    return is_allowed_moderator(member, runtime.allowed_role_ids)


async def _private_preview(bot, interaction, setup_id, *, alert=False):
    # Never accept a draft/publish parameter or caller-supplied destination in a DM.
    if interaction.guild_id is not None or not isinstance(interaction.channel, discord.DMChannel):
        await interaction.response.send_message("Open the original private suggestion.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    uid = interaction.user.id
    runtime = next((r for r in _private_options(bot, uid) if r.setup_id == setup_id), None)
    if not runtime or not await _still_allowed(bot, runtime, uid):
        await interaction.edit_original_response(content="I couldn't verify your mod access.")
        return
    sub = runtime.settings.reddit_subreddit
    if alert:
        message = interaction.message
        scope = (alert_posts(message.embeds, sub)
                 if message and message.author.id == bot.user.id else None)
        if not scope:
            await interaction.edit_original_response(content="I couldn't identify the posts on this alert.")
            return
        await interaction.edit_original_response(content=f"Checking the {len(scope[1])} linked posts…")
        card, drafts = await asyncio.gather(review_topic(runtime,*scope),read_preview(runtime,scope[1]))
        if not drafts:
            await interaction.edit_original_response(content="Preparing the actual draft for these posts. Nothing will be published.")
            token = acting_discord_user.set(uid)
            try:
                async with asyncio.timeout(660):
                    answer = await _ask(runtime, "preview", None)
                    drafts = await read_preview(runtime,scope[1],answer)
            except Exception:
                logger.warning("Could not confirm topic draft for %s",runtime.setup_id)
            finally:
                acting_discord_user.reset(token)
        if not drafts:
            drafts = [discord.Embed(title="Public text unavailable",
                                    description="I couldn't verify a draft covering this whole group. No changes made.")]
        if not await _still_allowed(bot, runtime, uid):
            await interaction.edit_original_response(content="I couldn't verify your mod access.")
            return
        await show_review(interaction,card,drafts)
        return
    message = await interaction.edit_original_response(
        content=f"Preparing today's r/{sub} feedback preview. Nothing will be published or removed.")
    acting_discord_user.set(uid)
    _spawn(_private_result(bot, runtime, uid, message), "private feedback preview")


async def _private_result(bot, runtime, uid, message):
    try:
        answer = await _ask(runtime, "preview", None)
        if not await _still_allowed(bot, runtime, uid):
            return
        text = str(answer.get("message") or "Check the feedback job on Reddit.")
    except Exception:
        logger.warning("Could not confirm private feedback preview for %s", runtime.setup_id)
        text = "I couldn't confirm the preview. Check the feedback job on Reddit before trying again."
    # A draft can outlive the interaction token. Reply to our own DM using the bot.
    await message.channel.send(text[:1950], reference=message.to_reference(fail_if_not_exists=False),
                               allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)


class PreviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"feedback-preview:(?P<setup_id>[^:]+)"):
    def __init__(self, setup_id):
        super().__init__(discord.ui.Button(label="Preview text + review", style=discord.ButtonStyle.primary,
                                          custom_id=f"feedback-preview:{setup_id}"))
        self.setup_id=setup_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["setup_id"])

    async def callback(self, interaction):
        await _private_preview(interaction.client, interaction, self.setup_id, alert=True)


def preview_view(setup_id):
    view=discord.ui.View(timeout=None)
    view.add_item(PreviewButton(setup_id))
    return view


def condense_command(bot: RedditModBot) -> app_commands.Command:
    async def start(interaction, name, for_real):
        if interaction.guild_id is None:
            runtime = next((r for r in _private_options(bot, interaction.user.id)
                            if r.settings.reddit_subreddit.lower()==name), None)
            if for_real or not runtime:
                await interaction.response.send_message("DMs only support private previews for linked communities. Use the mod channel for a publishable draft.", ephemeral=True)
                return
            await _private_preview(bot, interaction, runtime.setup_id)
            return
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
        message = await (await interaction.original_response()).fetch()
        _spawn(_run(runtime, message, interaction.user, "draft" if for_real else "preview"), "feedback draft")

    def options(interaction):
        if interaction.guild_id is None:
            return _private_options(bot,interaction.user.id)
        return _runtimes(bot,interaction)

    @app_commands.rename(for_real="for-real")
    @app_commands.describe(subreddit="Leave blank to pick a community",
                           for_real="In the mod channel only. Make a draft that can be published.")
    async def callback(interaction: discord.Interaction, subreddit: str = "", for_real: bool = False) -> None:
        name = subreddit.strip().lower().removeprefix("/").removeprefix("r/")
        if name:
            await start(interaction,name,for_real)
            return
        choices = [discord.SelectOption(label="r/"+r.settings.reddit_subreddit,value=r.settings.reddit_subreddit.lower())
                   for r in options(interaction)][:25]
        if not choices:
            await interaction.response.send_message("No linked communities available here.",ephemeral=True)
            return
        view = discord.ui.View(timeout=300)
        picker = discord.ui.Select(placeholder="Choose a subreddit",options=choices)
        async def choose(click):
            if click.user.id != interaction.user.id:
                await click.response.send_message("Run your own command.",ephemeral=True)
                return
            await start(click, picker.values[0], for_real)
        picker.callback = choose
        view.add_item(picker)
        await interaction.response.send_message("Choose a subreddit.",view=view,ephemeral=True)

    async def autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        names = [runtime.settings.reddit_subreddit for runtime in options(interaction)]
        return [app_commands.Choice(name=f"r/{n}", value=n) for n in names if current.lower() in f"r/{n}".lower()][:25]

    command = app_commands.Command(name="condense",description="Preview today's feedback. Leave the subreddit blank for a picker.",callback=callback)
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
