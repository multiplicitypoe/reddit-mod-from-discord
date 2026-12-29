import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reddit_mod_from_discord.discord_ui import last_look
from reddit_mod_from_discord.models import ReportViewPayload


def plan(click="approve", rule="none", confidence=95):
    return dict(why="It's about bows.", click=click, rule=rule, confidence=confidence)


def post(**changes):
    values = dict(fullname="t3_bow", kind="submission", subreddit="PathOfExile2", author="archer", permalink="https://www.reddit.com/bow",
                  link_url=None, media_url=None, thumbnail_url=None, title="My bow has a name now", snippet="It's Kevin.", num_reports=3,
                  created_utc=time.time() - 7200, num_comments=0, locked=False, reports_ignored=False, removed=False, approved=False,
                  user_reports=["This is spam x3"], mod_reports=[], score=1, advice=dict(action="review", rule=None, why="Check it.", checked_media=True),
                  setup_id="pathofexile2")
    return ReportViewPayload(**(values | changes))


@pytest.mark.parametrize("first,second,look,click", [
    (plan(), plan(), "agreed", "approve"),
    (plan(), plan("remove", "3b"), "split", "remove"),
    (plan("remove", "8a"), plan("remove", "4"), "split", "remove"),
    (None, plan(), "split", "approve"),
    (plan(), plan("unsure"), "split", None),
    (plan(), plan(confidence=40), "split", None),
    (plan("remove", "2a"), plan("remove", "2a"), "agreed", "remove"),
])
def test_both_readers_have_to_agree(first, second, look, click):
    result = last_look.combine(first, second, "pathofexile2")
    assert (result["last_look"], result.get("recommendation")) == (look, click)
    assert ("close call" in result["why"]) is (look == "split" and bool(click))


def test_nothing_changes_without_the_better_reader():
    assert last_look.combine(plan(), None, "pathofexile2") is None


def test_waits_an_hour_and_looks_once(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "pathofexile2")
    runtime = Obj(setup_id="pathofexile2")
    assert last_look.due(post(), runtime, 3700)
    assert not last_look.due(post(), runtime, 600)
    assert not last_look.due(post(approved=True, num_reports=0), runtime, 3700)
    assert not last_look.due(post(advice=dict(last_look="agreed")), runtime, 3700)


def test_keeps_the_old_suggestion_when_it_fails(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    monkeypatch.setattr(last_look, "reserve_review", AsyncMock(return_value=True))
    runtime = Obj(setup_id="pathofexile2", reddit=Obj(review_state=AsyncMock(side_effect=RuntimeError("Reddit is down"))))
    p = post()
    assert not asyncio.run(last_look.enrich(p, runtime, None))
    assert p.advice["why"] == "Check it."


def test_replaces_the_suggestion(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    rules = dict(removal_reasons=[dict(rule="3b", title="Be Kind Rule", policy="Be kind.")])
    for name, value in dict(reserve_review=True, with_original_media={}, current_rules=rules, reply_context=[], judge=plan("remove", "3b")).items():
        monkeypatch.setattr(last_look, name, AsyncMock(return_value=value))
    runtime = Obj(setup_id="pathofexile2", reddit=Obj(review_state=AsyncMock(return_value={})))
    p = post()
    assert asyncio.run(last_look.enrich(p, runtime, None))
    assert p.advice["rule"] == "3b" and p.advice["last_look"] == "agreed" and p.advice["checked_media"] and "manual_notice" not in p.advice
