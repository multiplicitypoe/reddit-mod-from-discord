"""Shared criteria and moderator-only recommendations on posts with citations."""
import asyncio
import json
from unittest.mock import AsyncMock

from reddit_mod_from_discord.discord_ui import post_advice as m


def post(**changes):
    facts = dict(community=m.SECOND_GAME, title="A slower campaign",
                 body="The first zone needs closer checkpoints. https://example.org/source",
                 rules=dict(removal_reasons=[dict(rule="8a")]), reports=[],
                 card_review=True, references=True, unseen_media=True,
                 triggers=["platform · Reputation Filter"])
    return dict(facts, **changes)


def test_one_scope_per_question_review():
    checks = m.checks_for(post(visual_help=True))
    for text in (m._BASE_PROMPT + m.CARD_POLICY, checks["simple"], checks["short_help"]):
        assert m.CRITERIA["focusedHelp"] in text
        assert m.CRITERIA["singleAnswer"] not in text
        assert "Exclude build advice" not in text
    assert m.CRITERIA["singleAnswer"] in m.PROMPT
    assert m.CRITERIA["focusedHelp"] not in m.PROMPT


def test_references_are_never_sent_as_images():
    raw = dict(is_self=True, nsfw=False, body=post()["body"]+'\n![img](abc1234567890)')
    assert m.has_references(raw)
    assert m.inline_images(raw, references=True) == ["https://i.redd.it/abc1234567890.png"]
    for extra in ("\n![img](bad)", "\n![video](xyz)", "\n![img](abc1234567890)"):
        assert not m.inline_images(dict(raw, body=raw["body"]+extra), references=True)
    for flags in (dict(nsfw=True), dict(is_video=True), dict(parent_id="t3_demo")):
        assert not m.has_references(dict(raw, **flags))


def reply(kind="feedback", excerpt="The first zone needs closer checkpoints."):
    data = dict(kind=kind, excerpt=excerpt, why="They explain why the long walk between checkpoints slows the campaign.")
    return AsyncMock(return_value=dict(choices=[dict(
        finish_reason="stop", message=dict(content=json.dumps(data)))]))


def test_approval_requires_a_real_passage_and_a_soft_hold():
    result = asyncio.run(m.reference_card(reply(), post(), [], None))
    assert result["action"] == "review" and result["recommendation"] == "approve"
    for change in (dict(reports=["moderation"]), dict(incomplete=True), dict(earlier_reports=True),
                   dict(creation_report=True), dict(claim_report=True), dict(triggers=["possible flaming"])):
        call = reply()
        assert not asyncio.run(m.reference_card(call, post(**change), [], None))
        call.assert_not_awaited()
    for call in (reply("other"), reply("depends"), reply(excerpt="Invented supporting quote"),
                 reply(excerpt="https://example.org/source"), AsyncMock(side_effect=TimeoutError())):
        assert not (asyncio.run(m.reference_card(call, post(), [], None)) or {}).get("recommendation")
    conflict = dict(action="review", rule="3b", quote="some cited words")
    assert asyncio.run(m.reference_card(reply(), post(), [], conflict)) is conflict


def test_help_requires_a_matching_rule():
    title = "How do I bind a shortcut?"
    result = asyncio.run(m.reference_card(reply("help", title), post(title=title), [], None))
    assert result["action"] == "review" and result["rule"] == "8a"
    assert result["recommendation"] == "remove" and result["variant"] == "short_help"
    facts = post(title=title, rules=dict(removal_reasons=[]))
    assert not asyncio.run(m.reference_card(reply("help", title), facts, [], None))


def test_uncited_tone_flag_still_gets_an_independent_read():
    uncertain = dict(action="review", rule="3b", why="Check the wording.")
    result = asyncio.run(m.reference_card(reply(), post(), [], uncertain))
    assert result["action"] == "review" and result["recommendation"] == "approve"
    for change in (dict(quote="a real passage"), dict(recommendation="remove"), dict(rule="1d")):
        cited = dict(uncertain, **change)
        call = reply()
        assert asyncio.run(m.reference_card(call, post(), [], cited)) == cited
        call.assert_not_awaited()


def test_a_busy_post_reported_as_misinformation_never_gets_a_blank_card():
    import asyncio
    from types import SimpleNamespace
    from reddit_mod_from_discord.discord_ui import post_advice
    p = SimpleNamespace(kind="submission", handled=False, held_by=None, user_reports=["Misinformation or misleading content"], mod_reports=[],
                        score=870, num_comments=114, advice=None, author="toad", action_log=[], reports_ignored=False, created_utc=0)
    asyncio.run(post_advice.enrich(p, SimpleNamespace(setup_id="pathofexile2"), None))
    assert "870 points" in p.advice["why"] and "recommendation" not in p.advice
