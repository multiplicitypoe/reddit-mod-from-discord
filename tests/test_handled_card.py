"""A closed alert should read as a record, and closing it should be reversible.

Marking an alert handled left every button in place, greyed out: two rows of
dead controls under a card nobody can act on. It was also a one way door, so a
mis-press meant the alert was gone from the queue with no way back.

A handled card now carries two things. A way to look at the item, and a way to
undo the close.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import discord  # noqa: E402

from reddit_mod_from_discord.discord_ui.report_view import ReportView  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402


def payload(**kw):
    base = dict(
        fullname="t3_abc",
        kind="submission",
        subreddit="examplesub",
        author="someone",
        permalink="https://reddit.com/r/examplesub/comments/abc",
        link_url=None,
        media_url=None,
        thumbnail_url=None,
        title="A post",
        snippet="body",
        num_reports=3,
        created_utc=0.0,
        num_comments=0,
        locked=False,
        reports_ignored=False,
        removed=False,
        approved=False,
        user_reports=[],
        mod_reports=[],
    )
    base.update(kw)
    return ReportViewPayload(**base)


def view_for(**kw):
    # discord.py wants a running loop to build a View, so give it one.
    async def build():
        return ReportView(payload(**kw), store=None, reddit=None, allowed_role_ids=set())

    return asyncio.run(build())


def labels(view):
    return [getattr(c, "label", None) or type(c).__name__ for c in view.children]


def test_an_open_alert_keeps_its_full_toolset():
    shown = labels(view_for())
    assert "Approve" in shown
    assert "Remove" in shown
    assert "Mark Handled" in shown
    assert "Mark Unhandled" not in shown


def test_a_handled_alert_shows_only_a_link_and_a_way_back():
    view = view_for(handled=True)
    shown = labels(view)
    assert shown == ["Open on Reddit", "Mark Unhandled"], shown


def test_a_handled_alert_fits_on_one_row():
    view = view_for(handled=True)
    rows = {getattr(c, "row", None) for c in view.children}
    assert rows == {0}, f"handled card spread over rows {sorted(rows)}"


def test_nothing_on_a_handled_card_is_a_dead_control():
    for child in view_for(handled=True).children:
        assert not getattr(child, "disabled", False), f"{child} is disabled rather than gone"


def test_unmarking_restores_the_toolset():
    """The reverse of the collapse, in place, without rebuilding the message."""
    view = view_for(handled=True)
    view.payload.handled = False
    view._restore_actions()
    shown = labels(view)
    assert "Approve" in shown
    assert "Mark Handled" in shown
    assert "Mark Unhandled" not in shown
    assert "Open on Reddit" in shown


def test_collapsing_and_restoring_repeatedly_does_not_stack_duplicates():
    view = view_for()
    for _ in range(3):
        view.payload.handled = True
        view._collapse_to_handled()
        view.payload.handled = False
        view._restore_actions()
    shown = labels(view)
    assert len(shown) == len(set(shown)), f"duplicated controls: {shown}"


def test_held_post_still_has_actions_and_says_why():
    from reddit_mod_from_discord.discord_ui.report_view import build_report_embed
    for category in ("automod_filtered", "reddit"):
        view = view_for(removed=True, removed_by_category=category)
        status = str(build_report_embed(view.payload).to_dict()["fields"])
        assert "needs review" in status and "removed" not in status
        assert "Approve" in labels(view)


def test_one_request_for_a_person_makes_a_card():
    from types import SimpleNamespace
    from reddit_mod_from_discord.bot import RedditModBot

    bot = object.__new__(RedditModBot)
    settings = SimpleNamespace(post_report_threshold=3, comment_report_threshold=5)
    asked = ["Needs a person: personal attack. Calls another player names. x1"]
    for kind in ("submission", "comment"):
        assert bot._passes_threshold(payload(kind=kind, num_reports=1, mod_reports=asked), settings)
        assert not bot._passes_threshold(payload(kind=kind, num_reports=1, mod_reports=["Spam x1"]), settings)
        assert not bot._passes_threshold(payload(kind=kind, num_reports=1, user_reports=asked), settings)


def test_buttons_close_only_after_matching_decision_and_refresh():
    import time
    from unittest.mock import AsyncMock, Mock

    async def run(decision, state, failed=False):
        view = ReportView(payload(), store=None, reddit=None, allowed_role_ids=set())
        view.reddit = AsyncMock()
        view.reddit.refresh_state.return_value = {"reports_ignored": True, "removed": False, "approved": False, **state}
        view._apply_message_update = AsyncMock()
        view._log_action_timing = Mock()
        view._notify_failure = AsyncMock()
        action = AsyncMock(side_effect=RuntimeError() if failed else None)
        await view._finish_button_action(
            Mock(), Mock(), "test", action, decision=decision, total_start=time.monotonic()
        )
        return "Mark Unhandled" in labels(view) and view.payload.handled

    assert asyncio.run(run("approve", dict(approved=True)))
    assert asyncio.run(run("remove", dict(removed=True)))
    for category in ("automod_filtered", "reddit"):
        assert not asyncio.run(run("remove", dict(removed=True, removed_by_category=category)))
    assert not asyncio.run(run("approve", dict(removed=True)))
    assert not asyncio.run(run(None, dict(locked=True, approved=True)))
    assert not asyncio.run(run("approve", dict(approved=True), failed=True))


def test_poll_preserves_holds_and_retries_failed_edits():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from reddit_mod_from_discord.bot import RedditModBot

    async def run(category, saved=True, reopened=None, count=0, skip=False):
        bot = object.__new__(RedditModBot)
        bot.store = AsyncMock()
        bot.store.list_unhandled_alerts.return_value = [("t3_abc", 123, 456)]
        bot.store.get_view.return_value = SimpleNamespace(payload=dict(reopened_at=reopened))
        bot.store.list_modlog_entries.return_value = [
            "2026-08-20 13:30 UTC - u/AutoModerator: removelink [modlog] (threshold)"
        ]
        bot._edit_alert_message = AsyncMock(return_value=saved)
        runtime = SimpleNamespace(reddit=AsyncMock(), setup_id="example", refresh_cursor=0)
        runtime.reddit.refresh_state.return_value = dict(
            removed=True, removed_by_category=category, num_reports=count
        )
        await bot._refresh_unhandled_alerts(
            None, runtime, skip_fullnames={"t3_abc"} if skip else set()
        )
        if not skip:
            assert bot.store.list_modlog_entries.await_args.kwargs["after"] == reopened
            assert bot._edit_alert_message.await_args.kwargs["refreshed_state"]["removed_by_category"] == category
        return bot.store.mark_handled.await_count

    assert asyncio.run(run("moderator")) == 1
    for category in ("automod_filtered", "reddit", None, "unknown"):
        assert not asyncio.run(run(category))
    for options in [dict(saved=False), dict(reopened=1), dict(count=1), dict(skip=True)]:
        assert not asyncio.run(run("moderator", **options))


def test_failed_discord_edit_does_not_mark_the_report_handled():
    from unittest.mock import Mock, AsyncMock
    from types import SimpleNamespace

    async def run():
        store = AsyncMock()
        view = ReportView(payload(handled=True), store=store, reddit=None, allowed_role_ids=set())
        msg = AsyncMock()
        msg.edit.side_effect = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "busy")
        view._fetch_message_for_ref = AsyncMock(return_value=msg)
        await view._apply_message_update(Mock(), SimpleNamespace(message_id=1, guild_id=2))
        store.mark_handled.assert_not_awaited()
        store.save_view.assert_not_awaited()

    asyncio.run(run())


def test_new_report_keeps_controls_until_a_new_decision(tmp_path, monkeypatch):
    """Exercise the cache, refresh, render and store together with fake transports."""
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock, AsyncMock

    from reddit_mod_from_discord.bot import RedditModBot
    from reddit_mod_from_discord.models import ReportedItem
    from reddit_mod_from_discord.store import BotStore, ViewRecord
    from reddit_mod_from_discord.discord_ui import reddit_card
    from pathlib import Path

    fonts = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "clarity-city"
    for key, path in reddit_card._FONT_PATHS.items():
        monkeypatch.setitem(reddit_card._FONT_PATHS, key, str(fonts / Path(path).name))

    async def run():
        bot = object.__new__(RedditModBot)
        bot.settings = SimpleNamespace(demo_mode=False)
        bot.store = BotStore(str(tmp_path / "example.sqlite3"))
        await bot.store.connect()
        try:
            runtime = SimpleNamespace(
                setup_id="example", refresh_cursor=0, allowed_role_ids=set(), reddit=AsyncMock(),
                settings=SimpleNamespace(modlog_fetch_limit=50, modlog_max_age_days=7),
            )
            runtime.reddit.refresh_state.return_value = dict(
                removed=True, removed_by_category="automod_filtered", num_reports=5, locked=True
            )
            message = AsyncMock(guild=SimpleNamespace(id=1))
            channel = Mock(spec=discord.TextChannel)
            channel.fetch_message = AsyncMock(return_value=message)
            guild = Mock()
            guild.get_channel.return_value = channel
            p = payload(setup_id=runtime.setup_id)
            item = ReportedItem(**{key: getattr(p, key) for key in ReportedItem.__dataclass_fields__})
            await bot.store.should_alert(item, runtime.setup_id, 1)
            await bot.store.set_discord_message(p.fullname, runtime.setup_id, 2, 3)
            await bot.store.save_view(ViewRecord(3, 2, 1, p.to_dict(), time.time()))
            old = "2026-08-20 13:30 UTC - u/TestSubject1: approvelink [modlog] (unspam)"
            new = "2026-08-20 13:32 UTC - u/TestSubject2: approvelink [modlog] (unspam)"
            await bot.store.save_modlog_entries(runtime.setup_id, [(p.fullname, time.time()-60, old)])

            async def refresh():
                await bot._refresh_unhandled_alerts(guild, runtime, skip_fullnames=set())
                return await bot.store.get_alert_message(p.fullname, runtime.setup_id)

            assert await refresh() == (2, 3, False)
            record = await bot.store.get_view(3)
            assert old in record.payload["action_log"]
            assert record.payload["removed_by_category"] == "automod_filtered"
            assert not record.payload["handled"]
            assert "Approve" in labels(message.edit.await_args.kwargs["view"])
            await bot.store.save_modlog_entries(runtime.setup_id, [(p.fullname, time.time(), new)])
            guild.get_channel.return_value = None
            guild.fetch_channel = AsyncMock(side_effect=discord.HTTPException(
                SimpleNamespace(status=503, reason="Unavailable"), "busy"
            ))
            assert await refresh() == (2, 3, False)
            assert await bot.store.get_view(3) is not None
            guild.get_channel.return_value = channel
            assert await refresh() == (2, 3, True)
            record = await bot.store.get_view(3)
            assert record.payload["handled"] and record.payload["approved"]
            assert not record.payload["removed_by_category"]
            assert "Mark Unhandled" in labels(message.edit.await_args.kwargs["view"])
            runtime.reddit.refresh_state.assert_awaited_once()
        finally:
            await bot.store.close()

    asyncio.run(run())
