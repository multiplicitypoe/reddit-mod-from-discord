"""Repeated feedback can suggest a preview. It cannot start one."""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import discord
from reddit_mod_from_discord.discord_ui.topics import check_topics, suggestion, SIX_HOURS
from reddit_mod_from_discord.store import BotStore

NOW = 1800000000
DATA = dict(at=NOW, topic="Lag when opening doors", ids=["t3_abc", "t3_def", "t3_ghi"])


def test_only_links_reddit_posts_and_never_mentions_anyone():
    for bad in [None, {}, [], dict(DATA, topic="@everyone"), dict(DATA, topic='a\nlink'),
                dict(DATA, ids=["t3_abc"] * 3), dict(DATA, ids=DATA["ids"][:2]),
                dict(DATA, at=NOW + 1), dict(DATA, at=NOW - SIX_HOURS),
                dict(DATA, ids=DATA["ids"]+["https://example.invalid"])]:
        assert suggestion(bad, "examplesub", NOW) is None
    assert suggestion(DATA, "a/b", NOW) is None


def test_one_silent_suggestion_per_setup_even_after_restart(tmp_path):
    async def exercise():
        channel = SimpleNamespace(send=AsyncMock())
        service = SimpleNamespace(feedback_topics=AsyncMock(return_value=DATA))
        runtime = SimpleNamespace(topic_window=-1, setup_id="test", reddit=service,
                                  settings=SimpleNamespace(reddit_subreddit="examplesub"))
        store = BotStore(str(tmp_path / "local.db"))
        await store.connect()
        try:
            await check_topics(runtime, channel, store, NOW)
            await check_topics(runtime, channel, store, NOW + 120)
            service.feedback_topics.assert_awaited_once()
            channel.send.assert_awaited_once()
            args, kwargs = channel.send.await_args
            assert args[0].count("https://www.reddit.com/r/examplesub/comments/") == 3
            assert "/condense" in args[0]
            assert kwargs["silent"] and kwargs["suppress_embeds"]
            assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
            await store.close()
            await store.connect()
            runtime.topic_window = -1
            await check_topics(runtime, channel, store, NOW + 240)
            channel.send.assert_awaited_once()
            assert await store.claim_topic_suggestion("second", NOW)
            assert await store.claim_topic_suggestion("test", NOW + 86400)
        finally:
            await store.close()
    asyncio.run(exercise())
