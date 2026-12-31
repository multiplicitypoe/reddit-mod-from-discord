import asyncio
import os
import sys
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import english, fixed_posts, review  # noqa: E402
from reddit_mod_from_discord.models import ReportViewPayload  # noqa: E402

GERMAN = "Mein Bogen ist kaputt und ich finde den Pfeil nicht mehr. Kann mir jemand helfen?"
SPANISH = "Buenas, no encuentro la flecha y no se como usar el arco"


@pytest.mark.parametrize("title,body,worth_a_read", [
    ("Bogen kaputt", GERMAN, True),
    ("Help with my bow", SPANISH, True),  # the title alone can be English
    ("Bug no arco", "Simplesmente não consigo achar a flecha que caiu no final do mapa, alguém sabe?", True),
    ("Лук сломан", "", True),
    ("流放之路双瓦房怎么买卖", "", True),
    ("Bow broken", "I can't find the arrow and I don't know how to use the bow", False),
    ("Giga bow copium", "", True),  # none of the common words, so it costs one read
    ("bow", "", False),
])
def test_only_unusual_text_gets_a_read(title, body, worth_a_read):
    assert english.candidate(title, body) is worth_a_read


def post(**changes):
    return ReportViewPayload(**(dict(
        fullname="t3_bow", kind="submission", subreddit="PathOfExile2", author="archer", permalink="https://www.reddit.com/bow",
        link_url=None, media_url=None, thumbnail_url=None, title="Bogen kaputt", snippet=GERMAN, num_reports=0, created_utc=1.0,
        num_comments=0, locked=False, reports_ignored=False, removed=True, approved=False, user_reports=[], mod_reports=[],
        removed_by_category="reddit", score=1, setup_id="pathofexile2") | changes))


def run(monkeypatch, p, answer=(False, "German"), later=None):
    monkeypatch.setenv("MAIL_ADVICE_KEY", "k")
    monkeypatch.setattr(english, "readable", AsyncMock(return_value=answer))
    monkeypatch.setattr(english, "reserve_review", AsyncMock(return_value=True))
    english._failed.clear()
    raw = dict(title=p.title, body=GERMAN, removed_by_category=p.removed_by_category)
    reddit = Obj(review_state=AsyncMock(side_effect=[raw, dict(raw, **(later or {}))]), author_comments=AsyncMock(return_value=[]),
                 send_removal_message=AsyncMock())
    store = Obj(claim_notice=AsyncMock(return_value=True), mark_handled=AsyncMock(), release_notice=AsyncMock())
    runtime = Obj(reddit=reddit, setup_id=p.setup_id, settings=Obj(devvit_removal_messages=True))
    return asyncio.run(english.handle(p, runtime, store, actor=7)), reddit


@pytest.mark.parametrize("held_by", ["reddit", "automod_filtered"])
def test_a_held_post_in_another_language_gets_the_note(monkeypatch, held_by):
    done, reddit = run(monkeypatch, post(removed_by_category=held_by))
    body = reddit.send_removal_message.await_args.kwargs["message_body"]
    assert done and "English translation" in body and "/r/PathOfExile2/wiki/rules/" in body


@pytest.mark.parametrize("changes,answer,later", [
    ({}, (True, "English"), None),
    ({}, None, None),
    ({}, (False, "German"), dict(approved=True)),
    ({}, (False, "German"), dict(body="My bow is broken.")),
    (dict(removed_by_category=None, removed=False), (False, "German"), None),  # it's up, so nothing flagged it
    (dict(mod_reports=["Look at this"]), (False, "German"), None),
    (dict(approved=True), (False, "German"), None),
    (dict(action_log=["u/reddit: removelink (Ban Evasion)"]), (False, "German"), None),
])
def test_everything_else_is_reviewed_as_usual(monkeypatch, changes, answer, later):
    done, reddit = run(monkeypatch, post(**changes), answer, later)
    assert not done
    reddit.send_removal_message.assert_not_awaited()


@pytest.mark.parametrize("readable,plans,back", [
    ((False, "German"), None, False),
    ((True, "English"), [("approve", "none"), ("remove", "3b")], True),
    ((True, "English"), [("remove", "8a"), ("remove", "8a")], True),  # most questions are up
    ((True, "English"), [("remove", "3b"), ("remove", "3b")], False),
])
def test_a_translated_post_goes_back_up(monkeypatch, readable, plans, back):
    monkeypatch.setattr(english, "readable", AsyncMock(return_value=readable))
    monkeypatch.setattr(fixed_posts, "read", AsyncMock(return_value=[dict(click=c, rule=r) for c, r in plans or ()]))
    assert asyncio.run(fixed_posts.fixed("k", None, dict(title="Bow", body="English now"), [], "14")) is back


def test_does_not_wait_for_the_other_app():
    now = time.time()
    state = dict(removed_by_category="automod_filtered", num_reports=0, num_comments=0, score=1, title="Bogen", body=GERMAN)
    item = [now - 60, "AutoMod", False, ""]
    assert not review.awaiting_retries(item, state, now)
    assert review.awaiting_retries(item, dict(state, body="I can't find the arrow for my bow."), now)
