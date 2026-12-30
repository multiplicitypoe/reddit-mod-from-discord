import asyncio
import json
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


def test_looks_once_and_leaves_what_settles_itself(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", "pathofexile,pathofexile2")
    runtime = Obj(setup_id="pathofexile2")
    assert last_look.due(post(), runtime)
    assert not last_look.due(post(approved=True, num_reports=0), runtime)
    assert not last_look.due(post(advice=dict(last_look="agreed")), runtime)
    sequel = dict(action="review", recommendation="remove", rule="4", redirect=True, why="Path of Exile 2.")
    assert not last_look.due(post(setup_id="pathofexile", advice=sequel), Obj(setup_id="pathofexile"))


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
    store = Obj(archive=AsyncMock())
    assert asyncio.run(last_look.enrich(p, runtime, store))
    kind, key, record = store.archive.await_args.args
    assert kind == "look" and key.startswith("pathofexile2/t3_bow/") and record["look"] == "agreed"
    assert [reader["rule"] for reader in record["readers"].values()] == ["3b", "3b"]
    assert p.advice["rule"] == "3b" and p.advice["last_look"] == "agreed" and p.advice["checked_media"] and "manual_notice" not in p.advice


@pytest.mark.parametrize("quick,reports,backed", [("approve", 0, True), ("remove", 0, False), ("approve", 3, False)])
def test_a_close_call_that_a_quick_check_backs_still_settles(monkeypatch, quick, reports, backed):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "not a key")
    for name, value in dict(reserve_review=True, with_original_media={}, current_rules=dict(removal_reasons=[]), reply_context=[]).items():
        monkeypatch.setattr(last_look, name, AsyncMock(return_value=value))
    monkeypatch.setattr(last_look, "judge", AsyncMock(side_effect=[plan("unsure"), plan()]))
    runtime = Obj(setup_id="pathofexile2", reddit=Obj(review_state=AsyncMock(return_value={})))
    p = post(advice=dict(action="review", recommendation=quick, rule=None, why="A bow."), num_reports=reports, user_reports=[],
             removed=True, removed_by_category="automod_filtered")
    assert asyncio.run(last_look.enrich(p, runtime, None))
    assert last_look.automatic.action(p, 60) is None
    assert last_look.automatic.action(p, 3700) == ("approve" if backed else None)


@pytest.mark.parametrize("held", [True, False])
def test_votes_from_before_a_hold_are_left_out(monkeypatch, held):
    sent = {}

    async def request(session, path, body):
        sent.update(json.loads(body["messages"][1]["content"][0]["text"]))
        return dict(choices=[dict(finish_reason="stop", message=dict(content='{"why": "A bow."}'))])
    monkeypatch.setattr(last_look, "request", request)
    monkeypatch.setattr(last_look.post_media, "load", AsyncMock(return_value=([], False)))
    raw = dict(title="My bow", body="It has a name.", is_self=True, score=274, num_comments=101, removed_by_category="automod_filtered" if held else None)
    asyncio.run(last_look.judge("k", "PathOfExile2", raw, [], model="m", effort="low"))
    assert ("points" in sent) is not held


def test_the_guide_sets_no_number_of_votes():
    assert "100 points" not in last_look.GUIDE
