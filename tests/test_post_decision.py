import asyncio
import contextlib
import io
import os
import sys
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from reddit_mod_from_discord.discord_ui import outage, post_advice, post_media, post_decision as d  # noqa: E402
from reddit_mod_from_discord.discord_ui.mail_advice import ModelUnavailable  # noqa: E402


def plan(**kw):
    return dict(dict(why="It asks if a gem is good.", click="remove", rule="8a", confidence=97), **kw)


def facts(reports=(), rules=None):
    return dict(reports=list(reports), report_rules=rules or {})


def test_an_unsure_or_unsupported_answer_suggests_nothing():
    assert d.parse(plan(why=" "), "pathofexile2") is None
    for changed in (dict(click="unsure"), dict(confidence=80), dict(rule="2a"), dict(rule="none")):
        assert "recommendation" not in d.parse(plan(**changed), "pathofexile2")
    assert d.parse(plan(), "pathofexile2")["variant"] == "short_help"


def test_a_removal_needs_a_second_sign():
    answer = d.parse(plan(), "pathofexile2")
    lead = dict(action="review", rule="8a", why="A gem question.")
    other = dict(action="review", rule="3b", why="Check the tone.")
    assert d.settle(answer, lead, facts(), held=True) is answer
    assert d.settle(answer, other, facts(), held=True) is other
    assert "recommendation" not in d.settle(answer, None, facts(), held=True)
    short = dict(facts(), triggers=["AutoModerator · [Review] Short question"])
    assert d.settle(answer, dict(other, rule=None), short, held=True) is answer
    ai = d.parse(plan(rule="11", why="Readers call it AI."), "pathofexile")
    assert d.settle(ai, None, facts(["AI slop"], {"AI slop": "11"}), held=False) is ai
    low = d.parse(plan(rule="5", why="Short joke."), "pathofexile")
    assert "recommendation" not in d.settle(low, None, facts(["low effort"], {"low effort": "5"}), held=False)


def test_two_reads_can_settle_an_account_problem():
    answer = d.parse(plan(rule="1d", why="They can't log in."), "pathofexile2")
    lead = dict(action="review", rule="1d", why="Their own account is locked.")
    assert d.settle(answer, lead, facts(), held=True)["agreed"]
    assert "recommendation" not in d.settle(answer, dict(lead, rule=None), facts(), held=True)
    assert d.needs_second_read(dict(lead, recommendation="remove"), facts())


def test_an_unsure_account_check_still_gets_a_suggestion_but_never_acts():
    answer = d.parse(plan(rule="1d", why="Their package never arrived."), "pathofexile2")
    unsure = dict(action="review", rule="1d", doubt=True, why="Is this personal?")
    result = d.settle(answer, unsure, facts(), held=True)
    assert result["recommendation"] == "remove" and result["rule"] == "1d" and result["doubt"] and not result.get("agreed")
    keep = d.parse(plan(click="approve", rule="none", why="A ban wave."), "pathofexile2")
    assert d.settle(keep, unsure, facts(), held=True)["recommendation"] == "approve"


@pytest.mark.parametrize("score, click, first, suggested", [
    (.95, "remove", None, True), (.4, "remove", None, False), (.95, "approve", None, False), (.95, "remove", "8a", False)])
def test_a_missed_account_post_needs_its_own_check(monkeypatch, score, click, first, suggested):
    from reddit_mod_from_discord.discord_ui import post_advice as a
    monkeypatch.setattr(a, "check_decision_from_post", AsyncMock(return_value=dict(exclusive=score)))
    answer = d.parse(plan(click=click, rule="1d" if click == "remove" else "none", why="Their order."), "pathofexile2")
    lead = dict(action="review", rule=first, why="Check it.")
    result = asyncio.run(a.account_sign("sample", dict(title="My order", body="", incomplete=False), answer, lead))
    assert bool(result.get("doubt")) is suggested
    assert suggested or result is lead


def test_a_held_post_with_reports_needs_a_moderator():
    answer = d.parse(plan(click="approve", rule="none", why="A screenshot of a statue."), "pathofexile2")
    lead = dict(action="review", rule=None, why="Check the media.")
    assert d.settle(answer, lead, facts(), held=True) == dict(answer, agreed=True)
    assert d.settle(answer, lead, facts(["spam"]), held=True) is lead
    assert d.settle(answer, lead, facts(), held=False) is lead


def test_a_held_post_that_the_first_read_approves_gets_a_second_read():
    fine = dict(action="review", recommendation="approve", rule=None, why="A question about how loot works.")
    assert d.needs_second_read(fine, facts())
    assert not d.needs_second_read(fine, facts(["spam"]))
    assert not d.needs_second_read(fine, facts(), disputed=True)
    assert not d.needs_second_read(dict(fine, recommendation="remove", rule="8a"), facts())
    assert d.same_click(fine, d.parse(plan(click="approve", rule="none", why="Loot talk."), "pathofexile2"))
    for second in (None, d.parse(plan(click="unsure"), "pathofexile2"), d.parse(plan(), "pathofexile2")):
        assert not d.same_click(fine, second)


def test_a_report_settles_when_both_reads_find_nothing():
    answer = d.parse(plan(click="approve", rule="none", why="A clip of an ascendancy fight."), "pathofexile2")
    lead = dict(action="review", rule=None, why="Check the media.")
    assert d.settle(answer, lead, facts(["clickbait"]), held=False, score=1004) is answer
    assert d.settle(answer, lead, facts(["clickbait"]), held=False, score=20) is answer
    assert d.settle(answer, dict(lead, rule="5"), facts(["clickbait"]), held=False, score=20)["rule"] == "5"
    assert d.settle(answer, dict(lead, rule="2a"), facts(["scam"]), held=False, score=1004)["rule"] == "2a"
    joke = d.parse(plan(rule="5", why="A quick joke."), "pathofexile2")
    kept = d.settle(joke, dict(lead, rule="5"), facts(["low effort"]), held=False, score=1092)
    assert (kept["recommendation"], kept["rule"]) == ("approve", None) and "1,092" not in kept["why"]
    assert d.settle(joke, lead, facts(["low effort"]), held=False, score=20) is lead
    insult = d.parse(plan(rule="3b", why="It calls the studio liars."), "pathofexile2")
    rude = facts(["rude"], {"rude": "3b"})
    assert d.settle(insult, lead, rude, held=False, score=1092) is lead
    assert d.settle(insult, dict(lead, rule="3b"), rude, held=False, score=1092) is insult
    assert d.settle(insult, lead, rude, held=False, score=12) is insult


def test_only_reddit_pictures_are_read_and_each_one_once():
    raw = dict(url="https://i.redd.it/statue.png", body="https://preview.redd.it/statue.png?width=9 https://evil.example/a.png")
    assert post_media.pictures(raw) == ["https://preview.redd.it/statue.png?width=9"]


@pytest.mark.parametrize("title,body,expected", [
    ("EU servers down?", "Since about 3 minutes ago...", True),
    ("are eu servers ok?", "constant disconnects, teleporting", True),
    ("What is up with Eu servers?", "", True),
    ("+200 ping in game", "For some reason my ping is high", False),
    ("Lost Ascendancy Skillpoints because I got disconnected", "", False),
    ("Private server economy feels dead", "", False),
    ("Which boss is down the stairs?", "", False),
])
def test_outage_posts_are_recognised(title, body, expected):
    assert outage.about_outage(title, body) is expected


def run_outage(others, held=(), created=None):
    now = time.time()
    p = Obj(title="EU servers down?", snippet="Since 3 minutes ago", held_by="automod", link_url=None, setup_id="pathofexile2",
            fullname="t3_mine", created_utc=now, num_comments=0)

    async def recent():
        return [dict(dict(title="EU servers down again", body="", comments=0, created=now - 60), **o) for o in others]

    async def open_posts(*_):
        return list(held)
    return asyncio.run(outage.advice(p, Obj(recent_posts=recent), Obj(open_posts=open_posts)))


def test_the_first_outage_post_is_kept_and_later_ones_point_at_it():
    now = time.time()
    assert run_outage([])["recommendation"] == "approve"
    assert run_outage([dict(id="t3_later", created=now + 60)])["recommendation"] == "approve"
    later = run_outage([dict(id="t3_first", created=now - 300), dict(id="t3_second")])
    assert (later["rule"], later["recommendation"], later["topic"]) == ("7", "remove", "first")
    # A thread people already use wins over an earlier quiet one.
    assert run_outage([dict(id="t3_first", created=now - 300), dict(id="t3_busy", comments=25)])["topic"] == "busy"
    assert run_outage([dict(id="t3_old", created=now - 5 * 3600)])["recommendation"] == "approve"
    assert run_outage([dict(id="t3_active", created=now - 9 * 3600, comments=36)])["topic"] == "active"
    assert run_outage([dict(id="t3_yesterday", created=now - 20 * 3600, comments=36)])["recommendation"] == "approve"
    waiting = dict(fullname="t3_card", title="Servers down", snippet="", created_utc=now - 30, num_comments=0)
    assert "also held" in run_outage([], [("https://discord.com/channels/1/2/3", waiting)])["why"]


def test_new_reports_reopen_the_review_of_an_approved_post(monkeypatch):
    monkeypatch.setattr(post_advice, "eligible", lambda *_: True)
    p = Obj(kind="submission", handled=False, user_reports=[], mod_reports=[], score=0, num_comments=0, advice=None, approved=True, num_reports=0, removed=False, held_by=None, action_log=[], title="t", snippet="", link_url=None)
    assert not post_advice.missing_review(p, Obj(setup_id="pathofexile"))
    p.num_reports = 3
    assert post_advice.missing_review(p, Obj(setup_id="pathofexile"))


def test_every_question_check_leaves_deeper_questions_up():
    deep = post_advice.CRITERIA["deepQuestion"]
    facts = dict(community="pathofexile2", rules=dict(removal_reasons=[dict(rule="8a")]))
    for card in (True, False):
        assert deep in post_advice.checks_for(dict(facts, card_review=card))["short_help"]
    assert deep in post_advice.CARD_POLICY and deep in post_advice.PROMPT


def test_an_empty_openai_balance_keeps_the_card_waiting(monkeypatch):
    async def refused(*_, **__):
        raise ModelUnavailable("OpenAI answered 429")
    monkeypatch.setattr(post_advice, "current_rules", refused)
    monkeypatch.setattr(post_advice, "eligible", lambda *_: True)
    monkeypatch.setattr(post_advice, "sync_related", none)
    p = Obj(advice=None, approved=False, num_reports=0, removed=True, held_by="automod", action_log=[], title="Is this gem good?",
            snippet="", link_url=None, reports_ignored=False, removed_by_category=None, author="Quartz", fullname="t3_mine",
            subreddit="PathOfExile2", user_reports=[], mod_reports=[], kind="submission")
    raw = dict(name="t3_mine")
    runtime = Obj(setup_id="test", reddit=Obj(review_state=lambda _: none(raw), review_item=lambda _: p))
    for again in (False, True):  # it keeps trying, however long the outage lasts
        asyncio.run(post_advice.enrich(p, runtime, None, retry=again))
        assert "recommendation" not in p.advice and p.advice["retry_at"] > time.time() + 600


async def none(value=None, *_):
    return value if isinstance(value, dict) else None


def test_a_connection_post_caught_by_the_network_filter_gets_the_suggestion():
    answer = dict(action="review", recommendation="remove", rule="8a", why="They want help with their own lag.", pictures=True)
    first = dict(action="review", rule=None, why=d.TEXT_ONLY)
    seen = dict(reports=[], report_rules={}, triggers=["[Warning] Network issues: Latency"])
    assert d.settle(answer, first, seen, held=True) is answer
    # Without a second sign it's only a reason, but one from a read that saw the picture.
    assert d.settle(answer, first, dict(seen, triggers=[]), held=True)["why"] == answer["why"]


def test_a_card_never_says_it_only_read_the_text_after_seeing_the_pictures():
    seen = dict(action="review", rule=None, why="The clip shows the game freezing for a second.", pictures=True)
    for why in (d.TEXT_ONLY, "The text alone looks thin. Does the image or clip show something useful?",
                "The title mentions bosses, but the image is unavailable.", "The body and unseen media leave this unclear."):
        first = dict(action="review", rule="5", why=why)
        for answer in (dict(seen, unsure=True), dict(seen, recommendation="approve"), dict(seen, rule="4", recommendation="remove")):
            assert d.settle(answer, first, facts(["spam"]), held=False)["why"] == seen["why"]
    real = dict(action="review", rule="3b", why="It calls the studio liars.")
    assert d.settle(dict(seen, unsure=True), real, facts(), held=True) is real


@pytest.mark.parametrize("url,expected", [
    ("https://v.redd.it/falhad3n019i1", ("reddit", "falhad3n019i1")),
    ("https://youtu.be/JM41npWj8E8?t=9", ("youtube", "JM41npWj8E8")),
    ("https://www.youtube.com/watch?app=desktop&v=JM41npWj8E8", ("youtube", "JM41npWj8E8")),
    ("https://evil.example/v.redd.it", None),
    ("https://i.redd.it/statue.png", None),
])
def test_finds_the_video_of_a_post(url, expected):
    assert post_media.video(dict(url=url)) == expected
    assert post_media.video(dict(url=None, body=f"Look: {url} it stutters")) == expected


def test_a_reddit_video_becomes_stills_from_start_to_end(monkeypatch):
    playlist = ('<MPD mediaPresentationDuration="PT1M40S"><BaseURL>CMAF_360.mp4</BaseURL><BaseURL>CMAF_720.mp4</BaseURL>'
                '<BaseURL>CMAF_1080.mp4</BaseURL><BaseURL>CMAF_AUDIO_128.mp4</BaseURL></MPD>')
    asked = []

    async def still(url, at):
        asked.append((url, round(at)))
        return f"data:{round(at)}"

    @contextlib.asynccontextmanager
    async def get(url):
        yield Obj(raise_for_status=lambda: None, text=lambda: value(playlist))

    monkeypatch.setattr(post_media, "_still", still)
    images = asyncio.run(post_media._reddit_stills(Obj(get=get), "abc"))
    assert images == ["data:8", "data:35", "data:62", "data:90"]
    assert {url for url, _ in asked} == {"https://v.redd.it/abc/CMAF_720.mp4"}


def test_the_same_post_again_counts_as_a_second_sign():
    text = "The bow stutters for a second whenever I shoot. Any ideas?"
    p = Obj(setup_id="test", author="archer", fullname="t3_again", snippet=text, created_utc=1.0)
    first = dict(fullname="t3_first", snippet=text, advice=dict(rule="8a"))
    store = Obj(removed_post=lambda *_, **__: value(first))
    assert asyncio.run(post_advice.repeated_rule(p, store)) == "8a"
    answer = dict(action="review", recommendation="remove", rule="8a", why="Their own stutter.", pictures=True)
    lead = dict(action="review", rule=None, why=d.TEXT_ONLY)
    assert "recommendation" not in d.settle(answer, lead, facts(), held=True)
    assert d.settle(answer, lead, dict(facts(), repeat_of="8a"), held=True) is answer
    first["snippet"] = "Something else"
    assert asyncio.run(post_advice.repeated_rule(p, store)) is None


def test_a_gif_becomes_a_few_stills():
    frames = [Image.new("RGB", (40, 30), (shade, 0, 0)) for shade in range(0, 200, 20)]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:])
    stills = post_media._frames(out.getvalue())
    assert len(stills) == 4 and all(s.startswith("data:image/jpeg;base64,") for s in stills)
    assert post_media.video(dict(url="https://i.redd.it/abc.gif")) == ("gif", "abc")


async def value(x):
    return x


def test_an_open_card_that_missed_its_media_is_read_once_more(monkeypatch):
    monkeypatch.setattr(post_advice, "eligible", lambda *_: True)
    p = Obj(kind="submission", handled=False, score=0, num_comments=0, advice=dict(action="review", rule=None, why=d.TEXT_ONLY, checked_help=True, checked_references=2, triggers=[]), approved=False,
            num_reports=0, removed=False, held_by="Reddit's filter", action_log=[], title="Eclipse bug?", snippet="It stutters.",
            link_url="https://v.redd.it/abc", user_reports=[], mod_reports=[])
    assert post_advice.missing_review(p, Obj(setup_id="test"))
    p.advice["checked_media"] = True
    assert not post_advice.missing_review(p, Obj(setup_id="test"))


@pytest.mark.parametrize("click, agreed", [("approve", True), ("unsure", False)])
def test_a_held_post_can_go_up_after_both_reads_approve_it(monkeypatch, click, agreed):
    from reddit_mod_from_discord.discord_ui import automatic, post_advice as a
    from test_automatic import post
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", a.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
    p = post(title="How much loot does rarity add?", snippet="Has anyone tested it?", created_utc=time.time(), advice=None)
    reddit = Obj(review_state=AsyncMock(return_value=dict(body=p.snippet, is_self=True, removed_by_category="automod_filtered")),
                             review_item=lambda _: p)
    for name, value in dict(outage_advice=None, reserve_review=True, repeated_rule=None, reply_context=[],
                            current_rules=dict(removal_reasons=[dict(rule="3b", title="Harassment")], public={}),
                            assess=dict(action="review", recommendation="approve", rule=None, why="A question about loot."),
                            decide=d.parse(plan(click=click, rule="none", why="Loot talk."), a.SECOND_GAME)).items():
        monkeypatch.setattr(a, name, AsyncMock(return_value=value))
    monkeypatch.setattr(a, "with_original_media", AsyncMock(side_effect=lambda raw, setups: raw))
    asyncio.run(a.enrich(p, Obj(setup_id=a.SECOND_GAME, reddit=reddit), Obj()))
    assert p.advice["agreed"] is agreed
    assert automatic.action(p) == ("approve" if agreed else None)
    assert automatic.action(p, automatic.WAIT_S) == "approve"


@pytest.mark.parametrize("first, second, filtered, removed", [
    ("remove", "1d", False, True), ("review", "unsure", True, True), ("review", "unsure", False, False)])
def test_an_account_post_two_checks_agree_on_reaches_the_automatic_step(monkeypatch, first, second, filtered, removed):
    from reddit_mod_from_discord.discord_ui import automatic, post_advice as a
    from test_automatic import post
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", a.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
    p = post(title="My account is locked", snippet="Support won't answer.", created_utc=time.time(), advice=None)
    reddit = Obj(review_state=AsyncMock(return_value=dict(body=p.snippet, is_self=True, removed_by_category="automod_filtered")),
                 review_item=lambda _: p)
    for name, value in dict(outage_advice=None, reserve_review=True, repeated_rule=None, reply_context=[],
                            current_rules=dict(removal_reasons=[dict(rule="1d", title="Path of Exile account issues")], public={}),
                            assess=dict(action=first, rule="1d", why="Their own account."),
                            decide=d.parse(plan(**(dict(rule="1d") if second == "1d" else dict(click="unsure", rule="none")),
                                                why="Their own account."), a.SECOND_GAME)).items():
        monkeypatch.setattr(a, name, AsyncMock(return_value=value))
    monkeypatch.setattr(a, "with_original_media", AsyncMock(side_effect=lambda raw, setups: raw))
    monkeypatch.setattr(a, "triggers", lambda _: ["AutoModerator · [Blocklist] Text (Ban/Account issues)"] if filtered else [])
    asyncio.run(a.enrich(p, Obj(setup_id=a.SECOND_GAME, reddit=reddit), Obj()))
    assert automatic.action(p) == ("1d" if removed else None)


@pytest.mark.parametrize("title, body, answer, target, asked", [
    ("FUCK YOU GGG!!! FUCK YOUR SERVERS!!!", "Fourth time I lost the trial.", .97, "community", True),
    ("Some streamer", "Honestly, screw that guy.", .9, "community", True),
    ("Some politician", "Honestly, screw that guy.", .9, "outsider", True),
    ("Fuck this boss", "Fuck Izaro and fuck my luck.", .03, "community", True),
    ("Which bow is best?", "Asking for a friend.", None, None, False)])
def test_a_post_that_curses_at_someone_comes_down(monkeypatch, title, body, answer, target, asked):
    from reddit_mod_from_discord.discord_ui import automatic, curses, post_advice as a
    from test_automatic import post
    monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", a.SECOND_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY", "sample")
    request = AsyncMock(return_value=dict(answers=[dict(type="predicate", name="curse", probability=answer),
                                                   dict(type="choice", name="target", choice=target)]))
    monkeypatch.setattr(curses, "request", request)
    p = post(title=title, snippet=body, created_utc=time.time(), advice=None)
    reddit = Obj(review_state=AsyncMock(return_value=dict(body=body, is_self=True, removed_by_category="automod_filtered")),
                 review_item=lambda _: p)
    for name, value in dict(outage_advice=None, reserve_review=True, repeated_rule=None, reply_context=[],
                            current_rules=dict(removal_reasons=[dict(rule="3b", title="Be Kind Rule")], public={}),
                            assess=dict(action="review", recommendation="approve", rule=None, why="Feedback."),
                            decide=d.parse(plan(click="approve", rule="none", why="Feedback."), a.SECOND_GAME)).items():
        monkeypatch.setattr(a, name, AsyncMock(return_value=value))
    monkeypatch.setattr(a, "with_original_media", AsyncMock(side_effect=lambda raw, setups: raw))
    asyncio.run(a.enrich(p, Obj(setup_id=a.SECOND_GAME, reddit=reddit), Obj()))
    assert bool(request.await_count) is asked
    assert automatic.action(p) == ("3b" if (answer or 0) > .5 and target == "community" else "approve")


@pytest.mark.parametrize("score,text,expected", [
    (.1, "What stupid network code!", "approve"), (.9, "What stupid developers!", "remove"), (.1, "This boss is retarded.", "remove")])
def test_rude_words_about_the_game_arent_a_removal(monkeypatch, score, text, expected):
    from unittest.mock import AsyncMock

    from reddit_mod_from_discord.discord_ui import post_advice
    monkeypatch.setattr(post_advice, "check_decision_from_post", AsyncMock(return_value=dict(people=score)))
    first = dict(action="remove", recommendation="remove", rule="3b", variant="inflammatory", why="Rude.")
    result = asyncio.run(post_advice.about_people("key", dict(title="Lag", body=text), first))
    assert result["recommendation"] == expected


@pytest.mark.parametrize("why,shown", [
    ("It’s about their own locked account. It doesn’t meet any exception for posts with 100 points or more.", "It’s about their own locked account."),
    ("The post is popular, with 1,092 upvotes.", "Nothing in it breaks a rule."),
    ("It points readers to a bow guide.", "It points readers to a bow guide."),
])
def test_a_reason_never_mentions_votes(why, shown):
    assert d.parse(plan(click="approve", rule="none", why=why), "pathofexile2")["why"] == shown
