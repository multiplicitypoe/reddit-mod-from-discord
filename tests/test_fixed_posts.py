import asyncio
import os
import sys
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import fixed_posts  # noqa: E402
from reddit_mod_from_discord.store import BotStore  # noqa: E402

LINE = "2026-12-30 05:00 UTC - u/%s: %slink [modlog]"
LINK = '{"permalink": "/r/PathOfExile2/comments/bow/my_bow_tool/n0tice/"}'


def visit(tmp_path, monkeypatch, *, edit="Unlike Bowhub, mine also strings the bow.", verdict=True, log=("pathofexile-modqueue", "remove"),
          state=None, why=None, up=()):
    """Two visits: one right after the removal and one after `edit`. Returns the calls made on Reddit."""
    async def go():
        store = BotStore(str(tmp_path / "bot.sqlite3"))
        await store.connect()
        entry = await store.log_action(setup="pathofexile2", op="remove", target="t3_bow", moderator=None, why=why or dict(by="bot", rule="11"), sent={})
        await store.finish_action(entry, "ok")
        entry = await store.log_action(setup="pathofexile2", op="reply", target="t3_bow", moderator=None, why=dict(by="bot", rule="11"), sent={})
        await store.finish_action(entry, LINK)
        monkeypatch.setattr(store, "list_modlog_entries", AsyncMock(return_value=[LINE % log]))
        raw = dict(author="archer", title="I made a bow tool", body="It names your bow.", removed_by_category="moderator", **(state or {}))
        reddit = Obj(review_state=AsyncMock(side_effect=lambda _: dict(raw)), author_comments=AsyncMock(return_value=[]),
                     recent_posts=AsyncMock(return_value=[dict(title=t) for t in up]), approve_item=AsyncMock(), remove_item=AsyncMock())
        runtime = Obj(setup_id="pathofexile2", reddit=reddit, settings=Obj(reddit_subreddit="PathOfExile2"))
        for _ in range(3):
            await fixed_posts.check(runtime, store, actor=7)
            fixed_posts._looked.clear()
            raw["body"] = edit or raw["body"]
        await store.close()
        return reddit
    monkeypatch.setenv("MAIL_ADVICE_KEY", "k")
    fixed = AsyncMock(return_value=verdict)
    monkeypatch.setattr(fixed_posts, "fixed", fixed)
    monkeypatch.setattr(fixed_posts, "reserve_review", AsyncMock(return_value=True))
    monkeypatch.setattr(fixed_posts.asyncio, "sleep", AsyncMock())
    fixed_posts._looked.clear()
    return asyncio.run(go()), fixed


@pytest.mark.parametrize("why", [dict(by="bot", rule="11"), dict(by="moderator", button="reasons:1:2:notice-11")])
def test_a_fixed_post_goes_back_up_without_its_notice(tmp_path, monkeypatch, why):
    reddit, _ = visit(tmp_path, monkeypatch, why=why)
    reddit.approve_item.assert_awaited_once_with("t3_bow")
    reddit.remove_item.assert_awaited_once_with("t1_n0tice", spam=False)


@pytest.mark.parametrize("changes,asked", [
    (dict(edit=None), 0),  # nothing changed, so the removal stands however the readers see it
    (dict(verdict=False), 1),  # and the same text isn't read twice
    (dict(log=("SomeMod", "remove")), 0),
    (dict(log=("Anti-Evil Operations", "remove")), 0),
    (dict(why=dict(by="bot", rule="3b")), 0),
    (dict(up=["I made a bow tool"]), 1),  # posted again meanwhile
])
def test_everything_else_stays_down(tmp_path, monkeypatch, changes, asked):
    reddit, fixed = visit(tmp_path, monkeypatch, **changes)
    reddit.approve_item.assert_not_awaited()
    assert fixed.await_count == asked


@pytest.mark.parametrize("lacks,plans,done", [
    (None, [("approve", 80), ("approve", 97)], True),
    (None, [("approve", 97), ("approve", 80)], False),
    (None, [("remove", 90), ("approve", 97)], False),
    ("It names no other bow tool.", [("approve", 97), ("approve", 97)], False),
])
def test_every_reader_has_to_find_it_fixed(monkeypatch, lacks, plans, done):
    monkeypatch.setattr(fixed_posts.tool_posts, "lacks_comparison", AsyncMock(return_value=lacks))
    monkeypatch.setattr(fixed_posts, "current_rules", AsyncMock(return_value=dict(removal_reasons=[])))
    monkeypatch.setattr(fixed_posts.last_look, "judge", AsyncMock(side_effect=[dict(click=c, confidence=n) for c, n in plans]))
    runtime = Obj(reddit=None, settings=Obj(reddit_subreddit="PathOfExile2"))
    assert asyncio.run(fixed_posts.fixed("k", runtime, dict(title="My bow tool", body=""), [])) is done


def test_an_old_removal_is_left_alone(tmp_path):
    async def go():
        store = BotStore(str(tmp_path / "bot.sqlite3"))
        await store.connect()
        entry = await store.log_action(setup="pathofexile2", op="remove", target="t3_bow", moderator=None, why=dict(rule="11"), sent={})
        await store.finish_action(entry, "ok")
        found = await store.explained_removals("pathofexile2", time.time() + 5), await store.explained_removals("pathofexile2", 0)
        await store.close()
        return found
    late, found = asyncio.run(go())
    assert late == [] and [row[:2] for row in found] == [("t3_bow", None)] and abs(found[0][2] - time.time()) < 60


def test_looks_less_often_as_time_passes():
    looks, age = 0, 0
    while age < fixed_posts.WATCH_S:
        looks += 1
        age += fixed_posts.wait(age)
    assert fixed_posts.wait(60) == 600 and looks < 45


def test_an_edit_is_read_right_away_even_before_the_first_look(tmp_path, monkeypatch):
    async def go():
        store = BotStore(str(tmp_path / "bot.sqlite3"))
        await store.connect()
        entry = await store.log_action(setup="pathofexile2", op="remove", target="t3_bow", moderator=None, why=dict(rule="11"), sent={})
        await store.finish_action(entry, "ok")
        monkeypatch.setattr(store, "list_modlog_entries", AsyncMock(return_value=[]))
        reddit = Obj(review_state=AsyncMock(return_value=dict(author="archer", title="My bow tool", body="New.", removed_by_category="moderator")),
                     author_comments=AsyncMock(return_value=[]), recent_posts=AsyncMock(return_value=[]), approve_item=AsyncMock(), remove_item=AsyncMock())
        runtime = Obj(setup_id="pathofexile2", reddit=reddit, settings=Obj(reddit_subreddit="PathOfExile2"))
        other = await fixed_posts.check(runtime, store, actor=7, only={"t3_quiver"}, edited=True)
        done = await fixed_posts.check(runtime, store, actor=7, only={"t3_bow"}, edited=True)
        await store.close()
        return other, done, reddit
    monkeypatch.setenv("MAIL_ADVICE_KEY", "k")
    monkeypatch.setattr(fixed_posts, "fixed", AsyncMock(return_value=True))
    monkeypatch.setattr(fixed_posts, "reserve_review", AsyncMock(return_value=True))
    monkeypatch.setattr(fixed_posts.asyncio, "sleep", AsyncMock())
    other, done, reddit = asyncio.run(go())
    assert (other, done) == (set(), {"t3_bow"})
    reddit.approve_item.assert_awaited_once_with("t3_bow")


def test_the_notice_says_that_an_edit_is_enough():
    from reddit_mod_from_discord.discord_ui.report_view import notice_reason
    from reddit_mod_from_discord.removal_reasons import RemovalReason
    p = Obj(kind="submission", subreddit="PathOfExile2", advice=None)
    assert "edit this post" in notice_reason(p, None, None, RemovalReason("11", "11) Tools", "Name similar bows.", True, False)).text
    assert "edit this post" not in notice_reason(p, None, None, RemovalReason("4", "4) Content", "Feature a bow.", True, False)).text
