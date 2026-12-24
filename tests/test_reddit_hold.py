import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import mail_read, reddit_hold  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_plan import Plan  # noqa: E402

LOG = ["2026-12-24 02:47 UTC - u/reddit: removelink [modlog] (Crowd Control)"]
POST = dict(name="t3_pie2", author="baker", title="My pie has opinions", body="It says hi.", removed=True, removed_by_category="reddit")


def setup(monkeypatch, state, verdict=None, others=None, log=LOG):
    states = {"t3_pie2": state, **(others or {})}
    reddit = SimpleNamespace(review_state=AsyncMock(side_effect=lambda ref: states[ref]), approve_item=AsyncMock())
    runtime = SimpleNamespace(setup_id="pathofexile2", reddit=reddit, settings=SimpleNamespace(reddit_subreddit="PathOfExile2"))
    store = SimpleNamespace(list_modlog_entries=AsyncMock(return_value=log))
    monkeypatch.setenv("MAIL_ADVICE_KEY", "x")
    monkeypatch.setattr(reddit_hold, "current_rules", AsyncMock(return_value=dict(public={}, removal_reasons=[])))
    monkeypatch.setattr(reddit_hold, "with_original_media", AsyncMock(side_effect=lambda raw, setups: raw))
    monkeypatch.setattr(reddit_hold.post_decision, "decide", AsyncMock(return_value=verdict))
    thread = dict(member="baker", canReply=True, subject="Held?", community="pathofexile2", context=[], sources=[],
                  visibilitySample=[dict(id=x, path="/") for x in (others or {})],
                  messages=[dict(mod=False, date="", text="Why? https://www.reddit.com/r/PathOfExile2/comments/pie2/my_pie/")])
    return runtime, store, thread


def test_a_fine_post_goes_back_up(monkeypatch):
    runtime, store, thread = setup(monkeypatch, POST, dict(recommendation="approve", rule=None, why="A pie."))
    plan = asyncio.run(reddit_hold.answer(runtime, store, thread, live=True))
    runtime.reddit.approve_item.assert_awaited_once_with("t3_pie2")
    assert "up now" in plan.draft and plan.close


def test_a_preview_never_approves(monkeypatch):
    runtime, store, thread = setup(monkeypatch, POST, dict(recommendation="approve", rule=None, why="A pie."))
    plan = asyncio.run(reddit_hold.answer(runtime, store, thread, live=False))
    runtime.reddit.approve_item.assert_not_awaited()
    assert "first" in plan.why


def test_a_rule_break_is_explained_by_the_full_read(monkeypatch):
    runtime, store, thread = setup(monkeypatch, POST, dict(recommendation="remove", rule="4", why="It’s about pie."))
    assert asyncio.run(reddit_hold.answer(runtime, store, thread, live=True)) is None
    assert thread["checked_post"]["rule"] == "4"
    runtime.reddit.approve_item.assert_not_awaited()


def test_points_to_the_copy_that_is_up(monkeypatch):
    gone = dict(POST, author="[deleted]")
    runtime, store, thread = setup(monkeypatch, gone, others={"t3_pie9": dict(POST, removed=False, removed_by_category=None)})
    plan = asyncio.run(reddit_hold.answer(runtime, store, thread, live=True))
    assert plan.draft.endswith("https://redd.it/pie9")


def test_stays_out_when_the_team_already_decided(monkeypatch):
    log = [*LOG, "2026-12-24 02:50 UTC - u/baker_mod: removelink [modlog] (remove)"]
    runtime, store, thread = setup(monkeypatch, POST, log=log)
    assert asyncio.run(reddit_hold.answer(runtime, store, thread, live=True)) is None


@pytest.mark.parametrize("reply", ["I can’t tell what triggered it.", "There isn’t a reason recorded for it.", "Sorry, we don't know why it was removed."])
def test_not_knowing_is_never_the_reply(reply):
    thread = dict(context=[], canReply=True)
    assert mail_read.build(thread, Plan("x"), dict(outcome="explain", why="The post is down.", reply=reply)).draft is None
