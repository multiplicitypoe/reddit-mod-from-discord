import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from reddit_mod_from_discord.discord_ui.review import _inputs, update_review
from reddit_mod_from_discord.store import BotStore

NOW = 1800000000
HELD = dict(approved=False, author="example_author", removed_by_category="automod_filtered")
VISIBLE = dict(approved=True, author="example_author")
PAGE = dict(entries=[], held=[dict(id="t3_ab", created=NOW - 900, busy=True)])


def runtime(name, page, state):
    return SimpleNamespace(setup_id=name, settings=SimpleNamespace(reddit_subreddit=name),
                           reddit=SimpleNamespace(review_state=AsyncMock(return_value=state),
                                                  review_attention=AsyncMock(return_value=page)))


def test_queue_and_signals_ignore_bad_input_and_expire():
    page = dict(held=PAGE["held"] + [dict(id="t3_x", created=NOW - 89), dict(id="t3_@everyone", created=1)],
                entries=[dict(member=m, score=(NOW - seconds) * 1000) for m, seconds in [
                    ("removed:t3_b", 0), ("game:t3_c", -1), ("replies:t3_d", 21600),
                    ("foo:t3_z", 12), ("removed:t3_/z", 9)]])
    assert set(_inputs([], page, NOW)) == {"t3_ab", "t3_b"}
    rows = [("t3_ab", NOW - 30, "now UTC - u/AutoModerator: removelink [modlog] ([Warning] Received reports)")]
    assert not _inputs(rows, PAGE, NOW)


def test_two_setups_share_one_silent_message_across_restart(tmp_path):
    async def check():
        db = str(tmp_path / "cards.db")
        store = BotStore(db)
        await store.connect()
        channel = Mock(id=3, send=AsyncMock(return_value=Mock(id=42)))
        edit = channel.get_partial_message.return_value.edit = AsyncMock()
        a = runtime("examplesub", PAGE, HELD)
        b = runtime("anotherexample", dict(entries=[dict(member="replies:t3_xy", score=NOW*1000)]), VISIBLE)
        try:
            await update_review(channel, [a,b], store, NOW)
            sent = channel.send.await_args.kwargs
            assert sent["silent"] and not sent["allowed_mentions"].everyone
            text = sent["embed"].description
            assert "redd.it/ab" in text and "Check replies" in text and "Busy" in text
            assert "example_author" not in text
            await store.close()
            store = BotStore(db)
            await store.connect()
            await update_review(channel, [a,b], store, NOW+61)
            edit.assert_not_awaited()
            a.reddit.review_state.return_value = VISIBLE
            await update_review(channel, [a,b], store, NOW+21601)
            channel.get_partial_message.assert_called_with(42)
            assert "No outstanding" in edit.await_args.kwargs["embed"].description
            channel.send.assert_awaited_once()
        finally:
            await store.close()
    asyncio.run(check())


def test_unresolved_log_hold_survives_expiry_and_read_failure():
    async def check():
        store = BotStore(":memory:")
        await store.connect()
        channel = Mock(id=3, send=AsyncMock(return_value=Mock(id=42)))
        edit = channel.get_partial_message.return_value.edit = AsyncMock()
        a = runtime("examplesub", {}, HELD)
        try:
            await update_review(channel, [a], store, NOW)
            channel.send.assert_not_awaited()
            await store.save_modlog_entries("examplesub", [
                ("t3_ab", NOW-1000, "now UTC - u/AutoModerator: removelink [modlog] ([User] Example)")])
            await update_review(channel, [a], store, NOW)
            assert "redd.it/ab" in channel.send.await_args.kwargs["embed"].description
            a.reddit.review_state.side_effect = RuntimeError()
            await update_review(channel, [a], store, NOW+86400)
            assert "redd.it/ab" in edit.await_args.kwargs["embed"].description
            assert "awaiting" in edit.await_args.kwargs["embed"].description
            a.reddit.review_state.side_effect = None
            a.reddit.review_state.return_value = dict(HELD, author="[deleted]")
            await update_review(channel, [a], store, NOW+86500)
            assert "redd.it" not in edit.await_args.kwargs["embed"].description
        finally:
            await store.close()
    asyncio.run(check())


def test_old_backlog_separate_and_repeat_links_grouped():
    async def check():
        store = BotStore(":memory:")
        await store.connect()
        channel = Mock(id=3, send=AsyncMock(return_value=Mock(id=42)))
        page = dict(held=[dict(id="t3_x", created=NOW-91000),
                          dict(id="t3_a", created=NOW-3600), dict(id="t3_b", created=NOW-3000)])
        a = runtime("examplesub", page, dict(HELD, title="An example post with a long enough title"))
        try:
            await update_review(channel, [a], store, NOW)
            text = channel.send.await_args.kwargs["embed"].description
            assert "same title" in text and "1 older" in text
            assert "redd.it/b" in text and "redd.it/a" in text and "redd.it/x" not in text
            assert a.reddit.review_state.await_count == 2
        finally:
            await store.close()
    asyncio.run(check())
