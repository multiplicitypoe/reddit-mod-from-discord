import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui.mail_direct import applies, build  # noqa: E402


def ask(text, **extra):
    return dict(community="PathOfExile2", subject="Hi", canReply=True, messages=[dict(mod=False, text=text)], **extra)


THREAD = ask("My jewel only works on one weapon set after I change zones.")


def test_a_game_bug_goes_to_the_developers_forum():
    plan = build(THREAD, dict(kind="bug", why="A broken jewel.", reply=""))
    assert "pathofexile2.com/community/feedback" in plan.draft and plan.close


def test_a_request_to_post_gets_an_answer():
    reply = "Yes, go ahead and post it with the Tool flair! If it gets held, message us."
    plan = build(ask("Can I post my castle map?"), dict(kind="ask_to_post", why="They want to share a map.", reply=reply))
    assert plan.draft == reply and plan.close


@pytest.mark.parametrize("reply", [
    "I approved your post.", "We’ll check and get back to you.", "Yes! See https://example.com", "",
])
def test_an_unusable_reply_leaves_only_the_note(reply):
    plan = build(ask("Can I post my map?"), dict(kind="ask_to_post", why="They want to share a map.", reply=reply))
    assert plan.why == "They want to share a map." and plan.draft is None


def test_their_own_ban_is_never_answered_from_words_alone():
    assert build(ask("Can I get unbanned?"), dict(kind="subreddit", why="They want back in.", reply="Sure!")) is None


def test_only_a_first_message_with_nothing_attached():
    assert applies(THREAD)
    assert not applies(ask("Why?", context=[dict(id="t3_a", status="removed")]))
    assert not applies(ask("Why?", appealInfo=dict(banned=True)))
    assert not applies(dict(THREAD, messages=[*THREAD["messages"], dict(mod=True, text="Hey!")]))
    assert not applies(ask("x" * 8000))
