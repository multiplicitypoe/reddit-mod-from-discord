"""Decision support regressions. All examples are synthetic."""
import asyncio
from datetime import date, timedelta
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from reddit_mod_from_discord.discord_ui import mail_advice as mail, mail_history, post_advice as posts, post_rules
from reddit_mod_from_discord.discord_ui.mail_plan import clear_outcome, eligible_item


def test_native_crosspost_requires_exact_parent_and_public_text():
    raw=dict(name="t3_local",parent_id="t3_parent",subreddit=posts.FIRST_GAME)
    source=dict(community="ExampleBuilds",id="t3_parent",title="Which weapon?",
                body="Playing Path of Exile 2 for the first time.",media=True)
    client=Obj(crosspost_context=AsyncMock(return_value=source))
    original=asyncio.run(posts.original_post(raw,[],client))
    client.crosspost_context.assert_awaited_once_with("t3_local")
    assert original["unseen_media"] and original["body"]==source["body"]
    client.crosspost_context.return_value=dict(source,id="t3_stale")
    assert asyncio.run(posts.original_post(raw,[],client)) is None
    facts=dict(community=posts.FIRST_GAME,title="Any advice?",body="",original=original,
               rules=dict(removal_reasons=[dict(rule="4")]),reports=["wrong game"],unseen_media=True,incomplete=False)
    plan=dict(rule="4",action="remove",why="The original is about the second game.",quote="Path of Exile 2")
    def check(sequel):
        values=dict(sequel=sequel,scope=.01,account=.01)
        return posts.choose(facts,plan,[dict(type="predicate",name=k,probability=values.get(k,.99))
                                        for k in posts.checks_for(facts)])
    strong=check(.99)
    assert strong["action"]=="review" and strong["recommendation"]=="remove" and strong["redirect"]
    weak=check(.15)
    assert "recommendation" not in weak
    def scoped(prob):
        call=AsyncMock(return_value=dict(answers=[dict(type="predicate",name=k,probability=prob)
                                                   for k in ("exclusive","evidence")]))
        result=asyncio.run(posts.game_scope(call,facts))
        assert "ExampleBuilds" not in str(call.await_args) and "wrong game" not in str(call.await_args)
        return result
    assert scoped(.99)["recommendation"]=="remove"
    assert scoped(.01) is None
    facts["incomplete"]=True
    assert "recommendation" not in check(.99) and scoped(.99) is None
    facts["incomplete"]=False
    facts["original"].update(community=posts.SECOND_GAME,body="Can I sustain T16 waystones?")
    assert "just this copy" in scoped(.99)["why"]
    facts["body"]=facts.pop("original")["body"]
    assert "Waystones" in scoped(.99)["why"] and "just this copy" not in scoped(.99)["why"]
    assert scoped(.01) is None


def test_covered_reports_and_prohibited_tool_are_advisory():
    facts=dict(community=posts.SECOND_GAME,title="Game settings",body="Can I use a cheat to reveal hidden doors?",
               reports=["spam","terms of use"],rules=dict(removal_reasons=[dict(rule="1")]),
               unseen_media=False,incomplete=False)
    def decide(plan,covered):
        scores=dict(account=.01,cheat=.1,accusation=.01,inflammatory=.01,scope=.01,covered=covered)
        return posts.choose(facts,plan,[dict(type="predicate",name=k,probability=scores.get(k,.99))
                                        for k in posts.checks_for(facts)])
    plan=dict(action="remove",rule="1",quote="a cheat to reveal hidden doors",why="They’re asking for a cheat.")
    r=decide(plan,.99)
    assert "1" in posts.KEYS and r["action"]=="review" and r["recommendation"]=="remove"
    assert "recommendation" not in decide(plan,.1)
    facts["body"]="Where is the built-in setting?"
    keep=dict(action="approve",rule="none",why="They are asking about a built-in setting.",quote="")
    r=decide(keep,.99)
    assert r["why"]==keep["why"] and r["action"]=="review" and r["recommendation"]=="approve"
    assert "recommendation" not in decide(keep,.1)


def case():
    return dict(id="abcd",canReply=True,community=posts.SECOND_GAME,member="Example",subject="Please review",
        messages=[dict(mod=False,text="Does my draft fit Rule 11?"),dict(mod=False,text="Can you approve it?")],
        context=[dict(id="t3_xyz",label="Currency conversion",linked=True,status="removed",
                      excerpt="x"*1300,restorable=True,filter="Example filter")])


def test_mail_reads_the_full_verified_submission_and_checks_other_rules(monkeypatch):
    t=case()
    raw=dict(name="t3_xyz",title="Currency conversion",author="Example",subreddit=posts.SECOND_GAME,
             body="x"*1300+" My account was locked. u/Example")
    api=Obj(review_state=AsyncMock(return_value=raw))
    runtime=Obj(reddit=api,setup_id=posts.SECOND_GAME)
    policy=dict(rule="1d",title="Account issues",policy="Direct personal account disputes to support.")
    catalog=dict(public={},removal_reasons=[policy])
    monkeypatch.setattr(post_rules,"current_rules",AsyncMock(return_value=catalog))
    facts=asyncio.run(mail.submission_evidence(runtime,t,[]))
    assert "locked" in facts["items"][0]["excerpt"] and "Example" not in facts["items"][0]["excerpt"]
    async def send(session,method,payload):
        return dict(choices=[dict(finish_reason="stop",message=dict(content='{"keys":[]}'))])
    monkeypatch.setattr(mail,"request",send)
    result=asyncio.run(mail.add_policies(None,facts,catalog))
    assert result["removal_policies"]==[policy]
    wrong=dict(action="restore",why="The translation is fine.",reply="We put it back.")
    def judge(answer):
        return mail.with_options(t,mail.choose(t,wrong,dict(account=.99,account_answer=answer)))
    chosen=judge(.99)
    assert chosen.close and not chosen.post and "Rule 1d" in chosen.draft
    assert not judge(.05).close
    raw["author"]="SomeoneElse"
    assert "locked" not in asyncio.run(mail.submission_evidence(runtime,t,[]))["items"][0]["excerpt"]


def test_support_reply_can_survive_missing_repost_check_without_restore():
    t=case()
    t.update(single=True)
    t["context"][0].update(filter="[Warning] Network issues: lag",restoreBlock="unavailable")
    assert not eligible_item(t) and not clear_outcome(t)
    plan=mail.choose(t,dict(action="network_help",why="Personal lag",reply=""),
                     dict(network_help=.98,grounded=.98,reply=.98,resolve=.98))
    assert "Questions Thread" in plan.draft and not plan.post and plan.close
    t["context"][0]["filter"]="Other"
    assert clear_outcome(t) and not eligible_item(t)


def test_active_notice_date_takes_precedence_over_earlier_temporary_bans(monkeypatch):
    today=date.today()-timedelta(days=3)
    t=case()
    t.update(context=[],banKey="a"*24,appealInfo=dict(banned=True,permanent=True,reason="Rule 3"),
             prior=[dict(id="old",duration="3d",sub=posts.SECOND_GAME,repeat=False)],
             messages=[dict(mod=True,date=today.isoformat()+"T13:00:00+0000",
                       text=f"Hello,\nYou have been permanently banned from participating in [/r/{posts.SECOND_GAME}]. You can appeal after a year."),
                       dict(mod=False,text="Can I return early?")])
    runtime=Obj(settings=Obj(reddit_subreddit=posts.SECOND_GAME))
    check=AsyncMock(return_value=dict(early=.99))
    monkeypatch.setattr(mail,"check_decision",check)
    plan=asyncio.run(mail.return_plan(runtime,t,"fake"))
    assert plan.close and not plan.overturn and str(today.year+1) in plan.draft
    check.return_value=dict(early=.1)
    assert not asyncio.run(mail.return_plan(runtime,t,"fake"))
    t["messages"][0]["mod"]=False
    assert not asyncio.run(mail_history.return_terms(runtime,t))


def test_exchange_is_separate_from_a_reward_problem():
    facts=dict(community=posts.SECOND_GAME,title="Rewards",body="Please send me your invite codes.",
               reports=["spam","terms"],rules=dict(removal_reasons=[dict(rule="8")]),
               unseen_media=True,incomplete=False)
    plan=dict(action="remove",rule="8",quote=facts["body"],why="They want codes.")
    def check(exchange):
        scores=dict(exchange=exchange,covered=.3,scope=.01,inflammatory=.01,accusation=.01)
        return posts.choose(facts,plan,[dict(type="predicate",name=k,probability=scores.get(k,.99))
                                        for k in posts.checks_for(facts)])
    assert check(.99)["variant"]=="referral"
    facts["body"]="I sent my friend a code but my reward is missing."
    plan.update(quote=facts["body"])
    assert not check(.01).get("recommendation")


def test_participation_lookup_only_for_promotion():
    api=Obj(_call=AsyncMock(return_value={"sample":{"other_threads_in_sample":4}}))
    assert not asyncio.run(post_rules.participation(api,"t3_sample",[dict(rule="1d")]))
    api._call.assert_not_called()
    result=asyncio.run(post_rules.participation(api,"t3_sample",[dict(rule="9d")]))
    assert result["participation"]["other_threads_in_sample"]==4
    api._call.assert_awaited_once_with("participation",id="t3_sample")


def test_review_capacity_stays_within_the_enabled_pair(tmp_path, monkeypatch):
    from reddit_mod_from_discord.store import BotStore

    async def run():
        store = BotStore(str(tmp_path / "reviews.db"))
        await store.connect()
        try:
            a, b = posts.FIRST_GAME, posts.SECOND_GAME
            monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", b)
            for _ in range(5):
                assert await posts.reserve_review(store, b, "post", 5)
            assert not await posts.reserve_review(store, b, "post", 5)
            monkeypatch.setenv("DISCUSSION_EVIDENCE_SETUPS", f"{a},{b}")
            for _ in range(4):
                assert await posts.reserve_review(store, b, "post", 5)
            assert not await posts.reserve_review(store, b, "post", 5)
            assert await posts.reserve_review(store, a, "post", 5)
            assert not await posts.reserve_review(store, a, "post", 5)
            assert await posts.reserve_review(store, b, "context", 5)
        finally:
            await store.close()
    asyncio.run(run())


def test_hidden_information_check_distinguishes_tools_from_settings():
    fallback = dict(action="review", rule=None, why="Ambiguous")
    facts = dict(title="Map tools", body="Is there a mod to reveal hidden doors? Is it allowed?",
                 reports=["spam"], triggers=["ban"])
    def decide(request, hidden):
        call = AsyncMock(return_value=dict(answers=[
            dict(type="predicate", name="request", probability=request),
            dict(type="predicate", name="hidden", probability=hidden)]))
        result = asyncio.run(posts.tool_request(call, facts, fallback))
        assert "spam" not in call.await_args.kwargs["input"][0]["content"]
        return result
    plan = decide(.99,.99)
    assert (plan["action"], plan["rule"], plan["recommendation"]) == ("review","1","remove")
    assert decide(.01,.99) == fallback
    assert decide(.99,.01) == fallback


def test_game_screenshot_on_native_posts_and_verified_crossposts():
    url="https://i.redd.it/fixture.png"
    raw=dict(url=url,nsfw=False,is_self=False,gallery_urls=[url])
    facts=dict(community=posts.FIRST_GAME,title="An unexpected boss",body="",
               rules=dict(removal_reasons=[dict(rule="4")]))
    assert posts.game_screenshot(raw,facts)==url
    for update in (dict(nsfw=True),dict(is_video=True),dict(url="https://example.org/x.jpg"),
                   dict(gallery_urls=[url,url]),dict(parent_id="t3_other"),dict(body="![img]")):
        assert not posts.game_screenshot(dict(raw,**update),facts)
    raw["parent_id"]="t3_source"
    facts["original"]=dict(community=posts.SECOND_GAME,title="A boss fight",body="At last")
    facts["game_image"]=posts.game_screenshot(raw,facts)
    assert facts["game_image"]==url

    def read(**scores):
        call=AsyncMock(return_value=dict(answers=[dict(type="predicate",name=k,probability=v)
                                                for k,v in scores.items()]))
        result=asyncio.run(posts.game_scope(call,facts))
        content=call.await_args.kwargs["input"][0]["content"]
        assert content[1]==dict(type="input_image",image_url=url,detail="high")
        assert "At last" in content[0]["text"] and "An unexpected boss" in content[0]["text"]
        return result

    plan=read(evidence=.99,exclusive=.99,first_game=0)
    assert plan["action"]=="review" and plan["recommendation"]=="remove" and plan["image_reviewed"]
    assert not read(evidence=.99,exclusive=.99,first_game=.99)
    assert not read(evidence=.99,exclusive=.01,first_game=0)
    assert not read(evidence=.99,exclusive=.99)
    assert not read(evidence=.5,exclusive=.99,first_game=.01)
