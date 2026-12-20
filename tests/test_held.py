import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import discord
from reddit_mod_from_discord.discord_ui.held import candidates, digest, held_command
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
                                      reddit=SimpleNamespace(refresh_state=AsyncMock(side_effect=[
                                          {"approved": True}, {"removed_by_category": "automod_filtered"}])))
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
