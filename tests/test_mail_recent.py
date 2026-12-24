"""Messages about a post that was held for a moment, from people who didn't link it."""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import mail_direct, mail_history, mail_recent  # noqa: E402


def thread(subject, text, **extra):
    return dict(dict(id="abc", subject=subject, member="Carol", canReply=True, community="pathofexile2", messages=[
        dict(mod=False, date="2026-12-24T02:31:00+00:00", text=text)]), **extra)


def run(t, lines, state):
    runtime = SimpleNamespace(setup_id="pathofexile2", reddit=SimpleNamespace(review_state=AsyncMock(return_value=state)))
    store = SimpleNamespace(list_modlog_entries=AsyncMock(return_value=lines))
    return asyncio.run(mail_recent.held_posts(runtime, store, t))


HELD = "2026-12-24 02:28 UTC - u/reddit: removelink [modlog] (Reputation Filter)"
UP = "2026-12-24 02:34 UTC - u/poe-mod-bot-2: approvelink [modlog] (unspam)"
RECENT = [dict(id="t3_abc12", path="/r/PathOfExile2/comments/abc12/never_gonna_give_you_up/")]


def test_a_held_post_that_went_up_is_the_answer():
    t = thread("Post was removed automatically", "I made a post about a bug", recent=RECENT)
    posts = run(t, [HELD, UP], dict(author="carol", title="Never gonna give you up"))
    plan = mail_direct.build(t, dict(kind="their_post", post=1, why="", reply=""), posts)
    assert "is up now" in plan.draft and "https://redd.it/abc12" in plan.draft and plan.close
    assert "3 min" in plan.why and "bug forum" not in plan.draft


def test_a_deleted_post_is_found_through_their_comment():
    recent = [dict(id="t1_zzz", path="/r/PathOfExile2/comments/abc12/never/zzz/")]
    posts = run(thread("Hi", "why", recent=recent), [HELD, UP], dict(author="[deleted]", title="Never gonna give you up"))
    assert posts[0]["gone"] and "deleted since" in " ".join(mail_recent.plan(posts[0]).draft.split())


def test_someone_elses_post_or_an_old_one_is_never_theirs():
    t = thread("Hi", "why", recent=RECENT)
    assert run(t, [HELD, UP], dict(author="someone", title="x")) == []
    assert run(t, [HELD.replace("24 02", "20 02"), UP], dict(author="carol", title="x")) == []
    assert run(t, [HELD, UP, UP.replace("approvelink", "removelink")], dict(author="carol", title="x")) == []
    assert run(t, [HELD], dict(author="carol", title="x")) == []


def test_a_locked_thread_says_so():
    t = thread("Deleted Post", "It was removed by the filters", context=[dict(id="t3_abc12")])
    posts = run(t, [HELD, UP, "2026-12-24 03:28 UTC - u/poe-mod-bot-2: lock [modlog]"], dict(author="carol", title="My guide"))
    assert "locked them" in mail_recent.linked(t, posts).draft


def test_a_subject_about_a_removal_never_gets_the_bug_forum():
    answer = dict(kind="bug", post=0, why="They report a bug.", reply="")
    assert mail_direct.build(thread("Post was removed", "a bug"), answer) is None
    assert "bug" in mail_direct.build(thread("Crash", "a bug"), answer).draft.lower()


def test_the_ban_in_force_is_judged_by_its_own_notice():
    row = dict(id="new", date="2026-12-14", duration="14d", comments=["I quit this stupid class"], unban=False)
    state = dict(banned=True, permanent=False, until="2026-12-28T06:51:53+00:00")
    assert mail_history.active_notice(state, row)["comments"] == ["I quit this stupid class"]
    assert mail_history.active_notice(dict(state, until="2027-01-20T06:51:53+00:00"), row) is None
    assert mail_history.active_notice(dict(state, permanent=True), row) is None
    assert mail_history.active_notice(state, dict(row, comments=[])) is None
