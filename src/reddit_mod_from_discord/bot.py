from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from functools import partial
from logging.handlers import TimedRotatingFileHandler
import time
from pathlib import Path
from dataclasses import dataclass, field

import discord
import prawcore
from discord import app_commands
from dotenv import load_dotenv

from reddit_mod_from_discord.config import ResolvedSettings, Settings, load_settings, resolve_settings
from reddit_mod_from_discord import report_preview, undecided
from reddit_mod_from_discord.devvit_alerts import parse_alert
from reddit_mod_from_discord.acting import cause, pressed
from reddit_mod_from_discord.discord_ui import automatic, dispute, english, fixed_posts, last_look, post_advice, tool_posts
from reddit_mod_from_discord.discord_ui.card_edits import EDITS
from reddit_mod_from_discord.discord_ui.topics import check_topics
from reddit_mod_from_discord.discord_ui.held import held_command
from reddit_mod_from_discord.discord_ui.report_list import reports_command
from reddit_mod_from_discord.discord_ui.review import review_alerts, still_pending
from reddit_mod_from_discord.discord_ui.mail import mail_command
from reddit_mod_from_discord.discord_ui.mail_topics import Inbox
from reddit_mod_from_discord.discord_ui.mail_cards import Decision, MailCards, MARKER as MAIL_MARKER
from reddit_mod_from_discord.discord_ui.condense import PreviewButton, PublishDraftButton, condense_command
from reddit_mod_from_discord.discord_ui.report_view import _spawn, ReportView, deleted_post, report_title, build_report_message, expired_menu, MessageRef, notice_form, restore_notice, show_reasons
from reddit_mod_from_discord.logging_filters import install_discord_reconnect_log_compaction
from reddit_mod_from_discord.models import ReportViewPayload, ReportedItem
from reddit_mod_from_discord.permissions import is_allowed_moderator
from reddit_mod_from_discord.devvit_client import DevvitApiError, DevvitRedditService
from reddit_mod_from_discord.reddit_client import DemoRedditService, RedditService
from reddit_mod_from_discord.safety import sanitize_http_url
from reddit_mod_from_discord.store import BotStore, ViewRecord

logger = logging.getLogger("reddit_mod_from_discord")

# Modlog actions that mean a report was genuinely dealt with. Deliberately
# excludes editflair, lock, distinguish and similar, which happen on items whose
# report is still outstanding: closing on those would hide live reports.
_RESOLVING_MODLOG_ACTIONS = frozenset(
    {
        "approvelink",
        "approvecomment",
        "removelink",
        "removecomment",
        "spamlink",
        "spamcomment",
        "ignorereports",
        "snoozereports",
    }
)
_MODLOG_ACTION_RE = re.compile(r": (\w+) \[modlog\]")

# prune_views previously ran only inside _restore_views, so between restarts the
# alert_views table grew without bound and every expired view stayed in the
# refresh set. After 50 days of uptime that was 225 items being re-queried
# against Reddit every poll cycle. The TTL itself is unchanged.
_VIEW_PRUNE_INTERVAL_S = 30 * 60

# How long to keep watching a card after it is closed. Moderators reverse
# themselves within minutes and reconsider hours later, and both were being
# missed. Costs nothing per card: the modlog cache is read, not Reddit.
_HANDLED_WATCH_S = 24 * 3600
_REFRESH_GAP_S = 0.25

_REMOVING_ACTIONS = ("removelink", "removecomment", "spamlink", "spamcomment")
_APPROVING_ACTIONS = ("approvelink", "approvecomment")


def newest_resolving_action(lines) -> str | None:
    """The most recent modlog action that says how an item ended up.

    The store hands these over oldest first, because that is the order they read
    in on the card, so the newest is at the end. Walking them front to back
    returned the oldest action instead: a post removed and then put back a
    couple of minutes later resolved as removed, and stayed that way.
    """
    for line in reversed(list(lines)):
        match = _MODLOG_ACTION_RE.search(str(line))
        if match and match.group(1) in _RESOLVING_MODLOG_ACTIONS:
            # A filter appears as a removal in the log. Never fall through
            # to an older decision. Check current state on the next refresh.
            if (match.group(1) == "removelink"
                    and str(line)[:match.start()].casefold().endswith(" - u/automoderator")):
                return None
            return match.group(1)
    return None


def status_after(action: str) -> tuple[bool, bool] | None:
    """What (removed, approved) should read as after this action on Reddit.

    None for the actions that say nothing about whether the item is up, such as
    adding a removal reason or ignoring reports.
    """
    if action in _REMOVING_ACTIONS:
        return (True, False)
    if action in _APPROVING_ACTIONS:
        return (False, True)
    return None


@dataclass
class SetupRuntime:
    setup_id: str
    guild_id: int
    settings: ResolvedSettings
    reddit: RedditService | DemoRedditService
    allowed_role_ids: set[int]
    poll_task: asyncio.Task[None] | None
    warm_task: asyncio.Task[None] | None
    poll_lock: asyncio.Lock
    modlog_disabled: bool = False
    refresh_cursor: int = 0
    topic_window: int = -1
    review_cursor: int = 0
    mail_check: float = 0
    checked_at: float = field(default_factory=time.monotonic)
    pending_advice: dict = field(default_factory=dict)
    tool_check: float = 0
    seen_tools: set[str] = field(default_factory=set)


def refresh_batch(
    refs: list[tuple[str, int, int]], skip: set[str], cursor: int,
) -> tuple[list[tuple[str, int, int]], int]:
    """Keep half the poll for recent reports and rotate the rest by stable message ID."""
    pending = [ref for ref in refs if ref[0] not in skip]
    if len(pending) <= 50:
        return pending, 0
    older = sorted(pending[25:], key=lambda ref: (ref[2] <= cursor, ref[2]))[:25]
    return pending[:25] + older, older[-1][2]


DEVVIT_RELAY_RETRY_DELAYS_S = (0, 15, 30, 60)
CHECKS_LATE_S = 600
UNDECIDED_EVERY_S = 300
_WEBHOOK_ID = re.compile(r"/webhooks/(\d+)/")


async def log_press(bot, interaction: discord.Interaction) -> None:
    """Every press, form and command, also the ones that change nothing on Reddit."""
    try:
        pressed(interaction)
        why = dict(cause.get() or {}, channel=interaction.channel_id)
        names = {r.settings.reddit_mod_accounts.get(interaction.user.id) for r in bot._get_runtimes_for_guild(interaction.guild_id or 0)}
        entry = await bot.store.log_action(setup="discord", op="press", target=str(why["card"] or interaction.channel_id),
                                           moderator=next(iter(names - {None}), None), why=why, sent={})
        await bot.store.finish_action(entry, "ok")
    except Exception as exc:
        logger.warning("Could not log a button press (%s)", type(exc).__name__)


class RedditModBot(discord.Client):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        intents.message_content = os.getenv("DISCORD_MAIL_MIRROR") == "1"
        super().__init__(intents=intents)
        self.settings = settings
        self.tree = app_commands.CommandTree(self)
        self.store = BotStore(settings.db_path)
        self._settings_cache: dict[str, ResolvedSettings] = {}
        self._runtimes: dict[str, SetupRuntime] = {}
        self._runtimes_by_guild: dict[int, list[str]] = {}
        self.mail_cards = MailCards(self)
        self._startup_done = False
        self._last_view_prune = 0.0

    async def setup_hook(self) -> None:
        # Before connecting, so a button pressed during a restart always finds its card.
        await self.store.connect()
        self._ensure_runtimes()
        self.add_view(self.mail_cards.view(register=True))
        self.add_view(Inbox())
        await self._restore_views()

    async def on_ready(self) -> None:
        if self._startup_done:
            logger.info("Reconnected as %s", self.user)
            return
        self._startup_done = True

        logger.info("Logged in as %s", self.user)

        await self._register_commands()
        await self._validate_guild_settings()

        if self.settings.demo_mode:
            for runtime in self._runtimes.values():
                guild = self.get_guild(runtime.guild_id)
                if guild is None:
                    continue
                await self._post_demo_example(guild, runtime)
            logger.info("Demo mode active; polling disabled")
            return

        for runtime in self._runtimes.values():
            guild = self.get_guild(runtime.guild_id)
            if guild is None:
                continue
            runtime.poll_task = asyncio.create_task(self._poll_loop(guild, runtime))
            runtime.warm_task = asyncio.create_task(self._warm_removal_reasons_loop(runtime))
        if os.getenv("ALERT_DM_USER_ID"):
            _spawn(self._watch_checks(int(os.environ["ALERT_DM_USER_ID"])), "report check watch")

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        try:
            # Updates wait until nobody has pressed anything for a few minutes.
            Path(self.settings.db_path).with_name("last-press").touch()
        except (AttributeError, OSError):
            pass
        await log_press(self, interaction)
        card = expired_menu(interaction)
        if not card:
            return
        notice = notice_form(interaction)
        # A form's answer goes to the card itself, so anything to say about it is sent separately.
        await interaction.response.defer(**({} if notice else dict(thinking=True, ephemeral=True)))

        async def say(content):
            if notice:
                await interaction.followup.send(content, ephemeral=True)
            else:
                await interaction.edit_original_response(content=content)

        unavailable = ("Nothing was sent. Press the button on the card again." if notice else
                       "That menu expired. Check the original card before trying again.")
        try:
            row = await self.store.get_view(card)
            if not row or row.guild_id != interaction.guild_id or row.channel_id != interaction.channel_id:
                await say(unavailable)
                return
            payload = ReportViewPayload.from_dict(row.payload)
            runtime = self._runtimes.get(payload.setup_id or str(row.guild_id))
            member = interaction.user if isinstance(interaction.user, discord.Member) else None
            if (not runtime or runtime.guild_id != row.guild_id or runtime.settings.discord_mod_channel_id != row.channel_id
                    or not is_allowed_moderator(member, runtime.allowed_role_ids)):
                await say(unavailable)
                return
            if payload.handled:
                await say("This card was already handled. Nothing else was sent.")
                return
            view = ReportView(payload, self.store, runtime.reddit, runtime.allowed_role_ids,
                              demo_mode=self.settings.demo_mode)
            ref = MessageRef(card,row.channel_id,row.guild_id)
            if not notice:
                await show_reasons(interaction, view, ref, recovered=True)
                return
            form = await restore_notice(interaction, view, ref, *notice)
        except Exception as exc:
            logger.warning("Could not reopen a removal reason menu (%s)", type(exc).__name__)
            await say(unavailable)
            return
        if not form:
            await say(unavailable)
            return
        logger.info("Sending a notice form that was open during a restart")
        # Reports its own problems. A failure here can follow a sent notice, so never say nothing was sent.
        await form.on_submit(interaction)

    async def on_message(self, message: discord.Message) -> None:
        """Turn an alert posted by the Devvit app into this bot's own card."""
        if message.webhook_id is None and message.guild and isinstance(message.channel,discord.Thread):
            if not message.author.bot and message.type in (discord.MessageType.default,discord.MessageType.reply):
                await self.mail_cards.discussion(message)
            return
        if message.webhook_id is None or message.guild is None or not message.embeds:
            return
        if message.webhook_id in self._devvit_webhook_ids():
            for embed in message.embeds:
                marker = MAIL_MARKER.fullmatch(embed.footer.text or "")
                if marker:
                    await self.mail_cards.relay(message, marker)
                    return
                if edit := fixed_posts.EDIT_MARKER.fullmatch(embed.footer.text or ""):
                    await self._post_edited(message, edit[1], edit[2])
                    return
        alert = parse_alert(embed.footer.text for embed in message.embeds)
        if alert is None:
            return
        # A webhook the bot was given can post from any channel, so the Devvit app can post to a
        # channel mods can't see and only the card shows up in the mod channel. Any other webhook
        # only counts in a mod channel. The footer's subreddit picks the setup, since several
        # subreddits can share one mod channel.
        own_webhook = message.webhook_id in self._devvit_webhook_ids()
        for runtime in self._get_runtimes_for_guild(message.guild.id):
            if not own_webhook and runtime.settings.discord_mod_channel_id != message.channel.id:
                continue
            configured = (runtime.settings.reddit_subreddit or "").casefold()
            if configured and configured != alert.subreddit.casefold():
                continue
            await self._relay_devvit_alert(message, runtime, alert.fullname)
            return

    async def _relay_devvit_alert(
        self, message: discord.Message, runtime: SetupRuntime, fullname: str
    ) -> None:
        # The webhook message only starts a poll: the poll posts the item's card with buttons.
        # The webhook message is deleted first, so mods only ever see the card. Reddit's report
        # listing can lag the report, so the poll is retried a few times. If no card was made in
        # time, the regular poll still makes one once the item meets the report threshold.
        guild = message.guild
        if guild is None:
            return
        try:
            await self._delete_webhook_message(message)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            logger.warning("Could not delete the Devvit alert for %s", fullname)
        for delay in DEVVIT_RELAY_RETRY_DELAYS_S:
            if delay:
                await asyncio.sleep(delay)
            try:
                await self._poll_once(guild, runtime)
                _, card_message_id, _ = await self.store.get_alert_message(fullname, runtime.setup_id)
            except Exception:
                logger.exception("Could not relay the Devvit alert for %s", fullname)
                continue
            if card_message_id is not None and card_message_id != message.id:
                return
        logger.warning("No card yet for the Devvit alert on %s; the regular poll will pick it up", fullname)

    def _devvit_webhook_ids(self) -> set[int]:
        settings = getattr(self, "settings", None)
        ids = set()
        for url in getattr(settings, "devvit_webhook_urls", ()):
            match = _WEBHOOK_ID.search(url)
            if match:
                ids.add(int(match.group(1)))
        return ids

    async def _delete_webhook_message(self, message: discord.Message) -> None:
        # A webhook can delete its own messages with its token, so the bot only needs
        # Manage Messages when the webhook isn't one it was given.
        settings = getattr(self, "settings", None)
        for url in getattr(settings, "devvit_webhook_urls", ()):
            webhook = discord.Webhook.from_url(url, client=self)
            if webhook.id == getattr(message, "webhook_id", None):
                await webhook.delete_message(message.id)
                return
        await message.delete()

    async def _warm_removal_reasons_loop(self, runtime: SetupRuntime) -> None:
        # Keep this out of the poll loop so a slow wiki/rules fetch doesn't block alerting.
        await asyncio.sleep(2)
        while not self.is_closed():
            try:
                subreddit = runtime.settings.reddit_subreddit or ""
                if subreddit:
                    await runtime.reddit.fetch_removal_reasons(subreddit, kind="submission")
                    await runtime.reddit.fetch_removal_reasons(subreddit, kind="comment")
                    logger.info(
                        "Warmed removal reasons cache for setup %s r/%s",
                        runtime.setup_id,
                        subreddit,
                    )
            except Exception:
                logger.exception("Failed to warm removal reasons cache for setup %s", runtime.setup_id)
            # Refresh daily; reasons tend to change rarely.
            await asyncio.sleep(24 * 3600)

    async def _post_demo_example(self, guild: discord.Guild, runtime: SetupRuntime) -> None:
        channel = await self._resolve_mod_channel(guild, runtime.settings)
        if channel is None:
            return

        # Always post a fresh demo message on startup.
        demo_fullname = f"demo-{int(time.time())}"
        now = time.time()

        fetched = await self._fetch_demo_submission(runtime.settings, self.settings.demo_post_url)

        def _get_str(key: str, default: str) -> str:
            value = fetched.get(key)
            return value if isinstance(value, str) and value else default

        def _get_opt_str(key: str) -> str | None:
            value = fetched.get(key)
            return value if isinstance(value, str) and value else None

        def _get_float(key: str, default: float) -> float:
            value = fetched.get(key)
            if isinstance(value, (int, float)):
                return float(value)
            return default

        def _get_int(key: str, default: int) -> int:
            value = fetched.get(key)
            if isinstance(value, (int, float)):
                return int(value)
            return default

        payload = ReportViewPayload(
            fullname=demo_fullname,
            kind="submission",
            subreddit=_get_str("subreddit", runtime.settings.reddit_subreddit or "demo"),
            author=_get_str("author", "demo_user"),
            permalink=_get_str("permalink", self.settings.demo_post_url),
            link_url=_get_opt_str("link_url"),
            media_url=_get_opt_str("media_url"),
            thumbnail_url=_get_opt_str("thumbnail_url"),
            title=_get_str("title", "Demo reported post"),
            snippet=_get_str("snippet", "This is demo mode. Buttons log actions only."),
            num_reports=1,
            created_utc=_get_float("created_utc", now),
            num_comments=_get_int("num_comments", 0),
            locked=False,
            reports_ignored=False,
            removed=False,
            approved=False,
            user_reports=["Demo report reason x1"],
            mod_reports=[],
            setup_id=runtime.setup_id,
        )

        if isinstance(runtime.reddit, DemoRedditService):
            runtime.reddit.seed(
                demo_fullname,
                user_reports=payload.user_reports,
                mod_reports=payload.mod_reports,
            )

        dummy_report = ReportedItem(
            fullname=payload.fullname,
            kind=payload.kind,
            subreddit=payload.subreddit,
            author=payload.author,
            permalink=payload.permalink,
            link_url=payload.link_url,
            media_url=payload.media_url,
            thumbnail_url=payload.thumbnail_url,
            title=payload.title,
            snippet=payload.snippet,
            num_reports=payload.num_reports,
            created_utc=payload.created_utc,
            num_comments=payload.num_comments,
            locked=payload.locked,
            reports_ignored=payload.reports_ignored,
            removed=payload.removed,
            approved=payload.approved,
            user_reports=payload.user_reports,
            mod_reports=payload.mod_reports,
        )
        # Record in DB for view persistence/history, but do not dedupe demo messages.
        try:
            await self.store._require_conn().execute(
                """
                INSERT OR REPLACE INTO reported_items (
                    setup_id,
                    guild_id,
                    fullname,
                    thing_kind,
                    subreddit,
                    first_reported_at,
                    last_seen_at,
                    report_count,
                    handled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    runtime.setup_id,
                    guild.id,
                    dummy_report.fullname,
                    dummy_report.kind,
                    dummy_report.subreddit,
                    time.time(),
                    time.time(),
                    dummy_report.num_reports,
                ),
            )
            await self.store._require_conn().commit()
        except Exception:
            pass

        if payload.kind == "comment":
            try:
                extras = await runtime.reddit.fetch_comment_extras(payload.fullname)
            except Exception:
                logger.exception("Failed to fetch comment extras for demo alert")
                extras = {}
            for key, value in extras.items():
                if hasattr(payload, key):
                    setattr(payload, key, value)

        view = ReportView(
            payload=payload,
            store=self.store,
            reddit=runtime.reddit,
            allowed_role_ids=runtime.allowed_role_ids,
            demo_mode=True,
        )
        embeds, attachment = build_report_message(payload)
        send_kwargs: dict[str, object] = {
            "embeds": embeds,
            "content": report_title(payload),
            "view": view,
            "allowed_mentions": discord.AllowedMentions.none(),
            "silent": runtime.settings.discord_silent_notifications,
        }
        if attachment is not None:
            send_kwargs["file"] = attachment
        try:
            sent = await channel.send(**send_kwargs)
        except discord.Forbidden:
            logger.error(
                "Cannot send to #%s (%s): Missing Access. Check channel permissions for the bot role.",
                getattr(channel, "name", "unknown"),
                channel.id,
            )
            return
        except discord.HTTPException:
            logger.exception("Failed to post demo message")
            return
        try:
            self.add_view(view, message_id=sent.id)
        except ValueError:
            pass
        await self.store.set_discord_message(
            payload.fullname,
            runtime.setup_id,
            sent.channel.id,
            sent.id,
        )
        await self.store.save_view(
            ViewRecord(
                message_id=sent.id,
                channel_id=sent.channel.id,
                guild_id=sent.guild.id if sent.guild else guild.id,
                payload=payload.to_dict(),
                created_at=time.time(),
            )
        )

    async def _fetch_demo_submission(
        self, settings: ResolvedSettings, url: str
    ) -> dict[str, object]:
        if not settings.reddit_client_id or not settings.reddit_client_secret:
            return {}

        import html
        import praw

        def fetch_sync() -> dict[str, object]:
            reddit = praw.Reddit(
                client_id=settings.reddit_client_id,
                client_secret=settings.reddit_client_secret,
                user_agent=settings.reddit_user_agent,
            )
            submission = reddit.submission(url=url)
            _ = submission.title

            author_obj = getattr(submission, "author", None)
            author = getattr(author_obj, "name", "[deleted]") if author_obj else "[deleted]"
            permalink = sanitize_http_url(f"https://www.reddit.com{submission.permalink}") or url
            link_url = sanitize_http_url(str(getattr(submission, "url", "") or ""))
            snippet = submission.selftext or link_url or ""

            thumbnail_url = None
            raw_thumb = getattr(submission, "thumbnail", None)
            if isinstance(raw_thumb, str):
                thumbnail_url = sanitize_http_url(raw_thumb)

            media_url = None
            preview = getattr(submission, "preview", None)
            if isinstance(preview, dict):
                images = preview.get("images")
                if isinstance(images, list) and images:
                    source = images[0].get("source") if isinstance(images[0], dict) else None
                    if isinstance(source, dict):
                        u = source.get("url")
                        if isinstance(u, str) and u:
                            media_url = sanitize_http_url(html.unescape(u))
            if media_url is None and link_url:
                lowered = link_url.lower()
                if "i.redd.it/" in lowered or lowered.endswith(
                    (".png", ".jpg", ".jpeg", ".gif", ".webp")
                ):
                    media_url = sanitize_http_url(link_url)

            return {
                "title": str(getattr(submission, "title", "") or ""),
                "snippet": str(snippet),
                "author": author,
                "subreddit": str(getattr(submission.subreddit, "display_name", "") or ""),
                "created_utc": float(getattr(submission, "created_utc", time.time())),
                "permalink": permalink,
                "link_url": link_url,
                "media_url": media_url,
                "thumbnail_url": thumbnail_url,
            }

        try:
            return await asyncio.to_thread(fetch_sync)
        except Exception:
            return {}

    async def close(self) -> None:
        for runtime in self._runtimes.values():
            if runtime.poll_task is None:
                continue
            runtime.poll_task.cancel()
            try:
                await runtime.poll_task
            except asyncio.CancelledError:
                pass
            runtime.poll_task = None
        await self.store.close()
        await super().close()

    async def _register_commands(self) -> None:
        self.tree.clear_commands(guild=None)
        self.tree.add_command(
            app_commands.Command(
                name="modsync",
                description="Poll Reddit reports now.",
                callback=self._modsync_command,
            )
        )
        self.tree.add_command(
            app_commands.Command(
                name="modhealth",
                description="Show bot health state.",
                callback=self._modhealth_command,
            )
        )
        self.tree.add_command(condense_command(self))
        self.tree.add_command(held_command(self))
        self.tree.add_command(reports_command(self))
        self.tree.add_command(mail_command(self))
        self.add_dynamic_items(PublishDraftButton, PreviewButton, Decision)
        synced = await self.tree.sync()
        logger.info("Synced %s command(s)", len(synced))

    async def _modsync_command(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.", ephemeral=True
            )
            return
        runtimes = self._get_runtimes_for_guild(interaction.guild.id)
        if not runtimes:
            await interaction.response.send_message(
                "No configuration found for this server.", ephemeral=True
            )
            return
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        allowed = [runtime for runtime in runtimes if is_allowed_moderator(member, runtime.allowed_role_ids)]
        if not allowed:
            await interaction.response.send_message("Allowed mod role required.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        posted_total = 0
        details: list[str] = []
        for runtime in allowed:
            posted = await self._poll_once(interaction.guild, runtime)
            posted_total += posted
            details.append(f"{runtime.setup_id}: {posted} alert(s)")
        detail_text = "\n".join(details)
        await interaction.followup.send(
            f"Sync complete. Posted {posted_total} new alert(s).\n{detail_text}",
            ephemeral=True,
        )

    async def _modhealth_command(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "This command can only be used in a server.", ephemeral=True
            )
            return
        runtimes = self._get_runtimes_for_guild(interaction.guild.id)
        if not runtimes:
            await interaction.response.send_message(
                "No configuration found for this server.", ephemeral=True
            )
            return
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        allowed = [runtime for runtime in runtimes if is_allowed_moderator(member, runtime.allowed_role_ids)]
        if not allowed:
            await interaction.response.send_message("Allowed mod role required.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        lines: list[str] = []
        for runtime in allowed:
            channel = await self._resolve_mod_channel(interaction.guild, runtime.settings)
            channel_ok = channel is not None
            lines.extend(
                [
                    f"Setup: {runtime.setup_id}",
                    f"Subreddit: r/{runtime.settings.reddit_subreddit}",
                    f"Poll interval: {runtime.settings.poll_interval_minutes} minute(s)",
                    f"Role allowlist size: {len(runtime.allowed_role_ids)}",
                    f"Mod channel resolved: {channel_ok}",
                    "",
                ]
            )
        if lines and not lines[-1]:
            lines.pop()
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    async def _resolve_mod_channel(
        self,
        guild: discord.Guild,
        settings: ResolvedSettings,
    ) -> discord.TextChannel | None:
        if settings.discord_mod_channel_id is None:
            return None
        channel = guild.get_channel(settings.discord_mod_channel_id)
        if isinstance(channel, discord.TextChannel):
            return channel
        try:
            fetched = await guild.fetch_channel(settings.discord_mod_channel_id)
        except discord.Forbidden:
            logger.error(
                "Missing access to channel_id=%s. Ensure the bot is in the server and has View Channel + Send Messages in that channel.",
                settings.discord_mod_channel_id,
            )
            return None
        except (discord.NotFound, discord.HTTPException):
            return None
        return fetched if isinstance(fetched, discord.TextChannel) else None

    def _passes_threshold(self, payload: ReportViewPayload, settings: ResolvedSettings) -> bool:
        if payload.kind == "comment":
            return payload.num_reports >= settings.comment_report_threshold
        return payload.num_reports >= settings.post_report_threshold

    def _passes_age(self, payload: ReportViewPayload, settings: ResolvedSettings) -> bool:
        if settings.max_item_age_hours <= 0:
            return True
        if payload.created_utc <= 0:
            return True
        max_age_s = settings.max_item_age_hours * 3600
        return (time.time() - payload.created_utc) <= max_age_s

    async def _refresh_modlog_cache(self, runtime: SetupRuntime) -> None:
        if self.settings.demo_mode:
            return
        if runtime.modlog_disabled:
            return
        if runtime.settings.modlog_fetch_limit <= 0:
            return
        if not runtime.settings.reddit_subreddit:
            return
        try:
            last_seen = await self.store.get_modlog_state(runtime.setup_id)
            entries = await runtime.reddit.fetch_recent_modlog_entries(
                runtime.settings.reddit_subreddit,
                limit=runtime.settings.modlog_fetch_limit,
                min_created_utc=last_seen,
            )
            if entries:
                await self.store.save_modlog_entries(runtime.setup_id, entries)
                decided = {name for name, _, line in entries if re.search(r": (?:approve|remove|spam)(?:link|comment) ", line)}
                if last_seen and decided and (guild := self.get_guild(runtime.guild_id)):
                    # An automatic approval can land while its modmail card is already up.
                    _spawn(self.mail_cards.posts_changed(runtime, guild, decided), "modmail refresh")
                newest = max(entry[1] for entry in entries if entry[1])
                if newest:
                    await self.store.update_modlog_state(runtime.setup_id, newest)
            if runtime.settings.modlog_max_age_days > 0:
                await self.store.prune_modlog_entries(
                    runtime.setup_id,
                    runtime.settings.modlog_max_age_days * 86400,
                )
        except prawcore.exceptions.InsufficientScope:
            runtime.modlog_disabled = True
            logger.warning(
                "Modlog scopes missing for setup %s; disabling modlog cache",
                runtime.setup_id,
            )
        except Exception:
            logger.exception("Failed to refresh modlog cache for %s", runtime.setup_id)

    async def _prune_view_store_if_due(self) -> None:
        """Drop expired alert views on a timer as well as at startup."""
        now = time.monotonic()
        if now - self._last_view_prune < _VIEW_PRUNE_INTERVAL_S:
            return
        self._last_view_prune = now
        try:
            await self.store.prune_views(
                ttl_s=self.settings.view_store_ttl_hours * 3600
            )
        except Exception:
            logger.exception("Failed to prune expired alert views")

    async def _poll_loop(self, guild: discord.Guild, runtime: SetupRuntime) -> None:
        await asyncio.sleep(2)
        while not self.is_closed():
            try:
                await self._prune_view_store_if_due()
                posted = await self._poll_once(guild, runtime, scheduled=True)
                if posted:
                    logger.info(
                        "Poll posted %s new alert(s) for guild %s",
                        posted,
                        guild.id,
                    )
                if runtime.settings.feedback_requests and isinstance(runtime.reddit, DevvitRedditService):
                    await self._check_topics(guild, runtime)
                if (not self.settings.demo_mode and isinstance(runtime.reddit, DevvitRedditService)
                        and time.monotonic() >= runtime.tool_check):
                    await self._check_tools(guild, runtime)
                if not self.settings.demo_mode and isinstance(runtime.reddit, DevvitRedditService):
                    await self._check_fixed(guild, runtime)
                if (not self.settings.demo_mode and isinstance(runtime.reddit, DevvitRedditService)
                        and runtime.settings.discord_mail_channel_id and time.monotonic() >= runtime.mail_check):
                    runtime.mail_check = time.monotonic() + 600
                    try:
                        await self.mail_cards.reconcile(runtime, guild)
                    except Exception:
                        logger.warning("Could not reconcile mail alerts for %s", runtime.setup_id)
            except Exception:
                logger.exception("Poll cycle failed for guild %s", guild.id)
            await asyncio.sleep(runtime.settings.poll_interval_minutes * 60)

    async def _watch_checks(self, recipient: int) -> None:
        stopped: set[str] = set()
        stuck: set[tuple[str, str]] = set()
        looked = 0.0
        while not self.is_closed():
            await asyncio.sleep(60)
            try:
                await self._report_stopped_checks(recipient, stopped)
                if time.monotonic() - looked >= UNDECIDED_EVERY_S:
                    looked = time.monotonic()
                    await self._report_undecided(recipient, stuck, stopped)
            except Exception as exc:
                logger.warning("Could not DM about a check (%s)", type(exc).__name__)

    async def _report_stopped_checks(self, recipient: int, stopped: set[str]) -> None:
        """DM once when a setup goes ten minutes past its next check, and once when it recovers."""
        now = time.monotonic()
        late = {key for key, r in self._runtimes.items() if r.poll_task
                and now - r.checked_at > r.settings.poll_interval_minutes * 60 + CHECKS_LATE_S}

        def names(keys: set[str]) -> str:
            return " and ".join(sorted(f"r/{self._runtimes[key].settings.reddit_subreddit}" for key in keys))

        if new := late - stopped:
            minutes = int(max(now - self._runtimes[key].checked_at for key in new) // 60)
            await self._dm(recipient, f"Report checks for {names(new)} have been failing for {minutes} minutes, "
                                      "so no new cards are being posted.")
            stopped |= new
        if back := stopped - late:
            await self._dm(recipient, f"Report checks for {names(back)} are working again.")
            stopped -= back

    async def _report_undecided(self, recipient: int, stuck: set[tuple[str, str]], stopped: set[str]) -> None:
        """DM once when held posts or comments stop getting decisions, and once when they get them again."""
        now = time.time()
        for key, runtime in self._runtimes.items():
            if key in stopped:
                continue  # without the mod log, everything looks undecided
            for prefix, kind in undecided.KINDS.items():
                known = (key, prefix) in stuck
                entries = await self.store.actions_since(key, prefix, now - undecided.HISTORY_S)
                # Weeks of a busy mod log take a moment, and buttons only have three seconds to answer.
                found = await asyncio.to_thread(undecided.holds, entries)
                problem = undecided.stuck(found, now, known)
                where = f"Held {kind} on r/{runtime.settings.reddit_subreddit}"
                if problem and not known:
                    await self._dm(recipient, f"{where} have stopped getting decisions. {problem.hidden} of the last {problem.latest} "
                                              f"are still hidden, the oldest since <t:{int(problem.since)}:f>.")
                    stuck.add((key, prefix))
                elif known and not problem:
                    await self._dm(recipient, f"{where} are getting decisions again.")
                    stuck.discard((key, prefix))

    async def _dm(self, user_id: int, text: str) -> None:
        user = self.get_user(user_id) or await self.fetch_user(user_id)
        await user.send(text, suppress_embeds=True)

    async def _check_topics(self, guild: discord.Guild, runtime: SetupRuntime) -> None:
        try:
            await check_topics(runtime, guild, self.store)
        except Exception:
            logger.exception("Could not check feedback suggestions for %s", runtime.setup_id)

    async def _check_tools(self, guild: discord.Guild, runtime: SetupRuntime) -> None:
        runtime.tool_check = time.monotonic() + 600
        try:
            await tool_posts.check(runtime, self.store, runtime.seen_tools, actor=guild.owner_id)
        except Exception:
            logger.exception("Could not check tool posts for %s", runtime.setup_id)

    async def _post_edited(self, message: discord.Message, subreddit: str, fullname: str) -> None:
        """The app saw an edit to a post that a moderator removed."""
        try:
            await self._delete_webhook_message(message)
        except discord.HTTPException:
            logger.warning("Could not delete the edit alert for %s", fullname)
        for runtime in self._get_runtimes_for_guild(message.guild.id):
            if (runtime.settings.reddit_subreddit or "").casefold() == subreddit.casefold():
                try:
                    await fixed_posts.check(runtime, self.store, actor=message.guild.owner_id, only={fullname}, edited=True)
                except Exception:
                    logger.exception("Could not check the edit to %s", fullname)
                return

    async def _check_fixed(self, guild: discord.Guild, runtime: SetupRuntime) -> None:
        try:
            await fixed_posts.check(runtime, self.store, actor=guild.owner_id)
        except Exception:
            logger.exception("Could not check fixed posts for %s", runtime.setup_id)

    async def _poll_once(self, guild: discord.Guild, runtime: SetupRuntime, *, scheduled: bool = False, requested: str | None = None) -> int:
        async with runtime.poll_lock:
            channel = await self._resolve_mod_channel(guild, runtime.settings)
            if channel is None:
                logger.warning(
                    "Mod channel %s not found for guild %s",
                    runtime.settings.discord_mod_channel_id,
                    guild.id,
                )
                return 0

            await self._refresh_modlog_cache(runtime)

            try:
                reports = await runtime.reddit.fetch_reports()
            except Exception:
                logger.exception("Failed to fetch Reddit reports for guild %s", guild.id)
                return 0

            reviews = {}
            if (scheduled and runtime.settings.held_digest and not self.settings.demo_mode
                    and isinstance(runtime.reddit, DevvitRedditService) and runtime.allowed_role_ids
                    and not channel.permissions_for(guild.default_role).view_channel):
                try:
                    report_preview.start(runtime,self.store)
                    reviews = await review_alerts(runtime, self.store, int(time.time()), reports)
                except Exception:
                    logger.exception("Could not check post holds for %s", runtime.setup_id)

            posted = 0
            seen_fullnames: set[str] = set()
            # Use the fresher state for posts in both feeds. A single store key
            # and the same poll lock also cover webhook races and later reports.
            by_id = {r.fullname: r for r in reports}
            by_id.update({key: value[0] for key, value in reviews.items()})
            if requested:
                raw = await runtime.reddit.review_state(requested)
                if not report_preview.open_report(raw):
                    return 0
                by_id = {requested:runtime.reddit.review_item(raw)}
                reviews = {requested:(by_id[requested],"A moderator opened this post from the reported posts list.")}
            for report in by_id.values():
                payload = ReportViewPayload.from_reported_item(report, setup_id=runtime.setup_id)
                if report.fullname in reviews:
                    payload.review_reason = reviews[report.fullname][1]
                elif not self._passes_age(payload, runtime.settings) or not self._passes_threshold(payload, runtime.settings):
                    continue
                # Leave old copies to the state refresh below. A fresh Reddit read
                # must confirm deletion before we retire a Discord alert.
                if deleted_post(payload) and not requested and not (payload.mod_reports or
                    (payload.score or 0)>500 or (payload.num_comments or 0)>100 or payload.num_reports>=5):
                    continue
                seen_fullnames.add(report.fullname)
                should_alert = await self.store.should_alert(report, runtime.setup_id, guild.id)
                if not should_alert:
                    # Update existing alert message in-place if present.
                    await self._update_existing_alert(guild, runtime, report)
                    if not requested:
                        await self._settle_waiting(guild, runtime, report.fullname)
                    continue

                if runtime.settings.modlog_fetch_limit > 0 and not runtime.modlog_disabled:
                    try:
                        max_age_s = (
                            runtime.settings.modlog_max_age_days * 86400
                            if runtime.settings.modlog_max_age_days > 0
                            else None
                        )
                        history = await self.store.list_modlog_entries(
                            runtime.setup_id,
                            payload.fullname,
                            max_age_s=max_age_s,
                            limit=runtime.settings.modlog_fetch_limit,
                        )
                        if history:
                            payload.action_log.extend(history)
                    except Exception:
                        logger.exception("Failed to load modlog cache for %s", payload.fullname)

                if payload.kind == "comment":
                    # Reply context and post-type context, fetched once here
                    # and then persisted on the payload with everything
                    # else - later edits reuse it rather than refetching.
                    try:
                        extras = await runtime.reddit.fetch_comment_extras(payload.fullname)
                    except Exception:
                        logger.exception("Failed to fetch comment extras for %s", payload.fullname)
                        extras = {}
                    for key, value in extras.items():
                        if hasattr(payload, key):
                            setattr(payload, key, value)

                if not requested and await english.handle(payload, runtime, self.store, actor=guild.owner_id):
                    continue
                await dispute.enrich(payload, runtime, self.store)
                await post_advice.enrich(payload, runtime, self.store, lambda: self._get_runtimes_for_guild(guild.id))
                if (payload.kind == "submission" and payload.held_by and payload.review_reason
                        and not requested and not payload.num_reports
                        and not await still_pending(runtime.reddit, payload)):
                    continue
                if not requested and await automatic.handle(payload, runtime, self.store, actor=guild.owner_id):
                    continue
                if (last_look.due(payload, runtime)
                        and await last_look.enrich(payload, runtime, self.store, lambda: self._get_runtimes_for_guild(guild.id))
                        and not requested and await automatic.handle(payload, runtime, self.store, actor=guild.owner_id)):
                    continue
                view = ReportView(
                    payload=payload,
                    store=self.store,
                    reddit=runtime.reddit,
                    allowed_role_ids=runtime.allowed_role_ids,
                    demo_mode=self.settings.demo_mode,
                )

                embeds, attachment = build_report_message(payload)
                send_kwargs: dict[str, object] = {
                    "embeds": embeds,
                    "content": report_title(payload),
                    "view": view,
                    "allowed_mentions": discord.AllowedMentions.none(),
                    "silent": bool(payload.review_reason) or runtime.settings.discord_silent_notifications,
                }
                if attachment is not None:
                    send_kwargs["file"] = attachment
                try:
                    sent = await channel.send(**send_kwargs)
                except (discord.Forbidden, discord.HTTPException):
                    logger.exception("Failed to post alert for %s", payload.fullname)
                    continue

                await self.store.set_discord_message(
                    payload.fullname,
                    runtime.setup_id,
                    sent.channel.id,
                    sent.id,
                )
                await self.store.save_view(
                    ViewRecord(
                        message_id=sent.id,
                        channel_id=sent.channel.id,
                        guild_id=sent.guild.id if sent.guild else guild.id,
                        payload=payload.to_dict(),
                        created_at=time.time(),
                    )
                )
                posted += 1

            if requested:
                return posted
            # Also refresh known unhandled alerts to catch external changes.
            await self._refresh_unhandled_alerts(guild, runtime, skip_fullnames=seen_fullnames)
            await self._recheck_recently_handled(guild, runtime)
            runtime.checked_at = time.monotonic()
            return posted

    async def _settle_waiting(self, guild: discord.Guild, runtime: SetupRuntime, fullname: str) -> None:
        """A post that's still in Reddit's queue skips the refresh below, so its card settles here."""
        channel_id, message_id, handled = await self.store.get_alert_message(fullname, runtime.setup_id)
        record = await self.store.get_view(message_id) if message_id and not handled else None
        if record and not record.payload.get("reopened_at"):
            payload = ReportViewPayload.from_dict(record.payload)
            waited = time.time() - discord.utils.snowflake_time(message_id).timestamp()
            await automatic.handle(payload, runtime, self.store, actor=guild.owner_id, has_card=True, waited=waited)

    async def _update_existing_alert(
        self,
        guild: discord.Guild,
        runtime: SetupRuntime,
        report: ReportedItem,
    ) -> None:
        channel_id, message_id, handled = await self.store.get_alert_message(
            report.fullname,
            runtime.setup_id,
        )
        if handled:
            return
        if channel_id is None or message_id is None:
            return
        await self._edit_alert_message(
            guild,
            runtime,
            fullname=report.fullname,
            channel_id=channel_id,
            message_id=message_id,
            new_report=report,
        )

    async def _resolved_on_reddit(self, runtime: SetupRuntime, fullname: str, message_id: int) -> str | None:
        """Check if the local modlog copy already shows this item was resolved.

        Reads the modlog table only, no Reddit call. Items dealt with in
        Reddit's own queue used to stay in the unhandled set and get re-queried
        every poll cycle for a week, which is where most of this bot's Reddit
        API time went.
        """
        try:
            record = await self.store.get_view(message_id)
            if not record:
                return None
            lines = await self.store.list_modlog_entries(
                runtime.setup_id, fullname, limit=50,
                after=record.payload.get("reopened_at"), since_report=True,
            )
        except Exception:
            logger.exception("Failed to read resolution history for %s", fullname)
            return None
        return newest_resolving_action(lines)

    async def _recheck_recently_handled(
        self,
        guild: discord.Guild,
        runtime: SetupRuntime,
    ) -> None:
        """Keep watching a card for a day after it was closed.

        Closing it is not the end of the story. The item can be put back, or
        removed again, and until now nothing looked, so a card could sit there
        saying removed about a post that is live.

        Reads the cached modlog only, so this costs no Reddit calls: the poll
        already refreshes that cache for the whole subreddit.
        """
        since = time.time() - _HANDLED_WATCH_S
        try:
            refs = await self.store.list_recently_handled_alerts(runtime.setup_id, since)
        except Exception:
            logger.exception("Failed to list recently handled alerts")
            return
        for fullname, channel_id, message_id in refs:
            resolved_action = await self._resolved_on_reddit(runtime, fullname, message_id)
            if not resolved_action:
                continue
            try:
                await self._edit_alert_message(
                    guild,
                    runtime,
                    fullname=fullname,
                    channel_id=channel_id,
                    message_id=message_id,
                    resolved_action=resolved_action,
                )
            except Exception:
                logger.exception("Failed to re-check handled alert %s", fullname)

    async def _refresh_unhandled_alerts(
        self,
        guild: discord.Guild,
        runtime: SetupRuntime,
        *,
        skip_fullnames: set[str],
    ) -> None:
        try:
            open_refs = await self.store.list_unhandled_alerts(runtime.setup_id)
            refs, runtime.refresh_cursor = refresh_batch(
                open_refs, skip_fullnames, runtime.refresh_cursor
            )
        except Exception:
            logger.exception("Failed to list unhandled alerts")
            return

        for fullname, channel_id, message_id in refs:
            resolved_action = await self._resolved_on_reddit(runtime, fullname, message_id)
            try:
                state = None
                if not resolved_action:
                    # Reddit allows an app 5 calls a second, and a moderator
                    # pressing a button needs some of them.
                    await asyncio.sleep(_REFRESH_GAP_S)
                    try:
                        state = await runtime.reddit.refresh_state(fullname)
                    except ValueError:
                        # Don't keep polling invalid demo IDs. A failed parse of
                        # the response for a valid item must stay retryable.
                        if re.fullmatch(r"t[13]_[a-zA-Z0-9]+", fullname):
                            raise
                        await self.store.mark_handled(fullname, runtime.setup_id)
                        continue
                    if state.get("author_deleted") and not state.get("escalated"):
                        record = await self.store.get_view(message_id)
                        if record and not record.payload.get("reopened_at") and not record.payload.get("mod_reports"):
                            resolved_action="deleted by author"
                    # A confirmed final removal is different from a hold.
                    # Older bridges send only a boolean. Leave those open.
                    if (fullname.startswith("t3_") and state.get("removed")
                            and not state.get("approved") and state.get("num_reports") == 0
                            and state.get("removed_by_category") == "moderator"):
                        record = await self.store.get_view(message_id)
                        if record and not record.payload.get("reopened_at"):
                            resolved_action = "removelink"
                if state and not resolved_action and (record := await self.store.get_view(message_id)):
                    # A suggestion can arrive after its card. The next refresh closes the card.
                    payload = ReportViewPayload.from_dict(record.payload)
                    payload.removed_by_category = state.get("removed_by_category")
                    payload.num_reports = max(0, int(state.get("num_reports") or 0))
                    waited = time.time() - discord.utils.snowflake_time(message_id).timestamp()
                    if await automatic.handle(payload, runtime, self.store, actor=guild.owner_id, has_card=True, waited=waited):
                        continue
                saved = await self._edit_alert_message(
                    guild, runtime, fullname=fullname, channel_id=channel_id,
                    message_id=message_id, refreshed_state=state, resolved_action=resolved_action,
                )
                if saved and resolved_action:
                    await self.store.mark_handled(fullname, runtime.setup_id)
            except DevvitApiError as err:
                logger.warning("Could not refresh alert %s, trying again next poll: %s", fullname, err)
            except Exception:
                logger.exception("Failed to refresh alert %s", fullname)

    async def _edit_alert_message(
        self,
        guild: discord.Guild,
        runtime: SetupRuntime,
        *,
        fullname: str,
        channel_id: int,
        message_id: int,
        new_report: ReportedItem | None = None,
        refreshed_state: dict[str, object] | None = None,
        resolved_action: str | None = None,
    ) -> bool:
        view_record = await self.store.get_view(message_id)
        if view_record is None:
            payload = (
                ReportViewPayload.from_reported_item(new_report, setup_id=runtime.setup_id)
                if new_report
                else None
            )
            if payload is None:
                return False
        else:
            payload = ReportViewPayload.from_dict(view_record.payload)
        if not payload.setup_id:
            payload.setup_id = runtime.setup_id

        changed = False
        refresh_advice = False
        if new_report is not None:
            refresh_advice = post_advice.needs_refresh(payload, new_report)
            previous_busy = dispute.busy(payload)
            payload.score = new_report.score
            if previous_busy != dispute.busy(payload):
                changed = True
            if payload.title != new_report.title or payload.snippet != new_report.snippet:
                payload.evidence = None
            if payload.removed_by_category != new_report.removed_by_category:
                payload.removed_by_category = new_report.removed_by_category
                changed = True
            if payload.title != new_report.title:
                payload.title = new_report.title
                changed = True
            if payload.snippet != new_report.snippet:
                payload.snippet = new_report.snippet
                changed = True
            if payload.permalink != new_report.permalink:
                payload.permalink = new_report.permalink
                changed = True
            if payload.author != new_report.author:
                payload.author = new_report.author
                changed = True
            if payload.subreddit != new_report.subreddit:
                payload.subreddit = new_report.subreddit
                changed = True
            if payload.link_url != new_report.link_url:
                payload.link_url = new_report.link_url
                changed = True
            if payload.media_url != new_report.media_url:
                payload.media_url = new_report.media_url
                changed = True
            if payload.thumbnail_url != new_report.thumbnail_url:
                payload.thumbnail_url = new_report.thumbnail_url
                changed = True
            if payload.num_reports != new_report.num_reports:
                payload.num_reports = new_report.num_reports
                changed = True
            if payload.num_comments != new_report.num_comments:
                payload.num_comments = new_report.num_comments
                changed = True
            if payload.locked != new_report.locked:
                payload.locked = new_report.locked
                changed = True
            if payload.reports_ignored != new_report.reports_ignored:
                payload.reports_ignored = new_report.reports_ignored
                changed = True
            if payload.removed != new_report.removed:
                payload.removed = new_report.removed
                changed = True
            if payload.approved != new_report.approved:
                payload.approved = new_report.approved
                changed = True
            if payload.user_reports != new_report.user_reports:
                payload.user_reports = list(new_report.user_reports)
                changed = True
            if payload.mod_reports != new_report.mod_reports:
                payload.mod_reports = list(new_report.mod_reports)
                changed = True

        if refreshed_state is not None:
            category = refreshed_state.get("removed_by_category")
            if "removed_by_category" in refreshed_state and category != payload.removed_by_category:
                payload.removed_by_category = category if isinstance(category, str) else None
                changed = True
            raw = refreshed_state.get("locked")
            if isinstance(raw, bool) and payload.locked != raw:
                payload.locked = raw
                changed = True
            raw = refreshed_state.get("reports_ignored")
            if isinstance(raw, bool) and payload.reports_ignored != raw:
                payload.reports_ignored = raw
                changed = True
            raw = refreshed_state.get("removed")
            if isinstance(raw, bool) and payload.removed != raw:
                payload.removed = raw
                changed = True
            raw = refreshed_state.get("approved")
            if isinstance(raw, bool) and payload.approved != raw:
                payload.approved = raw
                changed = True
            raw = refreshed_state.get("num_reports")
            if isinstance(raw, (int, float)) and payload.num_reports != int(raw):
                payload.num_reports = max(0, int(raw))
                changed = True
            raw = refreshed_state.get("num_comments")
            if isinstance(raw, (int, float)) and payload.num_comments != int(raw):
                refresh_advice |= bool(post_advice.new_author_evidence(payload, raw))
                payload.num_comments = max(0, int(raw))
                changed = True

        if runtime.settings.modlog_fetch_limit > 0:
            try:
                max_age_s = (
                    runtime.settings.modlog_max_age_days * 86400
                    if runtime.settings.modlog_max_age_days > 0
                    else None
                )
                history = await self.store.list_modlog_entries(
                    runtime.setup_id,
                    payload.fullname,
                    max_age_s=max_age_s,
                    limit=runtime.settings.modlog_fetch_limit,
                )
                if history:
                    existing = set(payload.action_log)
                    for line in history:
                        if line in existing:
                            continue
                        payload.action_log.append(line)
                        existing.add(line)
                        changed = True
            except Exception:
                logger.exception("Failed to load modlog cache for %s", payload.fullname)

        # The status follows the newest action on Reddit whether or not the card
        # is closed. A post removed and then put back a minute later used to
        # keep saying removed for good, because closing the card stopped
        # anything from looking again.
        status = status_after(resolved_action) if resolved_action else None
        if status is not None and payload.held_by:
            payload.removed_by_category = None
            changed = True
        if status is not None and (payload.removed, payload.approved) != status:
            payload.removed, payload.approved = status
            changed = True

        if resolved_action=="deleted by author":
            payload.author=payload.snippet="[deleted]"
            payload.advice=payload.evidence=None
        if resolved_action and not payload.handled:
            # Someone dealt with this in Reddit's own queue. Mark the card as
            # well as the tracking, otherwise it sits there looking live.
            payload.handled = True
            stamp = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            # "closed" already means something on Reddit. "handled" is only
            # ever ours, and it is the word on the button.
            note = "%s - Marked Handled: %s on Reddit" % (stamp, resolved_action)
            if note not in payload.action_log:
                payload.action_log.append(note)
            changed = True

        if ((new_report is not None or refreshed_state) and not resolved_action
                and post_advice.missing_review(payload, runtime)):
            refresh_advice = True
        if refresh_advice and not payload.handled:
            # Never retain an unsupported recommendation after a substantive edit.
            retry = "retry_at" in (payload.advice or {})
            author_check=bool((payload.advice or {}).get("creation_checked"))
            payload.advice = None
            await post_advice.enrich(payload, runtime, self.store, lambda: self._get_runtimes_for_guild(guild.id), retry=retry, rechecking_author=author_check)
            if await self.store.get_view(message_id) != view_record:
                return False
            changed = True

        elif await post_advice.sync_related(payload, self.store):
            if await self.store.get_view(message_id) != view_record:
                return False
            changed = True

        if (view_record and (new_report is not None or refreshed_state) and not resolved_action and not payload.handled
                and last_look.due(payload, runtime)
                and await last_look.enrich(payload, runtime, self.store, lambda: self._get_runtimes_for_guild(guild.id))):
            if await self.store.get_view(message_id) != view_record:
                return False
            changed = True

        previous = payload.evidence
        await dispute.enrich(payload, runtime, self.store)
        if previous != payload.evidence:
            if await self.store.get_view(message_id) != view_record:
                return False
            changed = True

        if not changed:
            return True
        if view_record and self._only_counts_changed(view_record, payload):
            # Discord rations edits to old messages. Save the new counts and show them with the next real change.
            view_record.payload = payload.to_dict()
            await self.store.save_view(view_record)
            return True

        channel = guild.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            try:
                fetched = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                fetched = None
            except discord.HTTPException:
                # Permissions and temporary failures can recover. Retain the
                # original message reference for the next refresh.
                return False
            channel = fetched if isinstance(fetched, (discord.TextChannel, discord.Thread)) else None
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            try:
                await self.store.clear_discord_message(fullname, runtime.setup_id)
                await self.store.delete_view(message_id)
            except Exception:
                pass
            return False
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            try:
                await self.store.clear_discord_message(fullname, runtime.setup_id)
                await self.store.delete_view(message_id)
            except Exception:
                pass
            return False
        except (discord.Forbidden, discord.HTTPException):
            return False

        view = ReportView(
            payload=payload,
            store=self.store,
            reddit=runtime.reddit,
            allowed_role_ids=runtime.allowed_role_ids,
            demo_mode=self.settings.demo_mode,
        )
        try:
            embeds, attachment = build_report_message(payload)
            edit_kwargs: dict[str, object] = {"embeds": embeds, "view": view, "content":report_title(payload), "allowed_mentions":discord.AllowedMentions.none()}
            edit_kwargs["attachments"] = [attachment] if attachment else []
            await EDITS.background(lambda: message.edit(**edit_kwargs))
        except discord.NotFound:
            try:
                await self.store.clear_discord_message(fullname, runtime.setup_id)
                await self.store.delete_view(message_id)
            except Exception:
                pass
            return False
        except (discord.Forbidden, discord.HTTPException):
            logger.exception("Failed to edit alert message %s", message_id)
            return False
        payload.undrawn = False
        await self.store.save_view(
            ViewRecord(
                message_id=message_id,
                channel_id=channel_id,
                guild_id=message.guild.id if message.guild else guild.id,
                payload=payload.to_dict(),
                created_at=time.time(),
            )
        )
        return True

    @staticmethod
    def _only_counts_changed(record, payload) -> bool:
        if time.time() - discord.utils.snowflake_time(record.message_id).timestamp() < 3600:
            return False
        shown = ReportViewPayload.from_dict(record.payload)
        before, after = shown.to_dict(), payload.to_dict()
        changed = {k for k in after if before.get(k) != after[k]}
        return changed <= {"score", "num_comments"} and dispute.busy(shown) == dispute.busy(payload)

    async def _restore_views(self) -> None:
        await self.store.prune_views(ttl_s=self.settings.view_store_ttl_hours * 3600)
        records = await self.store.load_views()
        restored = 0
        deleted = 0
        skipped = 0
        for record in records:
            try:
                payload = ReportViewPayload.from_dict(record.payload)
            except Exception:
                await self.store.delete_view(record.message_id)
                deleted += 1
                continue

            if not payload.fullname:
                await self.store.delete_view(record.message_id)
                deleted += 1
                continue

            setup_id = payload.setup_id or str(record.guild_id)
            runtime = self._runtimes.get(setup_id)
            if runtime is None:
                skipped += 1
                continue
            view = ReportView(
                payload=payload,
                store=self.store,
                reddit=runtime.reddit,
                allowed_role_ids=runtime.allowed_role_ids,
                demo_mode=self.settings.demo_mode,
            )
            try:
                self.add_view(view, message_id=record.message_id)
            except ValueError:
                skipped += 1
                continue
            if payload.undrawn:
                view.redraw_later(self, MessageRef(record.message_id, record.channel_id, record.guild_id))
            restored += 1

        if restored:
            logger.info("Restored %s persistent alert view(s)", restored)
        if deleted:
            logger.info("Deleted %s invalid alert view record(s)", deleted)
        if skipped:
            logger.debug("Skipped %s already-registered persistent view(s)", skipped)

    def _get_resolved_settings(
        self, setup_id: str, overrides
    ) -> ResolvedSettings:
        cached = self._settings_cache.get(setup_id)
        if cached:
            return cached
        resolved = resolve_settings(self.settings, overrides)
        self._settings_cache[setup_id] = resolved
        return resolved

    @staticmethod
    def _reddit_for(settings: ResolvedSettings):
        if not settings.devvit_external_url:
            return RedditService(settings)
        fallback = None
        if settings.reddit_client_id and settings.reddit_client_secret and (
            settings.reddit_refresh_token or (settings.reddit_username and settings.reddit_password)
        ):
            fallback = RedditService(settings)
        return DevvitRedditService(settings, fallback=fallback)

    def _build_runtime(
        self, setup_id: str, guild_id: int, overrides
    ) -> SetupRuntime:
        settings = self._get_resolved_settings(setup_id, overrides)
        reddit = DemoRedditService() if self.settings.demo_mode else self._reddit_for(settings)
        if isinstance(reddit, DevvitRedditService):
            reddit.log_action = partial(self.store.log_action, setup=setup_id)
            reddit.finish_action = self.store.finish_action
        allowed_role_ids = set(settings.discord_allowed_role_ids or ())
        return SetupRuntime(
            setup_id=setup_id,
            guild_id=guild_id,
            settings=settings,
            reddit=reddit,
            allowed_role_ids=allowed_role_ids,
            poll_task=None,
            warm_task=None,
            poll_lock=asyncio.Lock(),
        )

    def _register_runtime(self, runtime: SetupRuntime) -> None:
        self._runtimes[runtime.setup_id] = runtime
        self._runtimes_by_guild.setdefault(runtime.guild_id, []).append(runtime.setup_id)

    def _ensure_runtimes(self) -> None:
        if self._runtimes:
            return
        if self.settings.multi_server_config:
            for setup in self.settings.multi_server_config.values():
                runtime = self._build_runtime(
                    setup.setup_id,
                    setup.guild_id,
                    setup.overrides,
                )
                self._register_runtime(runtime)
        else:
            for guild in self.guilds:
                setup_id = str(guild.id)
                runtime = self._build_runtime(setup_id, guild.id, None)
                self._register_runtime(runtime)

    def _get_runtimes_for_guild(self, guild_id: int) -> list[SetupRuntime]:
        setup_ids = self._runtimes_by_guild.get(guild_id, [])
        return [self._runtimes[setup_id] for setup_id in setup_ids if setup_id in self._runtimes]

    async def _validate_guild_settings(self) -> None:
        missing: list[str] = []
        for runtime in self._runtimes.values():
            guild = self.get_guild(runtime.guild_id)
            if guild is None:
                missing.append(f"{runtime.setup_id} (DISCORD_GUILD_ID {runtime.guild_id} not found)")
                continue
            resolved = runtime.settings
            missing_fields: list[str] = []
            if resolved.discord_mod_channel_id is None:
                missing_fields.append("DISCORD_MOD_CHANNEL_ID")
            if resolved.discord_allowed_role_ids is None:
                missing_fields.append("DISCORD_ALLOWED_ROLE_IDS")
            if not self.settings.demo_mode:
                if not resolved.reddit_client_id:
                    missing_fields.append("REDDIT_CLIENT_ID")
                if not resolved.reddit_client_secret:
                    missing_fields.append("REDDIT_CLIENT_SECRET")
                if not resolved.reddit_subreddit:
                    missing_fields.append("REDDIT_SUBREDDIT")
                if not resolved.reddit_refresh_token and not (
                    resolved.reddit_username and resolved.reddit_password
                ):
                    missing_fields.append(
                        "REDDIT_REFRESH_TOKEN or REDDIT_USERNAME+REDDIT_PASSWORD"
                    )
            if missing_fields:
                missing.append(f"{runtime.setup_id} ({', '.join(missing_fields)})")
                continue
            logger.info(
                "Config setup=%s guild=%s subreddit=r/%s poll_interval=%sm channel_id=%s",
                runtime.setup_id,
                runtime.guild_id,
                resolved.reddit_subreddit,
                resolved.poll_interval_minutes,
                resolved.discord_mod_channel_id,
            )
        if missing:
            missing_ids = ", ".join(missing)
            logger.error("Missing required settings for setup(s): %s", missing_ids)
            await self.close()
            raise RuntimeError("Missing required settings for setup(s): " + missing_ids)


def keep_logs(folder: Path, days: int = 60) -> None:
    """A copy of the log that outlives restarts and updates. The container's own log is gone after each one."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        saved = TimedRotatingFileHandler(folder / "relay.log", when="midnight", utc=True, backupCount=days, encoding="utf-8")
    except OSError:
        logger.warning("Could not open the saved log", exc_info=True)
        return
    saved.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(saved)


def main() -> None:
    load_dotenv()
    settings = load_settings()
    logging.basicConfig(level=logging.DEBUG if settings.debug_logs else logging.INFO)
    keep_logs(Path(settings.db_path).with_name("logs"))
    install_discord_reconnect_log_compaction()
    bot = RedditModBot(settings)
    bot.run(settings.discord_token)


if __name__ == "__main__":
    main()
