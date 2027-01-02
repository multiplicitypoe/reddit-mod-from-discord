import asyncio
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord import undecided  # noqa: E402
from reddit_mod_from_discord.bot import RedditModBot  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400


def entry(n, at, who, what="removecomment", why="[modlog] (Possible flaming)"):
    return f"t1_{n}", at, f"2027-01-01 00:00 UTC - u/{who}: {what} {why}"


def day(name, start, count, approved):
    rows = []
    for n in range(count):
        at = start + n * 600
        rows.append(entry(f"{name}{n}", at, "AutoModerator"))
        if n < approved:
            rows.append(entry(f"{name}{n}", at + 300, "a-review-app", "approvecomment", "[modlog] (unspam)"))
    return rows


GOOD = day("good", NOW - 4 * DAY, 30, 29)


def found(rows):
    return undecided.stuck(undecided.holds(rows), NOW)


def test_tells_when_decisions_stop_after_days_that_went_well():
    problem = found(GOOD + day("bad", NOW - 12 * 3600, 30, 0))
    assert (problem.hidden, problem.latest) == (20, 20)


def test_still_tells_after_several_broken_days():
    assert found(GOOD + day("older", NOW - 3 * DAY, 60, 0) + day("bad", NOW - 12 * 3600, 30, 0))


def test_quiet_while_decisions_arrive():
    assert not found(GOOD + day("now", NOW - 12 * 3600, 30, 28))


def test_a_known_problem_needs_a_real_recovery():
    some = undecided.holds(GOOD + day("bad", NOW - 12 * 3600, 30, 21))
    assert not undecided.stuck(some, NOW)
    assert undecided.stuck(some, NOW, known=True)


def test_quiet_when_nothing_decided_them_before_either():
    assert not found(day("never", NOW - 4 * DAY, 30, 0) + day("bad", NOW - 12 * 3600, 30, 0))


def test_recent_holds_and_shadowbanned_accounts_do_not_count():
    fresh = day("fresh", NOW - 1200, 2, 0)
    hidden = [entry(f"gone{n}", NOW - 7200, "AutoModerator", why="[modlog] (someone is shadowbanned)") for n in range(30)]
    assert not found(GOOD + fresh + hidden)


def test_one_dm_when_it_breaks_and_one_when_it_works_again():
    bot = RedditModBot.__new__(RedditModBot)
    bot._dm = AsyncMock()
    bot._runtimes = {"a": SimpleNamespace(settings=SimpleNamespace(reddit_subreddit="haunteddoorknobs"))}
    shift = time.time() - NOW
    rows = {"t1_": GOOD + day("bad", NOW - 12 * 3600, 30, 0), "t3_": []}
    bot.store = SimpleNamespace(actions_since=AsyncMock(
        side_effect=lambda setup, kind, since: [(name, at + shift, line) for name, at, line in rows[kind]]))
    stuck = set()

    async def go():
        for _ in range(2):
            await bot._report_undecided(1, stuck, set())
        rows["t1_"] = GOOD + day("bad", NOW - 12 * 3600, 30, 30)
        for _ in range(2):
            await bot._report_undecided(1, stuck, set())
    asyncio.run(go())
    texts = [call.args[1] for call in bot._dm.await_args_list]
    assert len(texts) == 2
    assert texts[0].startswith("Held comments on r/haunteddoorknobs have stopped getting decisions. 20 of the last 20 are still hidden")
    assert texts[1] == "Held comments on r/haunteddoorknobs are getting decisions again."
