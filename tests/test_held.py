import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import discord
from reddit_mod_from_discord.discord_ui.held import candidates, digest, held_command, pending_holds
from reddit_mod_from_discord.store import BotStore

NOW = 1800000000


def row(name="t3_ab", who="AutoModerator", action="removelink", why="[Blocklist] Example @everyone"):
    return name, NOW - 1200, f"2026-01-01 00:00 UTC - u/{who}: {action} [modlog] ({why})"


def test_decision_history():
    assert not candidates([row(), row(who="sample_mod", action="approvelink")])
    assert not candidates([row(), row(who="sample_mod")])
    assert not candidates([row(why="[User] is shadowbanned"), row(why="Short question"), row("t3_/a")])
    assert len(candidates([row(), row(), row("t3_x", "reddit", why="Crowd Control")])) == 2


def test_digest_only_shows_current_holds_from_this_setup():
    async def check():
        store = BotStore(":memory:")
        await store.connect()
        try:
            await store.save_modlog_entries("a", [row(), row("t1_a"), row("t3_zzz")])
            await store.save_modlog_entries("b", [row("t3_other")])
            runtime = SimpleNamespace(setup_id="a", settings=SimpleNamespace(reddit_subreddit="examplesub"),
                                      reddit=SimpleNamespace(refresh_state=AsyncMock(side_effect=lambda key: (
                                          {"approved": True} if key == "t3_zzz" else {"removed_by_category": "automod_filtered"}))))
            result = await digest(runtime, store, NOW)
            assert "redd.it/ab" in result and result.count("redd.it") == 1
            assert "@" not in result and "Example" not in result and "AutoModerator" not in result
        finally:
            await store.close()
    asyncio.run(check())


def test_permissions_and_private_result():
    async def check():
        runtime = SimpleNamespace(setup_id="a", settings=SimpleNamespace(discord_mod_channel_id=11, reddit_subreddit="examplesub"),
                                  allowed_role_ids={12})
        bot = SimpleNamespace(_get_runtimes_for_guild=lambda _: [runtime],
                              store=SimpleNamespace(recent_post_actions=AsyncMock(return_value=[])))
        user = Mock(spec=discord.Member, roles=[SimpleNamespace(id=12)])
        interaction = SimpleNamespace(guild_id=8, channel_id=9, user=user, response=AsyncMock(), followup=AsyncMock())
        cmd = held_command(bot)
        await cmd.callback(interaction)
        interaction.channel_id = 11
        user.roles = []
        await cmd.callback(interaction)
        bot.store.recent_post_actions.assert_not_awaited()
        user.roles = [SimpleNamespace(id=12)]
        await cmd.callback(interaction)
        assert interaction.response.defer.await_args.kwargs["ephemeral"]
        assert interaction.followup.send.await_args.kwargs["ephemeral"]
    asyncio.run(check())


def test_native_removal_is_not_a_hold_without_a_queue_match():
    async def check():
        store = AsyncMock()
        store.recent_post_actions.return_value = [
            row("t3_hidden", "reddit", why="Reputation Filter"),
            row("t3_current", "reddit", why="Crowd Control")]
        store.get_alert_message.return_value = (11, 12, False)
        service = AsyncMock()
        service.review_attention.return_value = dict(held=[{"id":"t3_current"}],full=True)
        service.review_state.return_value = dict(removed_by_category="reddit",title="Where to start?")
        runtime = SimpleNamespace(setup_id="a",guild_id=8,reddit=service,
                  settings=SimpleNamespace(discord_mod_channel_id=11,reddit_subreddit="examplesub"))
        text = await digest(runtime,store,NOW)
        service.review_state.assert_awaited_once_with("t3_current")
        assert "Crowd Control" in text and "discord.com/channels/8/11/12" in text
        assert "hidden" not in text and "limited" in text
        service.review_attention.side_effect = TimeoutError()
        assert "No holds confirmed" in await digest(runtime,store,NOW)
    asyncio.run(check())


def test_live_queue_and_recent_log_agree_on_what_to_check():
    rows = [row("t3_old"), row("t3_native", "reddit", why="Crowd Control")]
    page = dict(held=[], full=False)
    assert pending_holds(rows, page, NOW) == ({}, set(), True)
    for partial in (None, {}, dict(held=[], full=True), dict(held=[{}], full=False)):
        possible, live, complete = pending_holds(rows, partial, NOW)
        assert list(possible) == ["t3_old"]
        assert not live and not complete
    held = [dict(id="t3_native", created=NOW-4000, busy=True)]
    possible, live, complete = pending_holds(rows, dict(held=held, full=False), NOW)
    assert possible == {"t3_native": (NOW-1200, "Reddit filter", True)}
    assert live == {"t3_native"} and complete


def test_old_live_holds_show_privately_without_flooding_the_channel():
    from reddit_mod_from_discord.discord_ui.review import review_alerts

    async def check():
        store = AsyncMock()
        store.recent_post_actions.return_value = [row("t3_closed")]
        store.get_alert_message.return_value = (11, 12, True)
        service = AsyncMock()
        service.review_attention.return_value = dict(entries=[], full=False, held=[
            dict(id="t3_first", created=NOW-100000),
            dict(id="t3_older", created=NOW-200000),
        ])
        service.review_state.return_value = dict(removed_by_category="automod_filtered", title="Build guide")
        runtime = SimpleNamespace(setup_id="a", guild_id=8, reddit=service,
                  settings=SimpleNamespace(discord_mod_channel_id=11, reddit_subreddit="examplesub"))
        assert not await review_alerts(runtime, store, NOW)
        service.review_state.assert_not_awaited()
        text = await digest(runtime, store, NOW)
        assert text.index("redd.it/older") < text.index("redd.it/first")
        assert "closed" not in text and "handled here, still held" in text
        assert "discord.com" not in text and "Checked 2 of 2" in text
    asyncio.run(check())
