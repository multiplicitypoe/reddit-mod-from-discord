import asyncio
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.bot import RedditModBot  # noqa: E402


def setup(sub, minutes_ago, interval=2):
    return SimpleNamespace(poll_task=object(), checked_at=time.monotonic() - minutes_ago * 60,
                           settings=SimpleNamespace(poll_interval_minutes=interval, reddit_subreddit=sub))


def test_one_dm_when_checks_stop_and_one_when_they_recover():
    bot = RedditModBot.__new__(RedditModBot)
    bot._dm = AsyncMock()
    slow = setup("lighthousekeepers", 20, interval=15)
    bot._runtimes = {"a": setup("sentientteapots", 13), "b": setup("haunteddoorknobs", 13), "c": slow}
    stopped = set()

    async def go():
        for _ in range(3):
            await bot._report_stopped_checks(1, stopped)
        bot._dm.assert_awaited_once_with(1, "Report checks for r/haunteddoorknobs and r/sentientteapots have been "
                                            "failing for 13 minutes, so no new cards are being posted.")
        bot._runtimes["a"].checked_at = time.monotonic()
        await bot._report_stopped_checks(1, stopped)
        await bot._report_stopped_checks(1, stopped)
        assert bot._dm.await_args_list[1:] == [((1, "Report checks for r/sentientteapots are working again."),)]
    asyncio.run(go())


def test_a_dm_that_fails_is_tried_again():
    bot = RedditModBot.__new__(RedditModBot)
    bot._dm = AsyncMock(side_effect=[RuntimeError("Discord is down"), None])
    bot._runtimes = {"a": setup("sentientteapots", 13)}
    stopped = set()

    async def go():
        with pytest.raises(RuntimeError):
            await bot._report_stopped_checks(1, stopped)
        await bot._report_stopped_checks(1, stopped)
    asyncio.run(go())
    assert bot._dm.await_count == 2 and stopped == {"a"}
