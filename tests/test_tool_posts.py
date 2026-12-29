import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reddit_mod_from_discord.discord_ui import automatic, tool_posts


@pytest.mark.parametrize("title,flair,expected", [
    ("Bow Namer 2000", "Tool", True),
    ("I made a free tool that names your bow", "Discussion", True),
    ("[Tool] Bow Namer", "", True),
    ("We've built an overlay for bow names", "Fan-Made", True),
    ("I made this bow and I'm proud", "Crafting Showcase", False),
    ("Is there a tool that names bows?", "Question", False),
])
def test_finds_tool_posts_under_any_flair(title, flair, expected):
    row = dict(title=title, flair=flair, created=1000)
    assert tool_posts.candidate(row, 1000 + 3600) is expected


def test_gives_the_author_time_to_explain():
    row = dict(title="Bow Namer", flair="Tool", created=1000)
    assert not tool_posts.candidate(row, 1000 + 1200)
    assert not tool_posts.candidate(row, 1000 + 86400)


def read(monkeypatch, *plans):
    plans = [dict(dict(why="It only lists features.", shares_own_tool=True, names_similar=False, says_difference=False), **p) for p in plans]
    request = AsyncMock(side_effect=[dict(choices=[dict(finish_reason="stop", message=dict(content=json.dumps(p)))]) for p in plans])
    monkeypatch.setattr(tool_posts, "request", request)
    return asyncio.run(tool_posts.lacks_comparison(None, "Bow Namer", "It names bows.", []))


def test_two_reads_have_to_agree(monkeypatch):
    assert read(monkeypatch, {}, {}) == "It only lists features."
    assert read(monkeypatch, {}, dict(names_similar=True, says_difference=True)) is None
    assert read(monkeypatch, dict(shares_own_tool=False)) is None


@pytest.mark.parametrize("changes,removed", [
    ({}, True), (dict(score=40), False), (dict(approved=True), False), (dict(removed=True), False), (dict(body=""), False),
])
def test_removes_only_what_nobody_decided(monkeypatch, changes, removed):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    monkeypatch.setattr(tool_posts, "lacks_comparison", AsyncMock(return_value="It only lists features."))
    monkeypatch.setattr(tool_posts, "reserve_review", AsyncMock(return_value=True))
    monkeypatch.setattr(automatic, "handle", handle := AsyncMock(return_value=True))
    raw = dict(dict(body="It names bows.", score=0, approved=False, removed=False), **changes)
    item = Obj(fullname="t3_bow", kind="submission", subreddit="PathOfExile2", author="Quiver", permalink="", link_url=None, media_url=None,
               thumbnail_url=None, title="Bow Namer", snippet=raw["body"], score=raw["score"], num_reports=0, created_utc=0, num_comments=3,
               locked=False, reports_ignored=False, removed=raw["removed"], removed_by_category=None, approved=raw["approved"],
               user_reports=[], mod_reports=[])
    reddit = Obj(recent_posts=AsyncMock(return_value=[dict(id="t3_bow", title="Bow Namer", flair="Tool", created=time.time() - 3600)]),
                 review_state=AsyncMock(return_value=raw), review_item=lambda raw: item, author_comments=AsyncMock(return_value=[]))
    seen = set()
    for _ in range(2):  # the second round leaves it alone
        asyncio.run(tool_posts.check(Obj(setup_id="pathofexile2", reddit=reddit), None, seen, actor=7))
    assert handle.await_count == removed
    if removed:
        assert automatic.action(handle.await_args.args[0]) == "11"
