import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reddit_mod_from_discord.acting import acting_discord_user
from reddit_mod_from_discord.devvit_client import DevvitRedditService
from reddit_mod_from_discord.discord_ui import automatic
from reddit_mod_from_discord.models import ReportViewPayload
from reddit_mod_from_discord.removal_reasons import RemovalReason, RemovalReasonSet

ADVICE = dict(action="review", recommendation="remove", rule="8a", direct=True, variant="short_help", why="A bow question.")
LINK = "https://www.reddit.com/r/PathOfExile2/search?q=Questions+Thread+author%3AAutoModerator&sort=new"


def post(**changes):
    values = dict(
        fullname="t3_bow", kind="submission", subreddit="PathOfExile2", author="archer", permalink="https://www.reddit.com/bow",
        link_url=None, media_url=None, thumbnail_url=None, title="Which end of the bow does the arrow go in?",
        snippet="Asking for a friend.", num_reports=0, created_utc=1.0, num_comments=0, locked=False, reports_ignored=False,
        removed=True, approved=False, user_reports=[], mod_reports=[], removed_by_category="automod_filtered", score=1, advice=dict(ADVICE), setup_id="pathofexile2")
    return ReportViewPayload(**(values | changes))


def setup(**calls):
    settings = SimpleNamespace(devvit_removal_messages=True)
    rules = RemovalReasonSet("toolbox_wiki", "Hi", "Bye", [
        RemovalReason("8a", "Price check and short questions go in sticky", f"Try the [Questions Thread]({LINK}).", True, False),
        RemovalReason("4", "Content must feature Path of Exile", "It has to be about the game.", True, False),
        RemovalReason("1d", "Path of Exile account issues", "GGG support can help.", True, False)])
    reddit = SimpleNamespace(settings=settings, review_state=AsyncMock(return_value=dict(removed_by_category="automod_filtered")), fetch_removal_reasons=AsyncMock(return_value=rules),
                             approve_item=AsyncMock(), send_removal_message=AsyncMock(**calls))
    store = SimpleNamespace(claim_notice=AsyncMock(return_value=True), mark_handled=AsyncMock(), release_notice=AsyncMock())
    automatic._failed.clear()
    return SimpleNamespace(reddit=reddit, settings=settings, setup_id="pathofexile2"), store


def test_moves_an_obvious_question_without_a_card():
    runtime, store = setup()
    assert asyncio.run(automatic.handle(post(), runtime, store, actor=7))
    sent = runtime.reddit.send_removal_message.await_args.kwargs
    assert "#question-t3_bow)" in sent["message_body"]
    store.mark_handled.assert_awaited_once_with("t3_bow", "pathofexile2")


def test_a_move_names_a_moderator_that_the_app_accepts():
    runtime, store = setup()
    settings = SimpleNamespace(devvit_external_url="https://example.org", devvit_external_token="x", devvit_removal_messages=True,
                               reddit_subreddit="PathOfExile2", reddit_mod_accounts={7: "quiver_mod"})
    service = DevvitRedditService(settings)
    service.fetch_removal_reasons = runtime.reddit.fetch_removal_reasons
    service._call_once = AsyncMock(return_value={})
    runtime.reddit = service
    assert asyncio.run(automatic.handle(post(), runtime, store, actor=7))
    calls = [call.args for call in service._call_once.await_args_list]
    assert [op for op, _ in calls] == ["remove", "reply"]
    assert all(args["actingMod"] == "quiver_mod" for _, args in calls)
    assert acting_discord_user.get() is None


def test_a_long_post_about_their_own_lag_still_moves():
    runtime, store = setup()
    lag = post(snippet="It lags when I shoot. " * 40, advice=dict(ADVICE, triggers=["AutoModerator · [Warning] Network issues"]))
    assert asyncio.run(automatic.handle(lag, runtime, store, actor=7))


def test_a_video_question_isnt_promised_a_copy():
    runtime, store = setup()
    clip = post(link_url="https://v.redd.it/quiver", snippet="The bow stutters when I shoot.")
    assert asyncio.run(automatic.handle(clip, runtime, store, actor=7))
    body = runtime.reddit.send_removal_message.await_args.kwargs["message_body"]
    assert "link your video" in body and "copy yours" not in body


def test_doesnt_move_it_twice_while_reddit_still_shows_it_as_held():
    runtime, store = setup()
    store.claim_notice.return_value = False
    assert asyncio.run(automatic.handle(post(), runtime, store, actor=7))
    runtime.reddit.send_removal_message.assert_not_awaited()


def test_a_failed_move_gets_a_card():
    runtime, store = setup(side_effect=RuntimeError("Reddit is down"))
    assert not asyncio.run(automatic.handle(post(), runtime, store, actor=7))
    assert not asyncio.run(automatic.handle(post(), runtime, store, actor=7))
    runtime.reddit.send_removal_message.assert_awaited_once()
    store.release_notice.assert_awaited_once_with("pathofexile2", "t3_bow")


@pytest.mark.parametrize("changes", [
    dict(removed_by_category=None, removed=False),
    dict(advice=dict(ADVICE, recommendation="approve", rule=None)),
    dict(advice=dict(ADVICE, variant="valuation")),
    dict(advice=dict(ADVICE, rule="4")),
    dict(advice=None),
    dict(snippet="My build, in depth. " * 40),
    dict(num_reports=2),
    dict(user_reports=["1: spam"]),
    dict(num_comments=8),
    dict(score=40),
    dict(approved=True),
])
def test_leaves_anything_less_clear_for_a_moderator(changes):
    runtime, store = setup()
    assert not asyncio.run(automatic.handle(post(**changes), runtime, store, actor=7))
    runtime.reddit.send_removal_message.assert_not_awaited()


FINE = dict(action="review", recommendation="approve", rule=None, direct=True, agreed=True, why="A screenshot of a bow.")


def test_approves_a_held_post_when_both_reads_find_nothing():
    runtime, store = setup()
    assert asyncio.run(automatic.handle(post(title="My bow has a name now", advice=FINE), runtime, store, actor=7))
    runtime.reddit.approve_item.assert_awaited_once_with("t3_bow")
    runtime.reddit.send_removal_message.assert_not_awaited()
    store.mark_handled.assert_awaited_once()


def test_leaves_a_post_that_somebody_decided_meanwhile():
    runtime, store = setup()
    runtime.reddit.review_state.return_value = dict(removed_by_category="moderator")
    assert not asyncio.run(automatic.handle(post(advice=FINE), runtime, store, actor=7))
    runtime.reddit.approve_item.assert_not_awaited()


@pytest.mark.parametrize("changes", [
    dict(advice=dict(FINE, agreed=False)),
    dict(advice=dict(FINE, triggers=["AutoModerator · [Blocklist] Clickbait"])),
    dict(title="Can you do something about the EU servers?", advice=FINE),
    dict(title="A mod that shows the whole map", advice=FINE),
    dict(num_reports=1, user_reports=["This is spam"], advice=FINE),
    dict(removed_by_category=None, action_log=[], advice=FINE),
    dict(advice=dict(ADVICE, rule="4", variant=None)),
    dict(advice=dict(ADVICE, rule="4", variant=None, agreed=True)),
    dict(advice=dict(ADVICE, rule="1d", variant=None)),
    dict(advice=dict(ADVICE, rule="1d", variant=None, agreed=True, doubt=True,
                     triggers=["AutoModerator · [Blocklist] Text (Ban/Account issues)"])),
    dict(advice=dict(ADVICE, rule="3b", variant=None, agreed=True)),
])
def test_everything_else_gets_a_card(changes):
    assert automatic.action(post(**changes)) is None


@pytest.mark.parametrize("advice", [
    dict(ADVICE, rule="4", variant=None, agreed=True),
    dict(ADVICE, rule="1d", variant=None, agreed=True),
    dict(ADVICE, rule="1d", variant=None, triggers=["AutoModerator · [Blocklist] Text (Ban/Account issues)"]),
])
def test_removes_a_post_when_two_signs_agree(advice):
    runtime, store = setup()
    assert asyncio.run(automatic.handle(post(snippet="Not about bows at all.", advice=advice, setup_id="pathofexile"), runtime, store, actor=7))
    assert "question" not in runtime.reddit.send_removal_message.await_args.kwargs["message_body"].casefold()


CLICKBAIT = dict(FINE, triggers=["AutoModerator · [Blocklist] Clickbait"])


@pytest.mark.parametrize("category", ["automod_filtered", "reddit"])
def test_a_confident_approval_overrules_a_filter_after_an_hour(category):
    held = post(title="MY BOW NEVER GONNA GIVE ME UP", advice=CLICKBAIT, removed_by_category=category)
    for waited, done in ((3000, False), (3700, True)):
        runtime, store = setup()
        runtime.reddit.review_state.return_value = dict(removed_by_category=category)
        assert asyncio.run(automatic.handle(held, runtime, store, actor=7, has_card=True, waited=waited)) is done
        assert runtime.reddit.approve_item.await_count == done


@pytest.mark.parametrize("changes", [
    dict(title="Fix the EU servers", advice=CLICKBAIT),
    dict(snippet="My cheats find every bow.", advice=CLICKBAIT),
    dict(advice=CLICKBAIT, removed_by_category="reddit", action_log=["2026-12-24 07:09 UTC - u/reddit: removelink [modlog] (Ban Evasion)"]),
    dict(advice=CLICKBAIT, num_reports=1),
    dict(advice=dict(FINE, triggers=["AutoModerator · [User] Possible ban evasion"])),
    dict(advice=dict(FINE, triggers=["AutoModerator · [Blocklist] Possible referral post"])),
    dict(advice=dict(FINE, triggers=["AutoModerator · [Blocklist] Possible moderation feedback"])),
])
def test_waiting_never_settles_the_rest(changes):
    assert automatic.action(post(**(dict(title="My bow has a name now") | changes)), 90000) is None


def test_an_hour_is_enough_for_an_approval_that_the_second_read_doubted():
    bow = post(title="A bow with two good mods", advice=dict(FINE, agreed=False))
    assert automatic.action(bow, 3000) is None
    assert automatic.action(bow, 3700) == "approve"


SEQUEL = dict(ADVICE, rule="4", variant=None, redirect=True, why="Uncut gems are from PoE 2.")


def sequel(**changes):
    return post(**(dict(setup_id="pathofexile", subreddit="pathofexile", removed=False, removed_by_category=None, num_reports=3,
                        user_reports=["wrong game"], num_comments=6, score=0, advice=SEQUEL) | changes))


@pytest.mark.parametrize("state,done", [({}, True), (dict(approved=True), False), (dict(score=300), False), (dict(removed=True), False)])
def test_a_reported_post_about_the_other_game_goes_after_an_hour(state, done):
    runtime, store = setup()
    runtime.setup_id = "pathofexile"
    runtime.reddit.review_state.return_value = state
    assert not asyncio.run(automatic.handle(sequel(), runtime, store, actor=7, has_card=True, waited=3000))
    assert asyncio.run(automatic.handle(sequel(), runtime, store, actor=7, has_card=True, waited=3700)) is done
    assert runtime.reddit.send_removal_message.await_count == done


@pytest.mark.parametrize("changes", [
    dict(setup_id="pathofexile2"), dict(approved=True), dict(score=2050), dict(num_comments=152), dict(locked=True),
    dict(mod_reports=["a moderator: look at this"]), dict(reports_ignored=True),
    dict(advice=dict(SEQUEL, recommendation=None)),
    dict(advice=dict(SEQUEL, redirect=False, why="The picture isn't from any game.")),
])
def test_waiting_doesnt_remove_the_rest(changes):
    assert automatic.action(sequel(**changes), 90000) is None


def test_a_waiting_card_settles_while_its_post_is_still_in_the_report_queue(monkeypatch):
    import time

    import discord
    from reddit_mod_from_discord.bot import RedditModBot

    async def run(hours, handled=False, reopened=None):
        runtime, _ = setup()
        runtime.setup_id = "pathofexile"
        runtime.reddit.review_state.return_value = {}
        sent = int((time.time() - hours * 3600) * 1000 - discord.utils.DISCORD_EPOCH) << 22
        bot = object.__new__(RedditModBot)
        bot.store = SimpleNamespace(
            get_alert_message=AsyncMock(return_value=(1, sent, handled)), claim_notice=AsyncMock(return_value=True),
            get_view=AsyncMock(return_value=SimpleNamespace(payload=dict(sequel().to_dict(), reopened_at=reopened))))
        await bot._settle_waiting(SimpleNamespace(owner_id=7), runtime, "t3_bow")
        return runtime.reddit.send_removal_message.await_count

    assert asyncio.run(run(2)) == 1
    assert asyncio.run(run(.5)) == asyncio.run(run(2, handled=True)) == asyncio.run(run(2, reopened=1.0)) == 0


def test_a_post_held_for_flaming_never_goes_up_by_itself():
    held = post(advice=dict(action="review", recommendation="approve", rule=None, agreed=True,
                            triggers=["AutoModerator · [Blocklist] Possible flaming"]))
    assert automatic.action(held, automatic.WAIT_S * 9) is None


@pytest.mark.parametrize("changes, removed", [
    (dict(), True), (dict(num_reports=3, user_reports=["rude"], score=90, num_comments=60), True),
    (dict(removed=False, removed_by_category=None, score=90, num_comments=60), True), (dict(approved=True), False)])
def test_cursing_at_someone_is_removed_however_popular(changes, removed):
    runtime, store = setup()
    rules = runtime.reddit.fetch_removal_reasons.return_value
    rules.reasons.append(RemovalReason("3b", "Be kind (inflammatory)", "Please rephrase it.", True, False))
    runtime.reddit.review_state.return_value = dict(score=90, num_comments=60)
    rude = post(**changes, advice=dict(action="review", recommendation="remove", rule="3b", variant="inflammatory", cursing=True, why="Rude."))
    assert asyncio.run(automatic.handle(rude, runtime, store, actor=7)) is removed
    assert runtime.reddit.send_removal_message.await_count == removed


LIKED = dict(removed_by_category=None, removed=False, action_log=[], num_reports=3, user_reports=["This is spam x3"], score=1800, num_comments=200,
             title="My bow has a name now", advice=dict(FINE, agreed=None))


def test_clears_reports_on_a_popular_post_that_breaks_no_rule():
    assert automatic.action(post(**LIKED)) == "approve"
    for changes in (dict(score=60), dict(mod_reports=["Look at this"]), dict(user_reports=["Rule 6: misinformation x3"]),
                    dict(advice=dict(ADVICE, rule="3b"))):
        assert automatic.action(post(**dict(LIKED, **changes))) is None


def test_removes_held_tools_without_an_explanation():
    tool = dict(ADVICE, rule="11", variant=None)
    assert automatic.action(post(advice=tool)) == "11"
    assert automatic.action(post(advice=tool, num_reports=5, user_reports=["AI-generated x5"], num_comments=37, score=0)) == "11"
    assert automatic.action(post(advice=tool, score=90)) is None
    assert automatic.action(post(advice=tool, num_comments=300)) is None
    assert automatic.action(post(advice=dict(tool, recommendation=None))) is None
    # Reports alone don't settle it while the post is up.
    assert automatic.action(post(advice=tool, removed_by_category=None, removed=False, num_reports=3)) is None


def test_a_moderator_approves_harsh_criticism():
    blunt = dict(FINE, agreed=None, blunt=True)
    assert automatic.action(post(title="My bow has a name now", advice=blunt), 7200) is None
    assert automatic.action(post(**dict(LIKED, advice=blunt))) is None


def test_moves_questions_in_both_communities():
    assert automatic.action(post(setup_id="pathofexile")) == "8a"


def test_a_last_look_approves_but_leaves_a_debated_post_to_a_moderator():
    seen = dict(FINE, last_look="agreed")
    hidden = dict(title="I made a tool that names your bow", num_reports=5, user_reports=["AI-generated x5"], num_comments=73, score=0)
    assert automatic.action(post(**hidden, advice=seen)) == "approve"
    for changes in (dict(seen, last_look="split"), dict(ADVICE, last_look="agreed"), dict(ADVICE, rule="11", variant=None, last_look="agreed"),
                    dict(seen, triggers=["reddit · Ban Evasion"])):
        assert automatic.action(post(**hidden, advice=changes)) is None
    assert automatic.action(post(**dict(hidden, mod_reports=["Look at this"]), advice=seen)) is None


AGAIN = dict(LIKED, approved=True, score=40, advice=dict(FINE, last_look="agreed"))


def test_new_reports_do_not_reopen_an_approved_post_that_is_still_fine():
    assert automatic.action(post(**AGAIN)) == "approve"
    assert automatic.action(post(**dict(LIKED, approved=True))) == "approve"
    for changes in (dict(num_reports=0), dict(mod_reports=["Look at this"]), dict(advice=dict(FINE, last_look="split"))):
        assert automatic.action(post(**dict(AGAIN, **changes))) is None


def test_the_bot_never_removes_what_was_approved():
    rude = dict(action="review", recommendation="remove", rule="3b", variant="inflammatory", cursing=True, why="Rude.")
    assert automatic.action(post(advice=rude)) == "3b"
    assert automatic.action(post(advice=rude, approved=True, num_reports=2)) is None


@pytest.mark.parametrize("reports,cleared", [(3, True), (0, False)])
def test_clears_the_new_reports_unless_somebody_already_did(reports, cleared):
    runtime, store = setup()
    runtime.reddit.review_state.return_value = dict(removed_by_category=None, approved=True, num_reports=reports)
    assert asyncio.run(automatic.handle(post(**AGAIN), runtime, store, actor=7)) is cleared
    assert runtime.reddit.approve_item.await_count == cleared


LOOKED = dict(ADVICE, last_look="agreed", direct=True)


@pytest.mark.parametrize("changes,done", [
    (dict(advice=dict(LOOKED)), "8a"),
    (dict(advice=dict(LOOKED, rule="1d", variant=None)), "1d"),
    (dict(advice=dict(LOOKED, rule="11", variant=None)), "11"),
    # The sequel's question in the first game's sub: up for hours, with a few reports and replies.
    (dict(setup_id="pathofexile", removed=False, removed_by_category=None, num_reports=3, user_reports=["wrong game x1"], score=0, num_comments=14,
          advice=dict(LOOKED, rule="4", variant=None, redirect=True)), "4"),
    (dict(setup_id="pathofexile", removed=False, removed_by_category=None, num_reports=3, user_reports=["wrong game x1"], score=400, num_comments=90,
          advice=dict(LOOKED, rule="4", variant=None, redirect=True)), None),
    (dict(advice=dict(LOOKED, last_look="split")), None),
    (dict(advice=dict(LOOKED, rule="3b", variant=None)), None),
    (dict(advice=dict(LOOKED, rule="1", variant=None)), None),
    (dict(advice=dict(LOOKED, triggers=["AutoModerator \u00b7 [Blocklist] Possible flaming"])), None),
    (dict(mod_reports=["Look at this"]), None),
    (dict(approved=True, num_reports=2), None),
])
def test_two_careful_reads_settle_the_removals_that_need_no_moderator(changes, done):
    assert automatic.action(post(**dict(dict(advice=dict(LOOKED)), **changes))) == done


@pytest.mark.parametrize("title,snippet,done", [
    ("Server latency issues for anyone else", "It went from 30 to 90 today.", None),
    ("Texas sever lag?", "Has anyone been having the same issue?", None),
    ("How do I fix my ping?", "It is 200 on my bow build.", "8a"),
])
def test_asking_whether_others_lag_is_not_a_basic_question(title, snippet, done):
    for advice in (ADVICE, dict(ADVICE, last_look="agreed")):
        assert automatic.action(post(title=title, snippet=snippet, advice=dict(advice))) == done


def test_a_shared_problem_goes_up_without_a_moderator():
    assert automatic.action(post(title="Server latency issues for anyone else", advice=dict(FINE, last_look="agreed"))) == "approve"
    assert automatic.action(post(title="The servers are down again", advice=dict(FINE, last_look="agreed"))) is None
