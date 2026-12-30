from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import time
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import discord

from . import dispute, post_media
from .card_edits import EDITS, through_press
from .queue_guidance import hold_warning, review_guidance, suggests_removal, suggests_approval, rule_hint, matching_reason, disputed, reasons
from reddit_mod_from_discord.discord_ui.reddit_card import render_reddit_card
from reddit_mod_from_discord.models import ReportViewPayload
from reddit_mod_from_discord.acting import acting_discord_user, pressed
from reddit_mod_from_discord.permissions import is_allowed_moderator
from reddit_mod_from_discord.reddit_client import RedditApi
from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet, render_removal_message
from reddit_mod_from_discord.safety import sanitize_http_url
from reddit_mod_from_discord.store import BotStore, ViewRecord

logger = logging.getLogger("reddit_mod_from_discord")

# Every button here answers straight away and finishes the job afterwards, which
# only works if the background half is held onto. The event loop keeps weak
# references to tasks, so one whose only reference is a local variable can be
# collected part way through and cancelled. That arrives as a BaseException, so
# the usual except Exception never sees it and the done callback returns early
# on t.cancelled(). The same shape in the incident assistant meant its audit log
# summary never once reached a card, without a single line in the log.
_BACKGROUND_TASKS: set[asyncio.Task] = set()

# A successful write can be visible in stages. Read at 0, 1, 4, 10,
# 20, 40 and 60 seconds without repeating a write or a public notice.
_CONFIRM_DELAYS = (0, 1, 3, 6, 10, 20, 20)


def _spawn(coro, what: str) -> asyncio.Task:
    """Run something after the button has answered, and keep hold of it."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)

    def _done(finished: asyncio.Task) -> None:
        _BACKGROUND_TASKS.discard(finished)
        if finished.cancelled():
            logger.warning("Background work was cancelled: %s", what)
            return
        error = finished.exception()
        if error is not None:
            logger.error("Background work failed: %s: %r", what, error)

    task.add_done_callback(_done)
    return task

# Modlog entries to pull when Mark Handled is pressed. Only entries for this one
# item are kept, but the API returns the subreddit's recent log, so this needs to
# be deep enough to still contain an action taken a few minutes ago on a busy
# subreddit.
_HANDLED_MODLOG_LIMIT = 100

_BAN_REASON_API_MAX = 100
_BAN_NOTE_API_MAX = 300
# Where the moderators are. Override with DISPLAY_TIMEZONE if that changes again.
_DISPLAY_TZ = ZoneInfo(os.environ.get("DISPLAY_TIMEZONE", "America/New_York"))


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max(0, max_len - 3)] + "..."


def _format_timestamp(ts: float) -> str:
    if ts <= 0:
        return "unknown"
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


_REPORT_COUNT_RE = re.compile(r"^(?P<reason>.*) x(?P<count>\d+)$")
_LEGACY_REPORT_LINE_RE = re.compile(
    r"""^\s*[\[(]\s*['"]?(?P<reason>.+?)['"]?\s*,\s*(?P<count>-?\d+)\s*[\])]\s*$"""
)
_MARKDOWN_LINK_RE = re.compile(r"\[(?P<label>[^\]]+)\]\((?P<url>[^)]+)\)")
_UTC_STAMP_WITH_DATE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2}) (?P<hour>\d{2}):(?P<minute>\d{2}) UTC - (?P<rest>.+)$"
)
_UTC_STAMP_NO_DATE_RE = re.compile(
    r"^(?P<hour>\d{2}):(?P<minute>\d{2}) UTC - (?P<rest>.+)$"
)
_LOCAL_STAMP_RE = re.compile(
    r"^(?P<hour>\d{2}):(?P<minute>\d{2}) (?P<tz>PST|PDT|EST|EDT) - (?P<rest>.+)$"
)
# Offsets from UTC for the zones a stored line can carry, so an old stamp can be
# read back and re-rendered wherever the display zone now points.
_LOCAL_STAMP_OFFSETS = {"PST": -8, "PDT": -7, "EST": -5, "EDT": -4}
_MODLOG_ACTION_RE = re.compile(r"^u/(?P<mod>[^:]+): (?P<action>.+)$")
_CONFIRM_SUFFIX_RE = re.compile(r"\s*\((confirm_ham|confirm_spam)\)\s*$")


def _format_local_hhmm(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_DISPLAY_TZ)
    return dt.strftime("%H:%M %Z")


def _utc_stamp(now_utc: datetime = None) -> str:
    """The storage format for audit log lines.

    UTC with a full date, so the line stays true if the display zone changes and
    so a dateless stamp never has to be guessed back onto a day.
    """
    dt = now_utc if now_utc is not None else datetime.now(tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _nearest_utc_for_hhmm(
    hour: int, minute: int, now_utc: datetime, offset_hours: int = 0
) -> datetime:
    """Resolve a dateless HH:MM to the nearest day, given its offset from UTC."""
    candidates = []
    for day_offset in (0, -1, 1):
        midnight = (now_utc + timedelta(days=day_offset)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        candidates.append(
            midnight + timedelta(hours=hour - offset_hours, minutes=minute)
        )
    return min(candidates, key=lambda dt: abs((now_utc - dt).total_seconds()))


# Every action name this subreddit's modlog produces, mapped to what a moderator
# reads on the card. An unmapped action falls through as Reddit spells it.
_MODLOG_ACTION_NAMES = {
    "approvelink": "approved",
    "approvecomment": "approved",
    "removecomment": "removed",
    "removelink": "removed",
    "spamcomment": "removed as spam",
    "spamlink": "removed as spam",
    "lock": "locked",
    "unlock": "unlocked",
    "ignorereports": "ignored reports",
    "unignorereports": "unignored reports",
    "snoozereports": "snoozed reports",
    "addremovalreason": "added removal reason",
    "sticky": "stickied",
    "unsticky": "unstickied",
    "distinguish": "distinguished",
    "spoiler": "marked spoiler",
    "unspoiler": "unmarked spoiler",
    "marknsfw": "marked NSFW",
    "editflair": "edited flair",
    "setsuggestedsort": "set suggested sort",
    "submit_scheduled_post": "posted a scheduled post",
}

# Details worth dropping: they either repeat the action back or are an internal
# id. Anything else names the rule or reason behind the action and is kept.
_UNINFORMATIVE_DETAILS = {"remove", "unspam", "spam", "confirm_ham", "confirm_spam"}

# The detail is the final parenthesised group. It can itself contain parentheses,
# so this anchors on the last one rather than the first.
_TRAILING_DETAIL_RE = re.compile(r"^(?P<action>.*?)\s*\((?P<detail>.*)\)$", re.DOTALL)


def _normalize_modlog_action_text(action_text: str) -> str:
    text = str(action_text).replace("[modlog]", " ").strip()
    text = _CONFIRM_SUFFIX_RE.sub("", text).strip()

    detail = ""
    match = _TRAILING_DETAIL_RE.match(text)
    if match is not None:
        text = match.group("action").strip()
        detail = match.group("detail").strip()

    name = _MODLOG_ACTION_NAMES.get(text.lower(), text)
    if detail.lower() in _UNINFORMATIVE_DETAILS or detail.isdigit():
        detail = ""
    return "{} ({})".format(name, detail) if detail else name


def _normalize_audit_log_entry(line: str, now_utc: datetime = None) -> str:
    """
    Normalize stored audit log lines for display:
    - Always render timestamp as HH:MM in the display timezone.
    - Collapse modlog entries into a similar shape as in-bot actions.
    """
    raw = str(line).strip()
    if not raw:
        return raw

    if now_utc is None:
        now_utc = datetime.now(tz=timezone.utc)

    local_match = _LOCAL_STAMP_RE.match(raw)
    if local_match is not None:
        # Stamped in local time when it was stored. Read it back through its own
        # offset so it lands in the display zone, which may not be the zone it
        # was written in. A line already in the display zone survives unchanged.
        dt_utc = _nearest_utc_for_hhmm(
            int(local_match.group("hour")),
            int(local_match.group("minute")),
            now_utc,
            _LOCAL_STAMP_OFFSETS[local_match.group("tz")],
        )
        return "{} - {}".format(
            _format_local_hhmm(dt_utc.timestamp()), local_match.group("rest").strip()
        )

    match = _UTC_STAMP_WITH_DATE_RE.match(raw)
    if match is not None:
        dt_utc = datetime.strptime(
            f"{match.group('date')} {match.group('hour')}:{match.group('minute')}",
            "%Y-%m-%d %H:%M",
        ).replace(tzinfo=timezone.utc)
        stamp = _format_local_hhmm(dt_utc.timestamp())
        rest = match.group("rest").strip()
    else:
        match = _UTC_STAMP_NO_DATE_RE.match(raw)
        if match is None:
            return raw
        dt_utc = _nearest_utc_for_hhmm(
            int(match.group("hour")), int(match.group("minute")), now_utc
        )
        stamp = _format_local_hhmm(dt_utc.timestamp())
        rest = match.group("rest").strip()

    # If the remainder looks like a modlog action, normalize its action name and drop confirm_*.
    modlog_match = _MODLOG_ACTION_RE.match(rest)
    if modlog_match is not None:
        mod = modlog_match.group("mod").strip()
        action_text = modlog_match.group("action").strip()
        action_text = _normalize_modlog_action_text(action_text)
        return f"{stamp} - u/{mod}: {action_text}"

    # Otherwise, keep the message content but render local timestamp.
    return f"{stamp} - {rest}"


_ECHO_S = 15 * 60
_OUTCOMES = (("approved", r"approve"), ("removed", r"remove|spam|sent the removal notice"))


def _outcome(line):
    """(time, by a moderator in Discord, approved or removed) for a stored log line."""
    match = _UTC_STAMP_WITH_DATE_RE.match(line)
    if not match or line.endswith("(FAILED)"):
        return None
    rest = match.group("rest").strip()
    actor, _, action = rest.partition(": ")
    if actor.casefold() in ("u/automoderator", "u/reddit"):
        return None
    for name, pattern in _OUTCOMES:
        if re.match(pattern, action):
            at = datetime.strptime(f"{match.group('date')} {match.group('hour')}:{match.group('minute')}", "%Y-%m-%d %H:%M")
            return at, not actor.startswith("u/") and actor != "Marked Handled", name
    return None


def credited_log(lines: list[str]) -> list[str]:
    """Reddit logs a button press under the app's name. Keep the moderator's own line and drop that copy."""
    read = [(line, _outcome(line)) for line in lines]
    presses = [seen for _, seen in read if seen and seen[1]]
    return [line for line, seen in read if not seen or seen[1] or not any(
        name == seen[2] and abs((at - seen[0]).total_seconds()) <= _ECHO_S for at, _, name in presses)]


def _escape_discord_text(text: str) -> str:
    escaped = discord.utils.escape_markdown(str(text))
    return discord.utils.escape_mentions(escaped)


def _normalize_report_lines(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        text = str(line).strip()
        if not text:
            continue
        legacy = _LEGACY_REPORT_LINE_RE.match(text)
        if legacy is not None:
            reason = legacy.group("reason").strip().strip("'\"") or "Unknown reason"
            try:
                count = int(legacy.group("count"))
            except Exception:
                count = 1
            if count < 0:
                count = 0
            out.append(f"{reason} x{count}")
            continue
        out.append(text)
    return out


def _format_audit_log_line(text: str) -> str:
    # Preserve explicit markdown links while escaping everything else.
    source = str(text)
    parts: list[str] = []
    cursor = 0
    for match in _MARKDOWN_LINK_RE.finditer(source):
        start, end = match.span()
        if start > cursor:
            parts.append(_escape_discord_text(source[cursor:start]))

        raw_label = match.group("label")
        raw_url = match.group("url")
        safe_url = sanitize_http_url(raw_url)
        if safe_url:
            safe_label = _escape_discord_text(raw_label)
            parts.append(f"[{safe_label}]({safe_url})")
        else:
            parts.append(_escape_discord_text(source[start:end]))
        cursor = end

    if cursor < len(source):
        parts.append(_escape_discord_text(source[cursor:]))
    return "".join(parts)


def _aggregate_reports(lines: list[str]) -> list[str]:
    """One line per reason. Reddit doesn't always say how many people used one, so the count can be missing."""
    counts: dict[str, int | None] = {}
    for line in _normalize_report_lines(lines):
        if m := _REPORT_COUNT_RE.match(line):
            reason = m.group("reason").strip() or "Unknown reason"
            counts[reason] = (counts.get(reason) or 0) + int(m.group("count"))
        else:
            counts.setdefault(line, None)

    items = sorted(counts.items(), key=lambda kv: (-(kv[1] or 0), kv[0].lower()))
    return [_escape_discord_text(reason) + (f" x{count}" if count is not None else "") for reason, count in items]


def _format_duration(seconds: float) -> str:
    return f"{seconds:.2f}s"


def _context_permalink(permalink: str, kind: str) -> str:
    """Append Reddit's context param so the link opens the full thread
    around a comment rather than just that one isolated reply. Meaningless
    for a submission link, so left untouched there."""
    if kind != "comment" or not permalink:
        return permalink
    sep = "&" if "?" in permalink else "?"
    return f"{permalink}{sep}context=3"


def report_title(payload: ReportViewPayload) -> str | None:
    """Plain Discord content is searchable and scales with phone accessibility settings."""
    if payload.kind!="submission" or payload.handled or not payload.title:
        return None
    title=" ".join(payload.title.split())[:300]
    title=discord.utils.escape_mentions(discord.utils.escape_markdown(title,ignore_links=False))
    title=re.sub(r"(?i)https?://",lambda m:m[0][:-2]+"\u200b//",title)
    return f"**{title}**" if title else None


def notice_only(p):
    return p.kind=="submission" and p.removed and p.removed_by_category=="moderator" and not p.approved


def notice_guidance(p):
    # Reopening a card does not reopen the post or erase its earlier notice.
    for entry in reversed(p.action_log):
        if re.search(r": sent the removal notice(?: · Rule [a-z0-9]+)?$", entry, re.I):
            return "Already removed. We sent a notice earlier. Mark Handled if it covers this removal."
        if re.search(r"\b(?:addremovalreason|added removal reason)\b", entry, re.I):
            return "Already removed. A moderator added a reason. Check for an existing notice before sending another."
    key = rule_hint(p)
    if key and suggests_removal(p):
        button = "Add reason…" if p.advice.get("manual_notice") else f"Rule {key} notice…"
        return f"Already removed. If the author still needs a Rule {key} explanation, use {button}"
    return "Already removed. Use Add reason… if the author still needs an explanation, or Approve to restore the post."


def deleted_post(p):
    return p.kind=="submission" and (p.removed_by_category in ("author","deleted")
           or (p.author=="[deleted]" and (p.snippet or "").strip()=="[deleted]"))


def build_report_embed(payload: ReportViewPayload, *, has_card: bool = False) -> discord.Embed:
    thing_label = "Post" if payload.kind == "submission" else "Comment"
    if payload.handled:
        color = discord.Color.green()
    elif payload.held_by or (payload.locked and not payload.removed):
        color = discord.Color.orange()
    elif payload.removed:
        color = discord.Color.red()
    else:
        color = discord.Color.blurple()
    safe_permalink = sanitize_http_url(payload.permalink)
    safe_media_url = sanitize_http_url(payload.media_url)
    safe_thumbnail_url = sanitize_http_url(payload.thumbnail_url)
    safe_link_url = sanitize_http_url(payload.link_url)
    embed_url = _context_permalink(safe_permalink, payload.kind) if safe_permalink else safe_permalink

    subreddit = _escape_discord_text(payload.subreddit)
    author = _escape_discord_text(payload.author or "[deleted]")
    embed = discord.Embed(color=color, url=embed_url)
    summary = _escape_discord_text(payload.title if payload.title else thing_label)
    if payload.handled:
        item = payload.title if payload.kind=="submission" else payload.snippet
        log = credited_log(payload.action_log)
        last = _format_audit_log_line(_normalize_audit_log_entry(log[-1])) if log else "Marked handled"
        last = last.replace(": sent the removal notice", ": removed").replace(": approved + ignored reports", ": approved")
        for verb, name in _MODLOG_ACTION_NAMES.items():
            last=last.replace("Marked Handled: "+verb+" on Reddit", name.capitalize()+" on Reddit")
        if deleted_post(payload):
            last="Deleted by the author"
        embed.title = f"Handled · r/{subreddit} · u/{author}"[:250]
        embed.description = _truncate(_escape_discord_text(" ".join((item or "").split())),145)+"\n"+_truncate(last,320)
        return embed
    if deleted_post(payload):
        embed.title=f"Deleted post · r/{subreddit}"[:250]
        embed.description="The author deleted this post. Mark handled to clear the card."
        embed.colour=discord.Colour.dark_grey()
        return embed
    status: list[str] = []
    if payload.approved:
        status.append("approved")
    if payload.held_by:
        status.append(f"held by {payload.held_by}, needs review")
    elif payload.removed:
        status.append("already removed" if notice_only(payload) else "removed")
    if payload.locked:
        status.append("locked")
    if payload.reports_ignored:
        status.append("ignored")
    if status:
        status_value = ", ".join(status)
    else:
        status_value = "active"

    # The reported text ("snippet") is computed once; how it's shown differs
    # by kind below, since a comment's own words are what got reported, while
    # a submission's title already is the headline.
    snippet_text = ""
    if payload.snippet:
        raw_snippet = payload.snippet.strip()
        safe_snippet = sanitize_http_url(raw_snippet)
        if safe_snippet and safe_snippet in {safe_link_url, safe_permalink, safe_media_url}:
            raw_snippet = ""
        if raw_snippet:
            snippet_text = _truncate(_escape_discord_text(raw_snippet), 900)

    link_line = None
    if (
        safe_link_url
        and safe_link_url != safe_permalink
        and safe_link_url != safe_media_url
    ):
        link_line = f"**Link:** {safe_link_url}"
        if re.fullmatch(r"https://www\.reddit\.com/comments/[a-z0-9]+/", safe_link_url):
            link_line = f"**Crosspost** · [Read the original post]({safe_link_url})"

    embed.title = _truncate(f"{status_value[0].upper()+status_value[1:]} · r/{subreddit} · u/{author}",256)
    if change:=_repeat_change(payload):
        related=payload.advice["related_hold"]
        description_lines=[f"{related} · {_escape_discord_text(change)}"]
        if link_line:
            description_lines.append(f"[View gallery]({safe_link_url})" if re.fullmatch(
                r"https://www\.reddit\.com/gallery/[a-z0-9]+/?",safe_link_url) else link_line)
    elif has_card:
        # The message carries the post title. The attachment carries its body.
        description_lines = [link_line] if link_line else []
    elif payload.kind == "submission":
        description_lines = [f"**Title:** {_truncate(summary, 300)}"]
        if payload.num_comments is not None:
            description_lines.append(f"**Comments:** {payload.num_comments}")
        if link_line:
            description_lines.append(link_line)
        if snippet_text:
            description_lines.append(f"**Text:** {snippet_text}")
    else:
        # Fallback for when the card couldn't be rendered (e.g. fonts
        # unavailable): same text-only layout as before the image existed.
        # Discord doesn't dim italic text, so the post title gets its own
        # field rather than a same-brightness "On: title" line that would
        # out-weigh a short blockquote by sheer length.
        description_lines = []
        if snippet_text:
            description_lines.append(
                "\n".join(f"> {line}" for line in snippet_text.splitlines())
            )
        else:
            description_lines.append("_(comment text unavailable)_")
        if link_line:
            description_lines.append("")
            description_lines.append(link_line)

    embed.description = "\n".join(description_lines)

    # A reported post that links to an image gets the real image here,
    # via Discord fetching the URL itself - not baked into the rendered
    # card, which stays text-only and never makes an outbound fetch of its
    # own. Comments don't carry their own media, so this only ever fires
    # for submissions in practice; still gated by kind so it stays that
    # way on purpose, not by accident.
    if not has_card or payload.kind == "submission":
        if safe_media_url:
            embed.set_image(url=safe_media_url)
        elif safe_thumbnail_url:
            embed.set_thumbnail(url=safe_thumbnail_url)

    if not has_card:
        if payload.kind != "submission":
            embed.add_field(
                name="Reported comment on",
                value=_truncate(summary, 300),
                inline=False,
            )

    user_reports = _normalize_report_lines(payload.user_reports)
    mod_reports = _normalize_report_lines(payload.mod_reports)

    all_reports = _aggregate_reports(user_reports + mod_reports)
    report_lines: list[str] = []
    if all_reports:
        report_lines.extend([f"- {line}" for line in all_reports[:10]])
    if not report_lines:
        report_lines = ["No report reason text returned by Reddit."]
    total = payload.num_reports
    suggestion = dispute.guidance(payload) or review_guidance(payload)
    if notice_only(payload):
        suggestion = notice_guidance(payload)
    if disputed(payload) and dispute.busy(payload):
        stats = [f"{payload.score:,} points"] if payload.score is not None else []
        if payload.num_comments is not None:
            stats.append(f"{payload.num_comments:,} comments")
        suggestion = " · ".join(stats) + "\n" + suggestion
    heading = "Report reasons" + (f" ({total} report{'s' if total > 1 else ''})" if total > 0 else "")
    if total > len(all_reports) > 1 and any(not _REPORT_COUNT_RE.match(r) for r in all_reports):
        heading = f"Report reasons ({total} reports · split unavailable)"
    if payload.held_by and not total and all_reports:
        heading = "Earlier report reasons · counts unavailable"
    if total > 0 or all_reports:
        embed.add_field(
            name=heading,
            value=_truncate("\n".join(report_lines), 1024),
            inline=False,
        )

    if payload.action_log:
        normalized_audit = [
            _normalize_audit_log_entry(line) for line in credited_log(payload.action_log)[-10:]
        ]
        escaped_audit = [_format_audit_log_line(line) for line in normalized_audit]
        embed.add_field(
            name="Audit Log",
            value=_truncate("\n".join(f"- {line}" for line in escaped_audit), 1024),
            inline=False,
        )

    empty_review = payload.advice and not payload.advice.get("why") and not hold_warning(payload)
    if suggestion and (notice_only(payload) or not empty_review):
        advice=payload.advice or {}
        pending=bool(advice and not suggests_approval(payload) and not suggests_removal(payload))
        embed.add_field(name="Decision needed" if pending else "Suggested action", value=suggestion, inline=False)

    if not change and payload.held_by and (link:=(payload.advice or {}).get("related_hold")):
        embed.add_field(name="Same author, similar text", value=link, inline=False)

    if payload.created_utc > 0:
        embed.description=(embed.description or "")+f"\nPosted <t:{int(payload.created_utc)}:R>"
    return embed


def build_report_attachment(payload: ReportViewPayload) -> discord.File | None:
    """The rendered Reddit-style card, as a file with real accessible alt
    text. Returns None whenever rendering fails for any reason — callers
    fall back to the text-only embed in that case, so a bad render never
    blocks report delivery."""
    png_bytes = render_reddit_card(payload)
    if png_bytes is None:
        return None

    if payload.kind == "submission":
        label = "Review" if payload.review_reason else "Reported"
        alt_parts = [f"{label} post “{_truncate(payload.title, 200)}” in r/{payload.subreddit}"]
        snippet = (payload.snippet or "").strip()
        if snippet:
            alt_parts.append(f": “{_truncate(snippet, 400)}”")
        else:
            domain = None
            if payload.link_url:
                netloc = urlparse(payload.link_url).netloc
                domain = netloc[4:] if netloc.startswith("www.") else netloc or None
            alt_parts.append(f" (link post to {domain})" if domain else " (link post)")
        if payload.num_comments is not None:
            alt_parts.append(f", {payload.num_comments} comments")
    else:
        alt_parts = [f"Comment by u/{payload.author or '[deleted]'}"]
        if payload.parent_author:
            alt_parts.append(
                f", replying to u/{payload.parent_author}: "
                f"“{_truncate(payload.parent_body or '', 200)}”"
            )
        alt_parts.append(f", on “{_truncate(payload.title, 200)}” in r/{payload.subreddit}")
        if payload.post_is_self is True:
            if payload.post_selftext:
                alt_parts.append(f" (text post: “{_truncate(payload.post_selftext, 150)}”)")
            else:
                alt_parts.append(" (text post, no body)")
        elif payload.post_is_self is False:
            domain = None
            if payload.link_url:
                netloc = urlparse(payload.link_url).netloc
                domain = netloc[4:] if netloc.startswith("www.") else netloc or None
            alt_parts.append(f" (link post to {domain})" if domain else " (link post)")
        alt_parts.append(f": “{_truncate(payload.snippet, 400)}”")
    alt_text = _truncate("".join(alt_parts), 1024)

    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", payload.fullname) or "report"
    filename = f"report-{safe_id}.png"
    return discord.File(io.BytesIO(png_bytes), filename=filename, description=alt_text)


def _repeat_change(p):
    advice=p.advice or {}
    if (p.held_by and not p.handled and not p.num_reports and not p.num_comments
            and advice.get("related_hold") and suggests_removal(p)):
        return advice.get("change")


def build_report_message(payload: ReportViewPayload) -> tuple[list[discord.Embed], discord.File | None]:
    """The embed plus the optional Reddit-card attachment, built together so
    the embed always correctly reflects whether a card is actually coming.

    Tried wiring the card into a second "hero" embed so it would sit inside
    a colored border - Discord renders embeds at a narrower fixed width
    than a plain attachment, though, so the card came out visibly smaller
    and harder to read, and two bordered boxes with a gap between them
    looked like two separate things rather than one card. A bare
    attachment that no embed references renders full-width, above every
    embed in the message: still content-first, just not framed."""
    attachment = None if payload.handled or deleted_post(payload) or _repeat_change(payload) else build_report_attachment(payload)
    embed = build_report_embed(payload, has_card=attachment is not None)
    return [embed], attachment


@dataclass(frozen=True)
class MessageRef:
    message_id: int
    channel_id: int
    guild_id: int


class BanModal(discord.ui.Modal, title="Ban User"):
    username = discord.ui.TextInput(
        label="Reddit Username",
        placeholder="without /u/",
        required=True,
        max_length=64,
    )
    duration_days = discord.ui.TextInput(
        label="Duration in days (blank = permanent)",
        placeholder="e.g. 7",
        required=False,
        max_length=3,
    )
    ban_reason = discord.ui.TextInput(
        label="Ban Reason (not sent to user)",
        required=False,
        max_length=300,
    )
    ban_message = discord.ui.TextInput(
        label="Message to user",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=4000,
    )

    def __init__(self, view: "ReportView", message_ref: MessageRef, default_username: str) -> None:
        super().__init__()
        self._view = view
        self._message_ref = message_ref
        if default_username and default_username not in {"[deleted]", ""}:
            self.username.default = default_username

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._view.ensure_mod_from_modal(interaction):
            return
        await interaction.response.defer()

        raw_duration = str(self.duration_days.value or "").strip()
        duration_days: int | None = None
        if raw_duration:
            try:
                duration_days = int(raw_duration)
            except ValueError:
                await interaction.followup.send("Duration must be an integer number of days.", ephemeral=True)
                return
            if duration_days <= 0:
                await interaction.followup.send("Duration must be greater than 0.", ephemeral=True)
                return

        username = str(self.username.value).strip().removeprefix("u/").removeprefix("/u/")
        if not username:
            await interaction.followup.send("Username is required.", ephemeral=True)
            return

        action_start = time.monotonic()
        try:
            reason = str(self.ban_reason.value or "").strip()
            modlog_url = await self._view.reddit.ban_user(
                subreddit_name=self._view.payload.subreddit,
                username=username,
                duration_days=duration_days,
                ban_reason=reason[:_BAN_REASON_API_MAX],
                mod_note=reason[:_BAN_NOTE_API_MAX],
                ban_message=str(self.ban_message.value or "").strip(),
            )
        except Exception as exc:
            logger.exception("Ban action failed")
            await interaction.followup.send(f"Ban failed: {exc}", ephemeral=True)
            return
        action_s = time.monotonic() - action_start

        duration_label = f"{duration_days}d" if duration_days else "permanent"
        if modlog_url:
            action_text = f"banned u/{username} ({duration_label}) ([mod log]({modlog_url}))"
        else:
            action_text = f"banned u/{username} ({duration_label})"
        await self._view.complete_modal_action(
            interaction,
            self._message_ref,
            action_text,
            action_duration_s=action_s,
        )


# Ephemeral pickers live only in discord.py's in-memory store. When that
# store is gone a click still reaches on_interaction. Reopen a fresh list
# instead of replaying an index against a potentially changed set of rules.
_open_menus = weakref.WeakValueDictionary()


def _menu_id(view, ref: MessageRef, form: str = "") -> str:
    key = f"reasons:{ref.message_id}:{uuid.uuid4().hex}" + (f":{form}" if form else "")
    _open_menus[key] = view
    return key


def expired_menu(interaction: discord.Interaction) -> int | None:
    if not interaction.data or interaction.response.is_done():
        return None
    key = interaction.data.get("custom_id")
    match = re.fullmatch(r"reasons:([0-9]{1,20}):[0-9a-f]{32}(?::[a-z]+-[0-9a-z]{0,4})?", key or "")
    if not match:
        return None
    view = _open_menus.get(key)
    if view is not None and not view.is_finished():
        return None
    return int(match[1])


def notice_form(interaction):
    """(form, rule) when a removal notice form is being submitted."""
    match = re.search(r":(notice|full|addnotice|addfull)-([0-9a-z]{0,4})$", (interaction.data or {}).get("custom_id") or "")
    return match.groups() if match and interaction.type is discord.InteractionType.modal_submit else None


async def restore_notice(interaction, view, ref, form, key) -> "RemovalMessageModal | None":
    """Rebuild a notice form that was open while the bot restarted, with what the moderator typed."""
    if view.payload.kind != "submission" or form.startswith("add") != notice_only(view.payload):
        return None
    template = None
    if form.endswith("notice"):
        reasons = await view.reddit.fetch_removal_reasons(view.payload.subreddit, kind="submission")
        reason = next((x for x in reasons.applicable_reasons("submission") if x.key == key), None)
        if not reason or reasons.source != "toolbox_wiki":
            return None
        template = (reasons, reason)
    modal = RemovalMessageModal(view, ref, template=template)
    known = {x.custom_id for x in modal.children}
    rows = interaction.data.get("components") or []
    sent = {x.get("custom_id") for row in rows for x in row.get("components", [])}
    if not sent or not sent <= known:
        return None
    modal._refresh(interaction, rows)
    return modal


class RemovalMessageModal(discord.ui.Modal, title="Removal Message"):
    # Fixed names, so a form opened before a restart can still be read after it.
    title_text = discord.ui.TextInput(
        custom_id="notice_title",
        label="Short title (max 50 chars)",
        required=False,
        max_length=50,
    )
    mod_note = discord.ui.TextInput(
        custom_id="notice_note",
        label="Mod note on removal",
        required=False,
        max_length=250,
    )
    body = discord.ui.TextInput(
        custom_id="notice_body",
        label="Removal message body",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=4000,
    )

    def __init__(
        self,
        view: "ReportView",
        message_ref: MessageRef,
        *,
        default_title: str | None = None,
        default_body: str | None = None,
        template=None,
    ) -> None:
        form = ("add" if notice_only(view.payload) else "") + ("notice" if template else "full")
        super().__init__(custom_id=_menu_id(self, message_ref, f"{form}-{template[1].key if template else ''}"))
        self._view = view
        self._message_ref = message_ref
        self.template=template
        self.notice_only=notice_only(view.payload)
        verb="Add reason" if self.notice_only else "Remove"
        self.title=f"{verb} · {default_title or 'notice'} · u/{view.payload.author}"[:45]
        self.title_text.default=(default_title or "")[:50]
        self.remove_item(self.mod_note)
        self.remove_item(self.title_text)
        self.body.label="Remove post & send public notice"
        if template:
            default_body=template[1].text
            self.body.label="Notice · standard intro and footer added"
        self.body.default=(default_body or "")[:4000]
        if self.notice_only:
            self.body.label="Send public notice · post stays removed"
            return
        if not getattr(getattr(view.reddit,"settings",None),"devvit_removal_messages",False):
            self.add_item(self.title_text)
        self.add_item(self.mod_note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._view.ensure_mod_from_modal(interaction):
            return
        if not interaction.response.is_done():
            await interaction.response.defer()
        payload=self._view.payload
        body=str(self.body.value or "").strip()
        if not body:
            await self._view._notify_failure(interaction,"A message is required.")
            return
        if self.template:
            from dataclasses import replace
            reasons,reason=self.template
            body=render_removal_message(reasons,replace(reason,text=body),kind=payload.kind,
                                        subreddit_name=payload.subreddit,title=payload.title or payload.fullname,
                                        url=payload.permalink)
        if len(body)>4000:
            await self._view._notify_failure(interaction,"The full notice exceeds 4,000 characters. Nothing sent.")
            return
        start=time.monotonic()
        try:
            if self.notice_only:
                state=await self._view.reddit.refresh_state(payload.fullname)
                if (not notice_only(payload) or not state.get("removed") or state.get("approved")
                        or state.get("removed_by_category")!="moderator"):
                    await self._view._notify_failure(interaction,"The post changed. No notice sent.")
                    return
            if not await self._view.reserve_notice(interaction,self._message_ref):
                return
            if self.notice_only:
                await self._view.reddit.reply(fullname=payload.fullname,body=body,sticky=True,lock=False)
            else:
                await self._view.reddit.send_removal_message(
                    fullname=payload.fullname,message_body=body,message_title=str(self.title_text.value or "").strip(),
                    mod_note=str(self.mod_note.value or "").strip(),public_as_subreddit=True)
        except Exception:
            logger.warning("Could not confirm notice")
            await self._view._notify_failure(interaction,"Couldn't confirm the removal and notice. Check Reddit before retrying.")
            return
        if not self.notice_only:
            await self._view.ignore_after_notice(interaction)
        label=self.template[1].key if self.template else None
        await self._view.complete_modal_action(interaction,self._message_ref,
            "sent the removal notice"+(f" · Rule {label}" if label else ""),notice=True,
            action_duration_s=time.monotonic()-start)


class ModmailModal(discord.ui.Modal, title="Send Modmail"):
    recipient = discord.ui.TextInput(
        label="Recipient username",
        placeholder="without /u/",
        required=True,
        max_length=64,
    )
    subject = discord.ui.TextInput(
        label="Subject",
        required=True,
        max_length=120,
    )
    body = discord.ui.TextInput(
        label="Body",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=4000,
    )

    def __init__(self, view: "ReportView", message_ref: MessageRef, default_recipient: str) -> None:
        super().__init__()
        self._view = view
        self._message_ref = message_ref
        if default_recipient and default_recipient not in {"[deleted]", ""}:
            self.recipient.default = default_recipient

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._view.ensure_mod_from_modal(interaction):
            return
        await interaction.response.defer()

        recipient = str(self.recipient.value or "").strip().removeprefix("u/").removeprefix("/u/")
        subject = str(self.subject.value or "").strip()
        body = str(self.body.value or "").strip()

        if not recipient or not subject or not body:
            await interaction.followup.send("Recipient, subject, and body are required.", ephemeral=True)
            return

        action_start = time.monotonic()
        try:
            modmail_url = await self._view.reddit.send_modmail(
                subreddit_name=self._view.payload.subreddit,
                recipient=recipient,
                subject=subject,
                body=body,
                author_hidden=True,
            )
        except Exception as exc:
            logger.exception("Modmail action failed")
            await interaction.followup.send(f"Modmail failed: {exc}", ephemeral=True)
            return
        action_s = time.monotonic() - action_start

        if modmail_url:
            action_text = f"sent a [modmail]({modmail_url}) to u/{recipient}"
        else:
            action_text = f"sent a modmail to u/{recipient}"

        await self._view.complete_modal_action(
            interaction,
            self._message_ref,
            action_text,
            action_duration_s=action_s,
        )


class ReplyModal(discord.ui.Modal, title="Reply"):
    body = discord.ui.TextInput(
        label="Reply body (sent as mod account)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=4000,
    )

    def __init__(
        self,
        view: "ReportView",
        message_ref: MessageRef,
        *,
        default_body: str | None = None,
        remove=False,
        rule=None,
    ) -> None:
        super().__init__(custom_id=_menu_id(self,message_ref))
        self._view=view
        self._message_ref=message_ref
        self.check_claim = not remove and dispute.can_ask(view.payload)
        self.remove_first=remove
        self.rule=rule
        verb=f"Remove · Rule {rule}" if remove else "Reply only"
        self.title=f"{verb} · u/{view.payload.author}"[:45]
        self.body.label="Remove comment & reply publicly" if remove else "Public reply · no removal or lock"
        if default_body:
            self.body.default=default_body[:4000]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self._view.ensure_mod_from_modal(interaction):
            return
        await interaction.response.defer()
        body=str(self.body.value or "").strip()
        if not body:
            await self._view._notify_failure(interaction,"Reply body is required.")
            return
        remove_first=self.remove_first
        action_start = time.monotonic()
        try:
            if remove_first:
                if not await self._view.reserve_notice(interaction, self._message_ref):
                    return
                await self._view.reddit.remove_item(self._view.payload.fullname, spam=False)
            elif self.check_claim:
                if not await self._view.claim_still_open(self._message_ref):
                    await self._view._notify_failure(interaction, "Discussion changed or resolved. No reply sent.")
                    return
            reply_url = await self._view.reddit.reply(
                fullname=self._view.payload.fullname,
                body=body,
                sticky=False,lock=False)
        except Exception:
            await self._view._notify_failure(interaction,"Couldn't confirm the reply. Check Reddit before retrying.")
            return
        if remove_first:
            await self._view.ignore_after_notice(interaction)
        text=f"removed · Rule {self.rule} · replied" if remove_first else "replied"
        if reply_url:
            text+=f" ([reply]({reply_url}))"
        await self._view.complete_modal_action(interaction,self._message_ref,text,notice=remove_first,
                                               action_duration_s=time.monotonic()-action_start)


def _truncate_select_label(text: str, max_len: int = 100) -> str:
    text = str(text)
    if len(text) <= max_len:
        return text
    return text[: max(0, max_len - 3)] + "..."


def notice_reason(p,reddit,reason_set,reason,*,suggested=False):
    """The removal reason with the text that fits this post."""
    if p.kind=="submission" and reason.key=="11":
        from dataclasses import replace
        # Only here, since fixed_posts.py only watches the posts that were removed with this notice.
        reason=replace(reason,text=reason.text.rstrip()+"\n\nOnce you’ve added that, edit this post and we’ll take another look.")
    if (suggested and p.kind=="submission" and p.subreddit.casefold()=="pathofexile"
            and reason.key=="4" and (p.advice or {}).get("redirect")):
        from dataclasses import replace
        source=p.advice.get("existing_source") or ""
        intro=(f"Hey! The [original post](https://redd.it/{source}) is already up in r/PathOfExile2. We removed just the copy here."
               if re.fullmatch(r"[a-z0-9]{1,16}",source) else
               "Hey! This looks like a Path of Exile 2 post. Could you repost it in r/PathOfExile2?")
        reason=replace(reason,text=intro+" We keep this sub focused on Path of Exile 1 under [Rule 4](https://www.reddit.com/r/pathofexile/wiki/rules/#wiki_4._content_must_feature_path_of_exile_1).")
    topic=(p.advice or {}).get("topic") or ""
    if (suggested and p.kind=="submission" and reason.key=="7" and (p.advice or {}).get("variant")=="outage"
            and re.fullmatch(r"[a-z0-9]{1,16}",topic)):
        from dataclasses import replace
        reason=replace(reason,text=(
            f"Hey! There’s already a [thread for the current server problems](https://redd.it/{topic}). "
            "We’re keeping it to one so everyone can find the updates. Could you post there instead?"))
    if (suggested and p.kind=="submission" and reason.key=="8" and (p.advice or {}).get("variant")=="referral"):
        from dataclasses import replace
        reason=replace(reason,text=(
            "Hey! We keep referral codes in the referrals megathread under Rule 8. "
            "Could you ask there instead?"))
    if (suggested and p.kind=="submission" and reason.key=="2a"
            and (p.advice or {}).get("variant")=="identity_only"):
        from dataclasses import replace
        reason=replace(reason,text=(
            "Hey! We removed this under Rule 2a because the image shows who the player is, but it "
            "doesn’t show what happened. You’re welcome to repost as a general warning without "
            "identifying anyone, or include screenshots or video that show what happened."))
    if (suggested and p.kind=="submission" and reason.key=="3b"
            and (p.advice or {}).get("variant")=="accusation"):
        from dataclasses import replace
        reason=replace(reason,text=(
            "Hey! It’s fine to explain what you expected and how it turned out differently. "
            "We removed this under Rule 3b because it accuses the developers of deliberately lying. "
            "You’re welcome to repost your feedback without that accusation."))
    if p.kind == "submission" and reason.key == "8a" and not notice_only(p):
        from dataclasses import replace
        from .post_advice import FIRST_GAME, SECOND_GAME
        destination = re.search(
            r"\]\((https://www\.reddit\.com/r/" + re.escape(p.subreddit) +
            r"/search\?q=Questions\+Thread[^)#\s]*)\)", reason.text, re.I)
        variant = (p.advice or {}).get("variant")
        if destination and variant == "valuation":
            reason = replace(reason, text=(
                "Hey! Could you ask in the [Questions Thread]("+destination[1]+") instead? "
                "We keep individual price checks there under Rule 8a. Include your league and the item stats "
                "so people can help you price it."))
        elif (destination and p.subreddit.casefold() in (FIRST_GAME, SECOND_GAME)
              and reason_set.source == "toolbox_wiki" and re.fullmatch(r"t3_[a-z0-9]+", p.fullname)
              and getattr(getattr(reddit, "settings", None), "devvit_removal_messages", False)):
            # The copier verifies the post-specific link on the removing app's public notice.
            link = f"[Questions Thread]({destination[1]}#question-{p.fullname})"
            if variant == "short_help" and post_media.video(dict(url=p.link_url, body=p.snippet)):
                # The copier can't bring a video along.
                text = (f"Hey! We keep quick questions in the [Questions Thread]({destination[1]}) under Rule 8a. "
                        "Could you ask there instead? You can link your video in the comment.")
            elif variant == "short_help":
                text = (f"Hey! We keep quick questions in the {link} under Rule 8a. "
                        "We’ll try to copy yours there and let you know here when someone answers. "
                        "If you don’t see it there in 15 minutes, feel free to ask there yourself.")
            else:
                text = (f"Hey! We keep short questions and price checks in the {link} under Rule 8a. "
                        "We’ll try to copy short gameplay questions there and let you know when someone answers. "
                        "For a price check, please ask there with your league and item stats.")
            reason = replace(reason, text=text)
        elif destination and suggested and variant == "short_help":
            reason = replace(reason, text=(
                "Hey! Could you ask this in the [Questions Thread]("+destination[1]+") instead? "
                "We keep quick help questions there under Rule 8a."))
    return reason


def reason_form(view,ref,reason_set,reason,*,suggested=False):
    p=view.payload
    reason=notice_reason(p,view.reddit,reason_set,reason,suggested=suggested)
    body=render_removal_message(reason_set,reason,kind=p.kind,subreddit_name=p.subreddit,
                                title=p.title or p.fullname,url=p.permalink)
    if p.kind=="submission":
        return RemovalMessageModal(view,ref,default_title=f"Rule {reason.key}",default_body=body,
                                   template=(reason_set,reason) if reason_set.source=="toolbox_wiki" else None)
    return ReplyModal(view,ref,default_body=reason.text if reason_set.source=="toolbox_wiki" else body,
                      remove=True,rule=reason.key)


class RemovalReasonSelect(discord.ui.Select):
    def __init__(self, picker: "RemovalReasonPickerView") -> None:
        self._picker = picker
        options = picker.build_options()
        super().__init__(
            placeholder="Select a removal reason…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await self._picker.report_view._ensure_mod(interaction):
            return
        value = self.values[0]
        try:
            idx = int(value)
        except Exception:
            await interaction.response.send_message("Invalid selection.", ephemeral=True)
            return
        await self._picker.select_index(interaction, idx)


class RemovalReasonPickerView(discord.ui.View):
    def __init__(
        self,
        *,
        report_view: "ReportView",
        message_ref: MessageRef,
        reason_set: RemovalReasonSet,
        reasons: list[RemovalReason],
        page: int = 0,
    ) -> None:
        super().__init__(timeout=10 * 60)
        self.report_view = report_view
        self.message_ref = message_ref
        self.reason_set = reason_set
        self.reasons = reasons
        self.page = page
        self.page_size = 25

        self.select = RemovalReasonSelect(self)
        if not self.reasons:
            self.select.disabled = True
        self.add_item(self.select)
        for component in self.children:
            component.custom_id = _menu_id(self, message_ref)

        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = (self.page + 1) * self.page_size >= len(self.reasons)
        if len(self.reasons)<=self.page_size:
            self.remove_item(self.prev_button)
            self.remove_item(self.next_button)

    def build_options(self) -> list[discord.SelectOption]:
        start = self.page * self.page_size
        end = min(len(self.reasons), start + self.page_size)
        options: list[discord.SelectOption] = []
        for idx in range(start, end):
            reason = self.reasons[idx]
            label = _truncate_select_label(f"{reason.key} — {reason.title}", 100)
            options.append(discord.SelectOption(label=label, value=str(idx)))
        if not options:
            options.append(discord.SelectOption(label="(no reasons available)", value="-1"))
        return options

    def _source_label(self) -> str:
        if self.reason_set.source == "toolbox_wiki":
            return "Toolbox wiki"
        if self.reason_set.source == "subreddit_rules":
            return "Subreddit rules"
        return "None"

    def build_embed(self) -> discord.Embed:
        if self.reason_set.source == "none" or not self.reasons:
            embed = discord.Embed(
                title="Removal reasons unavailable",
                description=(
                    "No removal reasons could be loaded from the toolbox wiki or subreddit rules.\n"
                    "Use the existing Reply / Removal Message actions with manual text."
                ),
                color=discord.Color.orange(),
            )
            return embed

        pages=max(1,(len(self.reasons)+self.page_size-1)//self.page_size)
        submit="Submit to send a notice" if notice_only(self.report_view.payload) else "Submit to remove and reply"
        return discord.Embed(title="Choose a reason to edit",
            description=_escape_discord_text(_truncate(self.report_view.payload.title,120))+
                        f"\n{self._source_label()} · {self.page+1}/{pages} · {submit}",
            colour=discord.Colour.blurple())

    async def select_index(self, interaction, idx):
        if not 0<=idx<len(self.reasons):
            await interaction.response.send_message("Invalid selection.",ephemeral=True)
            return
        await interaction.response.send_modal(reason_form(
            self.report_view,self.message_ref,self.reason_set,self.reasons[idx]))
        if interaction.message and interaction.message.flags.ephemeral:
            try:
                await interaction.message.delete()
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Prev page", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self.report_view._ensure_mod(interaction):
            return
        if self.page <= 0:
            await interaction.response.defer(ephemeral=True, thinking=False)
            return
        view = RemovalReasonPickerView(
            report_view=self.report_view,
            message_ref=self.message_ref,
            reason_set=self.reason_set,
            reasons=self.reasons,
            page=self.page - 1,
        )
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="Next page", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self.report_view._ensure_mod(interaction):
            return
        if (self.page + 1) * self.page_size >= len(self.reasons):
            await interaction.response.defer(ephemeral=True, thinking=False)
            return
        view = RemovalReasonPickerView(
            report_view=self.report_view,
            message_ref=self.message_ref,
            reason_set=self.reason_set,
            reasons=self.reasons,
            page=self.page + 1,
        )
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

class MoreActionsSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label="Reply without removing", value="reply"),
            discord.SelectOption(label="Remove silently", value="silent"),
            discord.SelectOption(label="Mark as spam", value="spam"),
            discord.SelectOption(label="Toggle lock on this item", value="lock"),
            discord.SelectOption(label="Removal reason…", value="removal_reason"),
            discord.SelectOption(label="Modmail", value="modmail"),
            discord.SelectOption(label="Ban user", value="ban"),
            discord.SelectOption(label="Refresh state", value="refresh"),
        ]
        super().__init__(
            placeholder="More actions...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="rmd_more_actions",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ReportView):
            await interaction.response.send_message("Unexpected view.", ephemeral=True)
            return
        if view.payload.handled:
            await interaction.response.send_message("Already marked handled.", ephemeral=True)
            return
        if not await view._ensure_mod(interaction):
            return
        ref = view._message_ref_from_interaction(interaction)
        if ref is None:
            await interaction.response.send_message("Message context unavailable.", ephemeral=True)
            return

        selected = self.values[0]
        if selected in ("spam","lock","silent"):
            button={"spam":view.spam_button,"lock":view.lock_button,"silent":view.remove_button}[selected]
            await button.callback(interaction)
            return
        if selected == "ban":
            await interaction.response.send_modal(BanModal(view, ref, view.payload.author))
            return
        if selected == "modmail":
            await interaction.response.send_modal(ModmailModal(view, ref, view.payload.author))
            return
        if selected == "reply":
            await interaction.response.send_modal(ReplyModal(view, ref, default_body=dispute.draft(view.payload)))
            return
        if selected == "removal_reason":
            await interaction.response.defer(ephemeral=True, thinking=True)
            await show_reasons(interaction, view, ref)
            return
        if selected == "refresh":
            await interaction.response.defer(ephemeral=True, thinking=True)
            total_start = time.monotonic()
            refresh_start = time.monotonic()
            refresh_failed = False
            try:
                await view._refresh_state()
            except Exception as exc:
                refresh_failed = True
                refresh_s = time.monotonic() - refresh_start
                total_s = time.monotonic() - total_start
                view._log_action_timing(
                    interaction,
                    "refreshed state",
                    total_s=total_s,
                    refresh_s=refresh_s,
                    refresh_failed=refresh_failed,
                )
                logger.exception("Refresh state failed")
                await interaction.followup.send(f"Refresh failed: {exc}", ephemeral=True)
                return
            refresh_s = time.monotonic() - refresh_start
            update_start = time.monotonic()
            await view._apply_message_update(interaction, ref)
            update_s = time.monotonic() - update_start
            total_s = time.monotonic() - total_start
            view._log_action_timing(
                interaction,
                "refreshed state",
                total_s=total_s,
                refresh_s=refresh_s,
                update_s=update_s,
            )
            await interaction.delete_original_response()
            return

        await interaction.response.send_message("Unknown selection.", ephemeral=True)


class ReportView(discord.ui.View):
    def __init__(
        self,
        payload: ReportViewPayload,
        store: BotStore,
        reddit: RedditApi,
        allowed_role_ids: set[int],
        *,
        demo_mode: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.payload = payload
        self.store = store
        self.reddit = reddit
        self.allowed_role_ids = allowed_role_ids
        self.demo_mode = demo_mode
        self._pending=False
        # The rows the buttons were declared with, so the working card can be
        # put back exactly as it was after somebody reopens the alert.
        self._declared_rows = [(item, item.row) for item in self.children]
        self._open_button = discord.ui.Button(
            label="Open comment" if payload.kind=="comment" else "Open on Reddit",
            style=discord.ButtonStyle.link,
            url=_context_permalink(payload.permalink, payload.kind),
            row=2,
        )
        if payload.handled:
            self._collapse_to_handled()
        else:
            self._restore_actions()

    def _update_toggle_labels(self) -> None:
        self.lock_button.label = "Unlock" if self.payload.locked else "Lock"

    def _collapse_to_handled(self) -> None:
        """A closed alert needs two things: a way to look at the item, and a way
        back if the wrong one got closed.

        Everything else goes, rather than being greyed out. Disabled controls
        left two rows of dead buttons under every card in the queue.
        """
        for child in list(self.children):
            self.remove_item(child)
        self._open_button.row = 0
        self.add_item(self._open_button)
        self.unhandle_button.row = 0
        self.unhandle_button.disabled = False
        self.add_item(self.unhandle_button)

    def _restore_actions(self) -> None:
        """The working card: every action on its declared row, the menu, the link."""
        for child in list(self.children):
            self.remove_item(child)
        if deleted_post(self.payload):
            self.handled_button.row=0
            self._open_button.row=0
            self.add_item(self.handled_button)
            self.add_item(self._open_button)
            return
        for item, row in self._declared_rows:
            if item in (self.unhandle_button,self.spam_button,self.lock_button,self.remove_button):
                continue
            item.row = row
            item.disabled = False
            self.add_item(item)
        self._open_button.row = 2
        self.add_item(self._open_button)
        more = MoreActionsSelect()
        more.row = 1
        self.add_item(more)
        key=rule_hint(self.payload)
        advice=self.payload.advice or {}
        if advice.get("manual_notice"):
            key=None
        neutral = (not suggests_approval(self.payload) if self.payload.kind=="submission"
                   else key or disputed(self.payload) or advice.get("action")=="review")
        ask_first = dispute.can_ask(self.payload)
        self.approve_button.style=discord.ButtonStyle.secondary if neutral or ask_first else discord.ButtonStyle.success
        # Keep rmd_explain attached to what the previous version displayed on existing cards.
        down=notice_only(self.payload)
        picker=discord.ui.Button(label="Add reason…" if down else "Remove + reason…",style=discord.ButtonStyle.secondary,
                                 custom_id="rmd_pick_rule" if key else "rmd_explain",row=0)
        picker.callback=self._choose_rule if key else self._explain
        self.add_item(picker)
        if key:
            shortcut=discord.ui.Button(label=f"Rule {key} notice…" if down else f"Remove under Rule {key}…",row=0,custom_id="rmd_explain",
                                       style=discord.ButtonStyle.primary if suggests_removal(self.payload) and not down and not ask_first else discord.ButtonStyle.secondary)
            shortcut.callback=self._explain
            self.add_item(shortcut)
        if ask_first:
            ask = discord.ui.Button(label="Ask for evidence…", style=discord.ButtonStyle.primary,
                                    custom_id="rmd_check_claim", row=0)
            ask.callback = self._ask
            self.add_item(ask)
        self._update_toggle_labels()

    async def _ask(self, interaction):
        if not await self._ensure_mod(interaction):
            return
        ref = self._message_ref_from_interaction(interaction)
        if not ref or not dispute.can_ask(self.payload):
            await interaction.response.send_message("Check the current card.", ephemeral=True)
            return
        await interaction.response.send_modal(ReplyModal(self, ref, default_body=dispute.draft(self.payload)))

    async def _choose_rule(self, interaction):
        if not await self._ensure_mod(interaction):
            return
        ref=self._message_ref_from_interaction(interaction)
        if not ref or self.payload.handled:
            await interaction.response.send_message("Check the current card.",ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True,thinking=True)
        await show_reasons(interaction,self,ref)

    async def _explain(self, interaction):
        # A background edit may have added or changed the shortcut while the
        # gateway still has the earlier callback. Honor the clicked message.
        buttons = [b for row in interaction.message.components for b in row.children
                   if getattr(b, "custom_id", None) == "rmd_explain"]
        label = buttons[0].label if len(buttons) == 1 else ""
        if label in ("Remove + reason…", "Add reason…"):
            return await self._choose_rule(interaction)
        match = re.fullmatch(r"(?:Remove under Rule (\w+)|Rule (\w+) notice)…", label or "")
        ref = self._message_ref_from_interaction(interaction)
        if ref and match and not self._pending:
            record = await self.store.get_view(ref.message_id)
            if record and record.channel_id == ref.channel_id and record.guild_id == ref.guild_id:
                current = ReportViewPayload.from_dict(record.payload)
                if (current.fullname == self.payload.fullname and current.setup_id == self.payload.setup_id
                        and not current.handled and rule_hint(current) == (match[1] or match[2])
                        and notice_only(current) == bool(match[2])):
                    view = ReportView(current, self.store, self.reddit, self.allowed_role_ids, demo_mode=self.demo_mode)
                    return await view._preview(interaction)
        await interaction.response.send_message("This card changed. Use the latest buttons.", ephemeral=True)

    async def _preview(self, interaction):
        if not await self._ensure_mod(interaction):
            return
        ref=self._message_ref_from_interaction(interaction)
        if not ref or self.payload.handled:
            await interaction.response.send_message("Check the current card.",ephemeral=True)
            return
        key=rule_hint(self.payload)
        if key:
            try:
                reason_set=await asyncio.wait_for(self.reddit.fetch_removal_reasons(
                    self.payload.subreddit,kind=self.payload.kind),timeout=2.1)
                reason=matching_reason(reason_set,self.payload.kind,key,self.payload.advice)
            except Exception:
                reason=None
            if reason:
                await interaction.response.send_modal(reason_form(self,ref,reason_set,reason,suggested=True))
                return
        await interaction.response.defer(ephemeral=True,thinking=True)
        await show_reasons(interaction,self,ref)

    async def claim_still_open(self, ref):
        p = self.payload
        row = await self.store.get_view(ref.message_id)
        if (not row or row.payload.get("handled") or row.payload.get("fullname") != p.fullname
                or row.payload.get("setup_id") != p.setup_id or row.payload.get("reopened_at") != p.reopened_at):
            return False
        if self._pending or not dispute.can_ask(p):
            return False
        if not hasattr(self.reddit, "review_state"):
            # The legacy client returns complete items through the reports feed.
            fresh = next((x for x in await self.reddit.fetch_reports() if x.fullname == p.fullname), None)
            return (fresh is not None and fresh.author == p.author and fresh.title == p.title
                    and fresh.snippet == p.snippet and dispute.can_ask(
                        ReportViewPayload.from_reported_item(fresh, setup_id=p.setup_id)))
        raw = await self.reddit.review_state(p.fullname)
        if (raw.get("approved") is not False or raw.get("removed") is not False
                or raw.get("ignore_reports") is not False or raw.get("num_reports", 0) <= 0):
            return False
        fresh = ReportViewPayload.from_reported_item(self.reddit.review_item(raw), setup_id=p.setup_id)
        return (dispute.can_ask(fresh) and fresh.author == p.author and fresh.title == p.title
                and fresh.snippet == p.snippet and fresh.fullname == p.fullname)

    async def _validate_review_reply(self) -> None:
        p = self.payload
        if p.kind != "comment" or not p.review_reason:
            return
        latest = await self.reddit.review_state(p.fullname)
        if (latest.get("removed") is not False or latest.get("approved") is not False
                or latest.get("ignore_reports") is not False or latest.get("removed_by_category")
                or latest.get("num_reports",0) < 2 or latest.get("author") != p.author
                or self.reddit.review_item(latest).snippet != p.snippet):
            raise ValueError("The comment changed. Check Reddit before acting.")

    async def ignore_after_notice(self,interaction):
        try:
            await self.reddit.set_ignore_reports(self.payload.fullname,True)
        except Exception:
            await self._notify_failure(interaction,"Notice sent. Couldn’t confirm that reports were cleared.")

    async def reserve_notice(self, interaction, ref) -> bool:
        row = await self.store.get_view(ref.message_id)
        p = self.payload
        if p.handled or (row and row.payload.get("fullname") == p.fullname and row.payload.get("handled")):
            await self._notify_failure(interaction,"This one’s already done. Nothing else was sent.")
            return False
        if (self._pending or not row or row.guild_id != interaction.guild_id or row.channel_id != interaction.channel_id
                or row.payload.get("fullname") != p.fullname or row.payload.get("setup_id") != p.setup_id
                or row.payload.get("reopened_at") != p.reopened_at or row.payload.get("handled") or p.handled):
            await self._notify_failure(interaction,"The card changed or closed. Nothing sent from this form.")
            return False
        await self._validate_review_reply()
        if not await self.store.claim_notice(p.setup_id or str(row.guild_id), p.fullname):
            await self._notify_failure(interaction,"Someone already submitted a notice in the last day. Check the post. No second notice sent.")
            return False
        return True

    async def _safe_defer(self, interaction: discord.Interaction) -> None:
        """Acknowledge the press, but don't let an already-expired interaction
        take the whole button action down with it.

        Discord invalidates an interaction 3 seconds after creating it. A
        gateway hiccup can eat that budget before this even runs, and
        interaction.response.defer() then raises NotFound (10062, "Unknown
        interaction"). Every step after this call only needs the bot's own
        token, not the interaction's, so swallow the expiry and keep going
        rather than silently dropping the mod's click.
        """
        try:
            await interaction.response.defer()
        except (discord.NotFound, discord.HTTPException):
            logger.warning(
                "Interaction already expired before defer() could run; "
                "proceeding with the action anyway"
            )

    async def _ensure_mod(self, interaction: discord.Interaction) -> bool:
        if self._pending:
            await interaction.response.send_message("A moderator is already acting on this card.",ephemeral=True)
            return False
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if is_allowed_moderator(member, self.allowed_role_ids):
            acting_discord_user.set(interaction.user.id)
            pressed(interaction)
            return True
        await interaction.response.send_message("Allowed mod role required.", ephemeral=True)
        return False

    async def ensure_mod_from_modal(self, interaction: discord.Interaction) -> bool:
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if is_allowed_moderator(member, self.allowed_role_ids):
            acting_discord_user.set(interaction.user.id)
            pressed(interaction)
            return True
        await interaction.response.send_message("Allowed mod role required.", ephemeral=True)
        return False

    def _message_ref_from_interaction(self, interaction: discord.Interaction) -> MessageRef | None:
        if not interaction.message or not interaction.guild:
            return None
        return MessageRef(
            message_id=interaction.message.id,
            channel_id=interaction.message.channel.id,
            guild_id=interaction.guild.id,
        )

    async def _persist(self, ref: MessageRef) -> None:
        await self.store.save_view(
            ViewRecord(
                message_id=ref.message_id,
                channel_id=ref.channel_id,
                guild_id=ref.guild_id,
                payload=self.payload.to_dict(),
                created_at=time.time(),
            )
        )

    async def _fetch_message_for_ref(
        self,
        interaction: discord.Interaction,
        ref: MessageRef,
    ) -> discord.Message | None:
        client = interaction.client
        channel = client.get_channel(ref.channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            guild = interaction.guild
            if guild is None:
                guild_obj = client.get_guild(ref.guild_id)
            else:
                guild_obj = guild
            if guild_obj is not None:
                try:
                    fetched = await guild_obj.fetch_channel(ref.channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    fetched = None
                channel = fetched if isinstance(fetched, (discord.TextChannel, discord.Thread)) else None

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return None
        try:
            return await channel.fetch_message(ref.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    def _append_action(self, interaction: discord.Interaction, action_text: str) -> None:
        user = interaction.user
        actor = user.display_name if isinstance(user, discord.Member) else str(user)
        self.payload.action_log.append(f"{_utc_stamp()} - {actor}: {action_text}")
        if self.demo_mode:
            logger.info("[demo] %s %s", self.payload.fullname, action_text)

    def _log_action_timing(
        self,
        interaction: discord.Interaction,
        action_text: str,
        *,
        total_s: float,
        action_s: float | None = None,
        refresh_s: float | None = None,
        update_s: float | None = None,
        refresh_failed: bool = False,
    ) -> None:
        user = interaction.user
        actor = user.display_name if isinstance(user, discord.Member) else str(user)
        stamp = _utc_stamp()
        parts = [f"total={_format_duration(total_s)}"]
        if action_s is not None:
            parts.append(f"action={_format_duration(action_s)}")
        if refresh_s is not None:
            parts.append(f"refresh={_format_duration(refresh_s)}")
        if update_s is not None:
            parts.append(f"update={_format_duration(update_s)}")
        if refresh_failed:
            parts.append("refresh_failed")
        logger.info(
            "Audit Log %s - %s: %s (%s) [r/%s %s]",
            stamp,
            actor,
            action_text,
            ", ".join(parts),
            self.payload.subreddit,
            self.payload.fullname,
        )

    async def _refresh_state(self) -> dict[str, object]:
        state = await self.reddit.refresh_state(self.payload.fullname)
        self.payload.locked = bool(state.get("locked", self.payload.locked))
        self.payload.reports_ignored = bool(
            state.get("reports_ignored", self.payload.reports_ignored)
        )
        if "removed_by_category" in state:
            category = state["removed_by_category"]
            self.payload.removed_by_category = category if isinstance(category, str) else None
        self.payload.removed = bool(state.get("removed", self.payload.removed))
        self.payload.approved = bool(state.get("approved", self.payload.approved))
        raw_num_reports = state.get("num_reports", self.payload.num_reports)
        if isinstance(raw_num_reports, (int, float, str)):
            try:
                self.payload.num_reports = int(raw_num_reports)
            except ValueError:
                pass
        raw_num_comments = state.get("num_comments", self.payload.num_comments)
        if isinstance(raw_num_comments, (int, float, str)):
            try:
                self.payload.num_comments = int(raw_num_comments)
            except ValueError:
                pass
        self._update_toggle_labels()
        return state

    async def _pull_reddit_side_actions(
        self, interaction: discord.Interaction, ref: MessageRef
    ) -> None:
        """Fold in anything done on Reddit before the moderator pressed the button."""
        setup_id = self.payload.setup_id or str(ref.guild_id)
        subreddit = self.payload.subreddit
        entries: list = []
        if subreddit:
            try:
                entries = await self.reddit.fetch_recent_modlog_entries(
                    subreddit, limit=_HANDLED_MODLOG_LIMIT
                )
            except Exception:
                logger.exception("Failed to fetch modlog after Mark Handled")
        if entries:
            try:
                await self.store.save_modlog_entries(setup_id, entries)
            except Exception:
                logger.exception("Failed to persist modlog entries")

        changed = False
        existing = set(self.payload.action_log)
        for fullname, _created_utc, line in entries:
            if fullname != self.payload.fullname or line in existing:
                continue
            self.payload.action_log.append(line)
            existing.add(line)
            changed = True

        # Also refresh removed/approved so the Status line reflects the action
        # rather than only saying handled.
        try:
            before = (self.payload.removed, self.payload.approved, self.payload.locked)
            await self._refresh_state()
            if (self.payload.removed, self.payload.approved, self.payload.locked) != before:
                changed = True
        except Exception:
            logger.exception("Failed to refresh state after Mark Handled")

        if changed:
            await self._apply_message_update(interaction, ref)

    async def _apply_message_update(self, interaction: discord.Interaction, ref: MessageRef) -> bool:
        """Save the decision, then redraw. A slow or failed redraw never loses the decision."""
        self.payload.undrawn = True
        try:
            await self._persist(ref)
        except Exception:
            logger.exception("Failed to persist alert payload for message %s", ref.message_id)
            return False
        if self.payload.handled:
            setup_id = self.payload.setup_id or str(ref.guild_id)
            try:
                await self.store.mark_handled(self.payload.fullname, setup_id)
            except Exception:
                logger.exception("Failed to mark item handled: %s", self.payload.fullname)
            mail = getattr(interaction.client, "mail_cards", None)
            if mail and self.payload.kind == "submission":
                _spawn(mail.post_decided(setup_id, self.payload.fullname, ref.guild_id), "modmail refresh")
        if await through_press(interaction, ref.message_id, **self._card()):
            self.payload.undrawn = False
            await self._persist(ref)
        else:
            self.redraw_later(interaction.client, ref)
        return True

    def _card(self) -> dict[str, object]:
        embeds, attachment = build_report_message(self.payload)
        return {"embeds": embeds, "view": self, "content": report_title(self.payload),
                "attachments": [attachment] if attachment else [], "allowed_mentions": discord.AllowedMentions.none()}

    def redraw_later(self, client, ref: MessageRef) -> None:
        EDITS.later(ref.message_id, lambda: self._draw_saved(client, ref))

    async def _draw_saved(self, client, ref: MessageRef) -> bool:
        row = await self.store.get_view(ref.message_id)
        if not row or not row.payload.get("undrawn"):
            return True
        channel = client.get_channel(ref.channel_id) or await client.fetch_channel(ref.channel_id)
        saved = ReportView(ReportViewPayload.from_dict(row.payload), self.store, self.reddit,
                           self.allowed_role_ids, demo_mode=self.demo_mode)
        try:
            await channel.get_partial_message(ref.message_id).edit(**saved._card())
        except discord.NotFound:
            return True
        except discord.HTTPException as exc:
            logger.info("Card %s redraw refused (%s)", ref.message_id, exc.code)
            return False
        latest = await self.store.get_view(ref.message_id)
        if latest and latest.payload != row.payload:
            return False
        saved.payload.undrawn = self.payload.undrawn = False
        await self.store.save_view(ViewRecord(message_id=ref.message_id, channel_id=ref.channel_id, guild_id=ref.guild_id,
                                              payload=saved.payload.to_dict(), created_at=row.created_at))
        return True

    async def _confirm_decision(self, interaction, ref, decision, *, notice=False):
        """Return False if a different card revision has taken over."""
        removing = decision == "remove"
        self._pending = True
        try:
            for attempt, delay in enumerate(_CONFIRM_DELAYS):
                if attempt == 1:
                    try:
                        self.clear_items()
                        label = ("Notice sent · confirming removal…" if notice else
                                 "Confirming removal…" if removing else "Confirming approval…")
                        self.add_item(discord.ui.Button(label=label, disabled=True, row=0))
                        self._open_button.row=1
                        self.add_item(self._open_button)
                        await through_press(interaction,ref.message_id,view=self)
                    except Exception:
                        logger.warning("Could not display pending decision")
                if delay:
                    await asyncio.sleep(delay)
                try:
                    state = await self._refresh_state()
                except Exception:
                    logger.warning("Decision read failed on attempt %s",attempt+1)
                    continue
                if state.get("author_deleted") or deleted_post(self.payload):
                    break
                if self.payload.held_by or (not notice and state.get("reports_ignored") is not True):
                    continue
                if (state.get("removed") is removing
                        and state.get("approved") is (not removing)
                        and (not removing or self.payload.removed_by_category in (None,"moderator"))):
                    self.payload.handled = True
                    break
            if self.store is not None and attempt:
                row = await self.store.get_view(ref.message_id)
                if (not row or row.payload.get("handled")
                        or row.payload.get("fullname") != self.payload.fullname
                        or row.payload.get("setup_id") != self.payload.setup_id
                        or row.payload.get("reopened_at") != self.payload.reopened_at):
                    return False
            return True
        finally:
            self._pending = False
            if self.payload.handled:
                self._collapse_to_handled()
            else:
                self._restore_actions()

    async def complete_modal_action(
        self,
        interaction: discord.Interaction,
        ref: MessageRef,
        action_text: str,
        *,
        action_duration_s: float | None = None,
        notice: bool = False,
    ) -> None:
        total_start = time.monotonic()
        self._append_action(interaction, action_text)
        refresh_start = time.monotonic()
        refresh_failed = False
        try:
            if notice:
                if not await self._confirm_decision(interaction,ref,"remove",notice=True):
                    return
            else:
                await self._refresh_state()
        except Exception:
            refresh_failed = True
            logger.exception("Failed to refresh Reddit state after modal action")
        refresh_s = time.monotonic() - refresh_start
        update_start = time.monotonic()
        try:
            if await self._apply_message_update(interaction, ref) is False:
                await self._notify_failure(interaction,"The action went through, but I couldn’t save it to the card. Check Reddit before pressing again.")
        except Exception:
            logger.exception("Failed to refresh card after modal action")
            await self._notify_failure(interaction,"The action went through, but I couldn’t save it to the card. Check Reddit before pressing again.")
        update_s = time.monotonic() - update_start
        total_s = time.monotonic() - total_start
        if action_duration_s is not None:
            total_s += action_duration_s
        self._log_action_timing(
            interaction,
            action_text,
            total_s=total_s,
            action_s=action_duration_s,
            refresh_s=refresh_s,
            update_s=update_s,
            refresh_failed=refresh_failed,
        )
        if notice and not self.payload.handled:
            await self._notify_failure(interaction,"Notice sent once. Removal is still unconfirmed after a minute. Don’t resend the notice. The queue will keep checking.")

    async def _notify_failure(self, interaction: discord.Interaction, content: str) -> None:
        """Tell the moderator that something did not work.

        Only used when an action fails. Success is visible on the card itself,
        so saying so again costs the moderator a message to dismiss.

        This must stay a followup. These buttons acknowledge with a deferred
        update, so the interaction's original response is the alert message, and
        editing it would replace the card with this text.
        """
        try:
            await interaction.followup.send(content, ephemeral=True)
        except discord.HTTPException:
            logger.debug("Could not deliver failure notice to moderator: %s", content)

    def _mark_action_failed(self, action_text: str) -> None:
        """Flip an optimistic action log line to show the action did not take."""
        for i in range(len(self.payload.action_log) - 1, -1, -1):
            if self.payload.action_log[i].endswith(action_text):
                self.payload.action_log[i] += "  (FAILED)"
                return

    async def _finish_button_action(
        self,
        interaction: discord.Interaction,
        ref: "MessageRef",
        action_text: str,
        action_coro,
        *,
        decision: str | None,
        total_start: float,
    ) -> None:
        """Do the slow Reddit half after the moderator has already been answered."""
        action_start = time.monotonic()
        try:
            if decision:
                await self._validate_review_reply()
            await action_coro()
            if decision:
                await self.reddit.set_ignore_reports(self.payload.fullname, True)
        except Exception as exc:
            logger.exception("Action failed: %s", action_text)
            self._pending=False
            self._restore_actions()
            self._mark_action_failed(action_text)
            try:
                await self._apply_message_update(interaction, ref)
            except Exception:
                logger.exception("Failed to correct alert after a failed action")
            await self._notify_failure(interaction, f"Action failed: {exc}")
            return
        action_s = time.monotonic() - action_start

        refresh_start = time.monotonic()
        refresh_failed = False
        try:
            if decision:
                if not await self._confirm_decision(interaction,ref,decision):
                    return
            else:
                await self._refresh_state()
        except Exception:
            refresh_failed = True
            logger.exception("Failed to refresh Reddit state after action")
        refresh_s = time.monotonic() - refresh_start

        self._pending=False
        if not self.payload.handled:
            self._restore_actions()
            if decision:
                await self._notify_failure(interaction,"Reddit accepted the request. The queue will keep checking the result. Don’t repeat the action.")
        update_start = time.monotonic()
        try:
            await self._apply_message_update(interaction, ref)
        except Exception:
            logger.exception("Failed to apply post action update")
        update_s = time.monotonic() - update_start

        self._log_action_timing(
            interaction,
            action_text,
            total_s=time.monotonic() - total_start,
            action_s=action_s,
            refresh_s=refresh_s,
            update_s=update_s,
            refresh_failed=refresh_failed,
        )

    async def _run_button_action(
        self,
        interaction: discord.Interaction,
        action_text: str,
        action_coro,
        *,
        decision: str | None = None,
    ) -> None:
        if self.payload.handled:
            await interaction.response.send_message("Already marked handled.", ephemeral=True)
            return
        if not await self._ensure_mod(interaction):
            return
        ref = self._message_ref_from_interaction(interaction)
        if ref is None:
            await interaction.response.send_message("Message context unavailable.", ephemeral=True)
            return

        # Apply optimistically. The Reddit write is the slow part, p90 about 15s
        # and worst case 36s, and it accounted for 71% of button latency while
        # the moderator sat watching a spinner. Record the action and redraw the
        # alert straight away; the write runs in the background and corrects the
        # alert if it fails.
        #
        # A deferred update rather than a thinking reply: it acknowledges the
        # press without creating a message, so the redrawn card is the feedback.
        self._pending=True
        for child in self.children:
            if not getattr(child,"url",None):
                child.disabled=True
        await self._safe_defer(interaction)
        total_start = time.monotonic()
        self._append_action(interaction, action_text)
        try:
            await self._apply_message_update(interaction, ref)
        except Exception:
            logger.exception("Failed to update alert optimistically")

        # Held rather than fired and forgotten. A failure in the background half
        # must reach the log, otherwise the moderator is left with an alert that
        # says the action was applied when it was not.
        _spawn(
            self._finish_button_action(
                interaction,
                ref,
                action_text,
                action_coro,
                decision=decision,
                total_start=total_start,
            ),
            "button action %r on %s" % (action_text, self.payload.fullname),
        )

    @discord.ui.button(
        label="Approve",
        style=discord.ButtonStyle.success,
        custom_id="rmd_approve",
        row=0,
    )
    async def approve_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._run_button_action(
            interaction, "approved + ignored reports",
            lambda: self.reddit.approve_item(self.payload.fullname), decision="approve",
        )

    @discord.ui.button(
        label="Remove",
        style=discord.ButtonStyle.danger,
        custom_id="rmd_remove",
        row=0,
    )
    async def remove_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._run_button_action(
            interaction,
            "removed item",
            lambda: self.reddit.remove_item(self.payload.fullname, spam=False),
            decision="remove",
        )

    @discord.ui.button(
        label="Spam",
        style=discord.ButtonStyle.danger,
        custom_id="rmd_spam",
        row=0,
    )
    async def spam_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._run_button_action(
            interaction,
            "removed as spam",
            lambda: self.reddit.remove_item(self.payload.fullname, spam=True),
            decision="remove",
        )

    @discord.ui.button(
        label="Lock",
        style=discord.ButtonStyle.danger,
        custom_id="rmd_lock_toggle",
        row=0,
    )
    async def lock_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        new_locked_state = not self.payload.locked
        verb = "locked" if new_locked_state else "unlocked"
        await self._run_button_action(
            interaction,
            f"{verb} item",
            lambda: self.reddit.set_lock(self.payload.fullname, new_locked_state),
        )

    @discord.ui.button(
        label="Mark Unhandled",
        style=discord.ButtonStyle.secondary,
        custom_id="rmd_mark_unhandled",
        row=0,
    )
    async def unhandle_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        """Put a closed alert back in the queue.

        Mark Handled used to be a one way door, so a mis-press meant the alert
        was gone with nothing to press to get it back.
        """
        if not await self._ensure_mod(interaction):
            return
        if not self.payload.handled:
            await interaction.response.send_message("This one is already open.", ephemeral=True)
            return
        ref = self._message_ref_from_interaction(interaction)
        if ref is None:
            await interaction.response.send_message("Message context unavailable.", ephemeral=True)
            return

        if self.demo_mode:
            self._append_action(interaction, "marked unhandled (demo)")
            await interaction.response.defer()
            await self._apply_message_update(interaction, ref)
            return

        self.payload.handled = False
        self.payload.reopened_at = time.time()
        self._append_action(interaction, "marked unhandled")
        self._restore_actions()
        start = time.monotonic()
        await interaction.response.defer()
        await self._apply_message_update(interaction, ref)
        setup_id = self.payload.setup_id or str(ref.guild_id)
        try:
            await self.store.mark_unhandled(self.payload.fullname, setup_id)
        except Exception:
            logger.exception("Failed to reopen item: %s", self.payload.fullname)
        total_s = time.monotonic() - start
        self._log_action_timing(
            interaction,
            "marked unhandled",
            total_s=total_s,
            update_s=total_s,
        )

    @discord.ui.button(
        label="Mark Handled",
        style=discord.ButtonStyle.secondary,
        custom_id="rmd_mark_handled",
        row=2,
    )
    async def handled_button(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not await self._ensure_mod(interaction):
            return
        if self.payload.handled:
            await interaction.response.send_message("Already marked handled.", ephemeral=True)
            return
        ref = self._message_ref_from_interaction(interaction)
        if ref is None:
            await interaction.response.send_message("Message context unavailable.", ephemeral=True)
            return

        if self.demo_mode:
            self._append_action(interaction, "marked handled (demo)")
            start = time.monotonic()
            await interaction.response.defer(ephemeral=True, thinking=False)
            await self._apply_message_update(interaction, ref)
            total_s = time.monotonic() - start
            self._log_action_timing(
                interaction,
                "marked handled (demo)",
                total_s=total_s,
                update_s=total_s,
            )
            await interaction.followup.send("Logged (demo).", ephemeral=True)
            return

        self.payload.handled = True
        self._append_action(interaction, "marked handled")
        self._collapse_to_handled()
        start = time.monotonic()
        await interaction.response.defer()
        await self._apply_message_update(interaction, ref)
        total_s = time.monotonic() - start
        self._log_action_timing(
            interaction,
            "marked handled",
            total_s=total_s,
            update_s=total_s,
        )

        # Done in the background so the button stays instant: the card is
        # already redrawn and updates again a moment later if Reddit shows the
        # moderator acted there.
        _spawn(self._pull_reddit_side_actions(interaction, ref),
               "Reddit side actions for %s" % self.payload.fullname)


async def show_reasons(interaction, view, ref, *, recovered=False):
    try:
        reason_set = await view.reddit.fetch_removal_reasons(
            view.payload.subreddit,
            kind=view.payload.kind,
        )
    except Exception:
        logger.exception("Failed to load removal reasons")
        await interaction.edit_original_response(
            content="Failed to load removal reasons. "
                    "Try again or use Reply / Removal Message.",
        )
        return
    reasons = reason_set.applicable_reasons(view.payload.kind)
    picker = RemovalReasonPickerView(
        report_view=view,
        message_ref=ref,
        reason_set=reason_set,
        reasons=reasons,
        page=0,
    )
    await interaction.edit_original_response(
        content="That menu expired. Nothing was sent from this click. Choose the reason again." if recovered else None,
        embed=picker.build_embed(), view=picker
    )
