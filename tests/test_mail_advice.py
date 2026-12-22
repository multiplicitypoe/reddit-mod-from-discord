import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

from reddit_mod_from_discord.discord_ui import mail_advice as m
from reddit_mod_from_discord.store import BotStore
from reddit_mod_from_discord.discord_ui.post_advice import FIRST_GAME, SECOND_GAME


def sample():
    return dict(canReply=True,single=True,subject="Removed post",member="ExampleGuest",messages=[
        dict(mod=False,text="It explains the new garden. Contact me at nobody@example.invalid or u/ExampleGuest. "
             "See https://example.invalid/abc and 555-123-4567")],
        context=[dict(id="t3_xyz",label="How to grow a new tree",status="removed",restorable=True,
                      linked=True,excerpt="Say hi to ExampleGuest",filter="Plant type")])

def response(action="restore"):
    return dict(action=action,why="The rule allows tips.",reply="The filter missed your tip. It’s back up.")

def test_evidence_and_action_limits():
    t=sample()
    t["context"][0]["private"]="not visible"
    clean=m.evidence(t,[])
    assert "restore" in clean["allowed"]
    for text in ["ExampleGuest","555","example.invalid","not visible","t3_xyz"]:
        assert text not in str(clean)
    for change in (dict(restorable=False),dict(filter=None),dict(status="approved")):
        other=dict(t,context=[{**t["context"][0],**change}])
        assert "restore" not in m.evidence(other,[])["allowed"]
    assert "restore" not in m.evidence(dict(t,context=t["context"]*2),[])["allowed"]
    for change in (dict(action="ban"),dict(post="other"),dict(reply="@everyone"),dict(reply="https://example.invalid")):
        with pytest.raises(ValueError):
            m.check_proposal({**response(),**change},clean["allowed"])


def test_independent_review():
    checks=dict(grounded=.99,reply=.99,resolve=.99)
    for k in checks:
        p=m.choose(sample(),response(),{**checks,k:.2})
        assert p.manual and not p.close and p.draft != response()["reply"]
    plan=m.choose(sample(),response(),checks)
    assert plan.post=="t3_xyz" and "redd.it/xyz" in plan.draft
    assert not m.choose(sample(),response("clarify"),checks).close
    assert not m.choose(sample(),response("review"),checks).close


def test_api_checks_and_refusals(monkeypatch):
    import json
    async def run():
        facts=m.evidence(sample(),[])
        a=dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(response())))])
        answers=[dict(name=k,type="predicate",probability=.98) for k in m.QUESTIONS]
        answers.append(dict(name="superseded",type="predicate",probability=.01))
        req=AsyncMock(side_effect=[a,dict(answers=answers)])
        monkeypatch.setattr(m,"request",req)
        result,probs=await m.assess("unused",facts)
        assert probs["resolve"]==.98 and result["action"]==response()["action"]
        assert result["reply"].startswith(("Hey!", "Hi!")) and result["reply"].endswith(response()["reply"])
        sent=json.loads(req.await_args_list[1].args[2]["input"][0]["content"])
        assert sent["proposal"]==result
        assert req.await_args_list[0].args[2]["store"] is False
        assert req.await_args_list[1].args[1]=="decisions"
        for bad in (answers[:-1],answers[::-1],[dict(x,probability=float("nan")) for x in answers]):
            req.side_effect=[a,dict(answers=bad)]
            with pytest.raises(ValueError):
                await m.assess("unused",facts)
    asyncio.run(run())


def test_cap_survives_restart_and_declines_fail_opening_actions(tmp_path,monkeypatch):
    async def run():
        store=BotStore(str(tmp_path/"cases.db"))
        await store.connect()
        assert sum(await asyncio.gather(*(store.reserve_advice("s",2) for _ in range(5))))==2
        await store.close()
        await store.connect()
        try:
            assert not await store.reserve_advice("s",2)
            monkeypatch.setenv("MAIL_ADVICE_SETUPS","other")
            monkeypatch.setenv("MAIL_ADVICE_KEY","unused")
            assess=AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(m,"assess",assess)
            rt=Obj(setup_id="untouched",reddit=Obj(_call=AsyncMock(return_value=dict(rules=[dict(short_name="No spam")]))))
            assert (await m.recommend(rt,store,sample())).manual
            assess.assert_not_awaited()
            rt.setup_id="other"
            assert (await m.recommend(rt,store,sample())).manual
            assess.assert_awaited_once()
        finally:
            await store.close()
    asyncio.run(run())


def test_no_new_reply_when_case_changes_during_read(monkeypatch):
    from reddit_mod_from_discord.discord_ui import mail_cards as ui
    async def run():
        rt=Obj(settings=Obj(reddit_subreddit="example",reddit_mod_accounts={42:"ExampleMod"}),
               allowed_role_ids={7},setup_id="s",reddit=Obj(open_mail=AsyncMock(side_effect=[
                  dict(sample(),id="abc",revision="1/1/xyz"),dict(sample(),revision="2/2/def")])))
        guild=Obj(owner_id=42,fetch_member=AsyncMock(return_value=Obj(roles=[Obj(id=7)])))
        cards=ui.MailCards(Obj(store=Obj(),user=Obj(id=43)))
        monkeypatch.setattr(ui,"private_inbox",AsyncMock(return_value=True))
        monkeypatch.setattr(ui,"recommend",AsyncMock(return_value=ui.Plan("why","draft",close=True)))
        assert await cards.content(rt,guild,None,"abc","xyz",None) is None
    asyncio.run(run())


def test_local_only_account_check_and_independent_restoration(monkeypatch):
    thread=sample()
    item=thread["context"][0]
    item["filter"] = "Example ban evasion match"
    monkeypatch.setenv("MAIL_ADVICE_SETUPS", "s")
    monkeypatch.setenv("MAIL_ADVICE_KEY", "test")
    store = AsyncMock()
    result = asyncio.run(m.recommend(Obj(setup_id="s"), store, thread))
    store.reserve_advice.assert_not_awaited()
    assert not result.post and result.archive_first and result.draft is None
    with pytest.raises(ValueError):
        m.evidence(thread, [])
    with pytest.raises(ValueError):
        m.check_proposal(
            dict(action="answer", why="Example", reply="A ban evasion flag."),
            ["answer"],
        )
    checks = dict(grounded=0.98, reply=0.98, resolve=0.98, mistaken=0.95)
    plan = m.choose(sample(), response("answer"), checks)
    assert plan.post == "t3_xyz" and plan.manual
    item["filter"] = "Ordinary example"
    item["restorable"] = False
    assert m.choose(thread, response("answer"), checks).post is None


def test_one_eligible_match_keeps_approval_distinct_from_the_ordinary_reply():
    from reddit_mod_from_discord.discord_ui import mail_cards as ui

    async def run():
        t = sample()
        normal = m.Plan("Check the details.", "How did you measure it?")
        plan = m.with_options(t, normal)
        assert plan.manual and plan.post == "t3_xyz"
        assert plan.other_reply == normal.draft and plan.draft.endswith("https://redd.it/xyz")
        embed, draft = ui.inbox_embed("example", t, None, plan)
        assert ui.alternative(Obj(embeds=[embed])) == normal.draft
        assert draft != normal.draft
        row = dict(answered=False, revision="time/1/event", suggestion=draft, decision=ui.binding(t,plan))
        cards = ui.MailCards(Obj())
        buttons = cards.stored_view("abc", row, embed).children
        labels = {getattr(b,"item",b).label for b in buttons}
        assert {"Reply","Reply + close","Approve + reply + close"} <= labels
        assert "Approve only" not in labels
        t["context"][0]["status"]="approved"
        assert m.with_options(t, normal) == normal

    asyncio.run(run())

def test_ban_reason_request_needs_verified_notice():
    t=sample()
    t.update(subject="Temporary ban", context=[], appealInfo=dict(banned=True,permanent=False),
             messages=[dict(mod=False,text="Can you explain the decision? I did not see a reason.")])
    assert m.clear_outcome(t).draft is None
    t["banNotice"]=dict(id="abc",days=3,conduct=False,examples=False)
    assert m.clear_outcome(t).draft is None
    t["banNotice"].update(conduct=True, examples=True)
    plan=m.clear_outcome(t)
    assert "3-day" in plan.draft and "examples" in plan.draft and plan.close
    t["messages"][0]["text"]="Can you explain and reconsider the decision?"
    assert m.clear_outcome(t) is None


def test_member_finds_ban_in_requests_without_a_team_reply():
    t=sample()
    t.update(subject="Ban question",context=[],appealInfo=dict(banned=True,permanent=False,until="2030-01-01"),
             banNotice=dict(id="abc",days=2), messages=[
                 dict(mod=False,text="Can you explain the ban?"),
                 dict(mod=False,text="Found it in my message requests. Fair enough.")])
    assert m.clear_outcome(t).archive_first
    t["messages"][-1]["text"]+=" Could you review the ban anyway?"
    assert not getattr(m.clear_outcome(t),"archive_first",False)


def test_only_promote_close_when_member_is_done():
    t=sample()
    t.update(context=[], messages=[dict(mod=False,text="Where is that option?"),
                                   dict(mod=False,text="I figured it out. All sorted.")])
    checks=dict(grounded=.95,reply=.91,resolve=.95,acknowledged=.97)
    proposal=dict(action="answer",why="They found the control.",reply="Glad you found it!")
    assert m.choose(t,proposal,checks).archive_first
    assert not m.choose(t,proposal,dict(checks,acknowledged=.6)).archive_first
    t["messages"][-1]["text"]+=" Can you help with another issue?"
    assert not m.choose(t,proposal,checks).archive_first


def test_link_from_other_account_is_context_not_authority():
    t=sample()
    t["context"][0].update(linked=True,differentAuthor=True)
    facts=m.evidence(t,[])
    assert facts["items"][0]["different_author"]
    assert facts["items"][0]["excerpt"]
    assert "restore" not in facts["allowed"]
    assert not m.eligible_item(t)
    assert not m.plan_for(t).draft


def test_other_author_can_receive_edit_guidance_without_deciding_removal():
    t=sample()
    t["context"][0].update(differentAuthor=True)
    facts=m.evidence(t,[])
    assert set(facts["allowed"])=={"answer","clarify","review"}
    assert m.instructions_for(facts)!=m.instructions_for(m.evidence(sample(),[]))
    p=dict(action="clarify",why="The guide needs a planting date.",reply="Could you add when to plant it?")
    plan=m.choose(t,p,dict(grounded=.98,reply=.99,resolve=.01))
    assert plan.draft==p["reply"] and not plan.close and not plan.post


def test_greet_first_personal_reply_without_restarting_a_conversation():
    t=sample()
    t["messages"].insert(0,dict(mod=True,text="Automatic notice"))
    t["messages"].append(dict(mod=False,text="Just checking"))
    p=m.Plan("note","Could you share the date?",other_reply="Hi! Thanks for checking.")
    first=m.addressed(t,p)
    assert first.draft.startswith(("Hi!","Hey!"))
    assert first.other_reply.count("!") == 1
    assert first==m.addressed(t,first)
    t["messages"]+=[dict(mod=True,text="Can you share the month?"),dict(mod=False,text="May")]
    follow=m.addressed(t,first)
    assert follow.draft==p.draft and follow.other_reply=="Thanks for checking."
    assert m.addressed(t,m.Plan("manual")).draft is None


def test_both_approval_paths_keep_the_post_link_and_dont_rewrite_mod_notes():
    t=sample()
    choice=m.Plan("Private checklist","Could you clarify?",close=False)
    p=m.addressed(t,m.with_options(t,choice))
    assert p.draft.startswith(("Hi!","Hey!")) and p.draft.endswith("https://redd.it/xyz")
    assert p.other_reply.startswith(("Hi!","Hey!")) and p.why==choice.why


def test_answer_the_follow_up_without_reopening_an_appeal():
    initial = {"items": [], "first_reply": True}
    assert m.FOLLOWUP not in m.instructions_for(initial)
    for items in [[], [{"different_author": True}]]:
        prompt = m.instructions_for(dict(initial, first_reply=False, items=items))
        assert m.FOLLOWUP in prompt
        assert ("link is usable" in prompt) == bool(items)


def test_followup_cannot_claim_a_new_action(monkeypatch):
    answer = dict(action="answer",why="They asked for clarification.",reply="Original")
    async def rewrite(text):
        monkeypatch.setattr(m, "request", AsyncMock(return_value={"choices":[
            {"finish_reason":"stop","message":{"content":text}}]}))
        return await m.clarify(None, {"messages": [],"allowed":["answer"]},answer)
    assert asyncio.run(rewrite("We've unbanned you and reopened the discussion."))==answer
    assert asyncio.run(rewrite("SKIP"))==answer
    body="If I asked for help and got that reply, I'd feel brushed off."
    assert asyncio.run(rewrite(body))==dict(answer,reply=body)


def test_a_followup_about_local_visibility_checks_recent_history_without_exposing_it(monkeypatch):
    from reddit_mod_from_discord.discord_ui.mail import add_history
    t=sample()
    t['context']=[]
    t['messages']=[dict(mod=False,text="None of my comments show up."),
                   dict(mod=True,text="Reddit is filtering those. Use another account."),
                   dict(mod=False,text="That doesn't seem right.")]
    t["visibilitySample"]=[dict(id="t1_a",path="/r/example/comments/x/demo/a/"),
                           dict(id="t1_b",path="/r/example/comments/x/demo/b/")]
    history=["2026 UTC - u/AutoModerator: removecomment [modlog] (example ban evasion rule)"]
    store=Obj(list_modlog_entries=AsyncMock(return_value=history), reserve_advice=AsyncMock())
    asyncio.run(add_history(store,"s",t))
    result=asyncio.run(m.recommend(Obj(setup_id="s"),store,t))
    assert "2 of 2" in result.why and "ban-evasion" in result.why
    assert result.draft is None and result.archive_first
    from reddit_mod_from_discord.discord_ui.mail_cards import binding, MailCards
    tag=binding(t,result)
    t['visibilitySample'].reverse()
    asyncio.run(add_history(store,"s",t))
    assert binding(t,result)==tag
    async def controls():
        view=MailCards(Obj()).view(plan=result,tag="a"*20)
        return [getattr(c,"item",c).label for c in view.children]
    assert asyncio.run(controls())==["Close only","Custom reply","Private note","Note + close","Conversation"]
    assert not result.post and not result.close
    store.reserve_advice.assert_not_awaited()
    history.append("2026 UTC - u/ExampleMod: approvecomment [modlog]")
    asyncio.run(add_history(store,"s",t))
    assert not m.restricted(t)

@pytest.mark.parametrize("text", ["We need to investigate this.", "We'll check the source.", "I’ll look into it."])
def test_unresolved_work_is_not_a_reply(text):
    with pytest.raises(ValueError):
        m.check_proposal(dict(action="answer",why="Details missing",reply=text), ["answer"])
    specific=dict(action="clarify",why="The date is missing.",reply="Could you share the date?")
    assert m.check_proposal(specific, ["clarify"])==specific


def test_a_test_message_does_not_demonstrate_improved_conduct():
    t=sample()
    t.update(accountRules=["conduct"],examples={"t1_a":"Testing!"})
    plan=m.clear_outcome(t)
    assert "won’t wear off" in plan.why and not plan.draft and not plan.post
    t["examples"]["t1_a"]="A legitimate question about a test."
    assert m.clear_outcome(t).why==plan.why


def test_an_approval_does_not_answer_a_different_question():
    t = sample()
    t["messages"][0]["text"] = "What should I change before I post the updated guide?"
    t["context"][0].update(status="approved", history="AutoModerator removed → approved")
    for linked in [True,False]:
        t["context"][0]["linked"]=linked
        assert m.clear_outcome(t) is None
        assert not m.plan_for(t).draft
        assert not m.plan_for(t).close
    assert m.plan_for(t,just_approved="t3_xyz").draft
    assert not m.plan_for(dict(t,accountRules=["conduct"]),just_approved="t3_xyz").draft


def test_a_replacement_never_promotes_restoring_the_old_copy():
    from reddit_mod_from_discord.discord_ui.mail_cards import MailCards
    t=sample()
    t["messages"].append(dict(mod=False,text="I posted a replacement instead."))
    checks=dict(grounded=.98,reply=.98,resolve=.97,superseded=.95,mistaken=.99)
    for action in ("restore","answer"):
        plan=m.with_options(t,m.choose(t,response(action),checks))
        assert plan.superseded and not plan.post and not plan.close and not plan.draft
        async def render():
            view=MailCards(Obj()).view(plan=plan,tag="a"*20)
            assert all("Approve" not in str(getattr(getattr(b,"item",b),"label","")) for b in view.children)
        asyncio.run(render())
    done=m.choose(t,dict(action="answer",reply="Thanks!",why="They replaced it."),dict(checks,acknowledged=.95))
    assert done.archive_first and not done.post
    checks["superseded"]=.05
    assert m.choose(t,response(),checks).post


def test_keep_request_and_last_answer_when_there_are_many_updates():
    t=sample()
    t["messages"]=[dict(mod=False,text="First question"),dict(mod=True,text="Earlier reply")]
    t["messages"].extend(dict(mod=False,text=f"Update {i}") for i in range(11))
    evidence=m.evidence(t,[])
    assert evidence["omitted_messages"]==5
    assert [m["body"] for m in evidence["messages"]]==["First question","Earlier reply"]+[f"Update {i}" for i in range(5,11)]


def test_support_redirect_groups_two_versions_without_merging_items():
    from reddit_mod_from_discord.discord_ui.mail_cards import inbox_embed,binding
    t=sample()
    t["community"]=SECOND_GAME
    t["messages"][0]["text"]="I tried the guide. "+"My connection drops. "*35+"Where can I ask other players?"
    t["context"]=[dict(id="t3_"+key,linked=False,status="removed",label="Network problems",excerpt=key,
                       filter="[Warning] Network issues: lag",restorable=True) for key in ["first","second"]]
    p=dict(action="network_help",why="Both posts ask for help.",reply="Check the guide again.")
    checks=dict(grounded=.94,reply=.98,resolve=.97,network_help=.99)
    assert "network_help" in m.evidence(t,[])["allowed"]
    plan=m.addressed(t,m.with_options(t,m.choose(t,p,checks)))
    assert plan.close and not plan.post and plan.draft.startswith("Hey!")
    assert "Questions Thread" in plan.draft and "pathofexile2.com/support" in plan.draft
    assert "guide" not in plan.draft
    e,_=inbox_embed(SECOND_GAME,t,None,plan)
    assert "Where can I ask" in e.description and "I tried the guide" in e.description
    assert "redd.it/first" in e.fields[0].value and "redd.it/second" in e.fields[0].value
    assert "both removed" in e.fields[0].name
    assert not m.choose(t,p,dict(checks,network_help=.1)).close
    assert not m.choose(t,p,dict(checks,resolve=.1)).close
    before=binding(t,plan)
    t["context"][0]["label"]="Network of routes"
    assert "network_help" not in m.evidence(t,[])["allowed"]
    assert before!=binding(t,plan)
    t["context"]=t["context"][:1]
    assert m.choose(t,response(),dict(checks,network_help=.01)).post=="t3_first"
    t["context"][0]["differentAuthor"]=True
    assert "network_help" not in m.evidence(t,[])["allowed"]


def test_appeal_challenging_scope_is_not_a_ban_notice_lookup():
    t = sample()
    t.update(subject="Permanent ban", context=[],
             appealInfo=dict(banned=True, permanent=True,
                             reason="Rule 3. Past bans on related subreddits. Examples of comments: private_detail"),
             messages=[dict(mod=False, text="Can someone review the reason? My complaint was about gameplay.")])
    assert m.clear_outcome(t) is None
    signals = m.evidence(t, [])
    assert signals["ban_state"]["conduct"] and signals["ban_state"]["related_history"]
    assert "private_detail" not in str(signals)
    fallback = m.plan_for(t)
    assert "Rule 3" in fallback.why and "length" in fallback.why
    assert not fallback.close and not fallback.draft
    t["appealInfo"]["permanent"] = False
    assert m.clear_outcome(t) is None


def test_paired_inboxes_share_capacity_without_starving_the_quieter_sub(tmp_path):
    async def run():
        store=BotStore(str(tmp_path/"pair.db"))
        await store.connect()
        try:
            a,b=FIRST_GAME,SECOND_GAME
            for _ in range(5):
                assert await store.reserve_advice(b,5)
            assert not await store.reserve_advice(b,5)
            for _ in range(4):
                assert await store.reserve_advice(b,5,partner=a)
            assert not await store.reserve_advice(b,5,partner=a)
            assert await store.reserve_advice("post:"+b,1)
            assert sum(await asyncio.gather(*(store.reserve_advice(a,5,partner=b) for _ in range(4))))==1
            await store.close()
            await store.connect()
            assert not await store.reserve_advice(a,5,partner=b)
        finally:
            await store.close()
    asyncio.run(run())


def test_exhausted_inbox_has_an_honest_fallback(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_SETUPS",f"{FIRST_GAME},{SECOND_GAME}")
    monkeypatch.setenv("MAIL_ADVICE_KEY","unused")
    store=Obj(reserve_advice=AsyncMock(return_value=False))
    rt=Obj(setup_id=SECOND_GAME,reddit=Obj(_call=AsyncMock()))
    t=dict(canReply=True,context=[],messages=[dict(mod=True,text="How can we help?"),
                                                 dict(mod=False,text="How does this work?")])
    plan=asyncio.run(m.recommend(rt,store,t,live=True))
    store.reserve_advice.assert_awaited_once_with(SECOND_GAME,partner=FIRST_GAME)
    rt.reddit._call.assert_not_awaited()
    assert "Daily draft limit" in plan.why and not plan.draft and not plan.post


def test_replay_cannot_use_live_inbox_reservations(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_SETUPS","sample")
    monkeypatch.setenv("MAIL_ADVICE_KEY","unused")
    store=Obj(reserve_advice=AsyncMock(return_value=False))
    rt=Obj(setup_id="sample",reddit=Obj(_call=AsyncMock()))
    asyncio.run(m.recommend(rt,store,sample()))
    store.reserve_advice.assert_awaited_once_with("replay:sample",limit=30)
    rt.reddit._call.assert_not_awaited()


def test_numbered_community_rules_reach_both_readers():
    rules=[dict(short_name="Gardening"),dict(short_name="Recipes")]
    assert m.evidence(sample(),rules)["rules"][1].startswith("Rule 2. Recipes")


def test_withdrawal_does_not_invite_another_denial(monkeypatch):
    import json
    t=dict(sample(),context=[],single=False,appealInfo=dict(banned=True,permanent=True),
           messages=[dict(mod=False,text="May I appeal?"),
                     dict(mod=True,text="We declined based on your recent reply."),
                     dict(mod=False,text="Did you read what they were defending?"),
                     dict(mod=False,text="Forget it. I'm withdrawing the appeal.")])
    async def request(session,method,payload):
        if method=="chat/completions":
            proposal=dict(action="answer",why="They withdrew.",reply="The decision stands.")
            return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(proposal)))])
        return dict(answers=[dict(name=q["name"],type="predicate",
                    probability=.01 if q["name"] in ("outstanding","pushback") else .98) for q in payload["questions"]])
    monkeypatch.setattr(m,"request",request)
    proposal,checks=asyncio.run(m.assess("unused",m.evidence(t,[])))
    plan=m.choose(t,proposal,checks)
    assert plan.archive_first and not plan.draft and not plan.overturn and "quote" in plan.why
    assert "quote" not in m.choose(t,proposal,dict(checks,disputed_context=.01)).why
    assert "prejudice" in m.choose(t,proposal,dict(checks,pushback=.97)).why
    assert not m.choose(t,proposal,dict(checks,outstanding=.95)).archive_first
    for change in (dict(outstanding=.91),dict(withdrawn=.35)):
        check=dict(checks,acknowledged=.1,**change)
        assert not m.choose(t,proposal,check).archive_first
    t["messages"][-1]["text"]+=" Can you still check the other removal?"
    assert not m.choose(t,proposal,checks).archive_first


def test_application_and_followup_stay_with_moderators(monkeypatch):
    from reddit_mod_from_discord.discord_ui import mail_sources
    monkeypatch.setattr(m, "_suggest", AsyncMock(side_effect=AssertionError("unexpected review")))
    for sub in (FIRST_GAME, SECOND_GAME):
        thread = sample()
        thread.update(subject="[Apply] Mod Application", community=sub)
        thread["messages"][0]["text"] = "How would you handle a personal attack? https://redd.it/example"
        for live in (False, True):
            asyncio.run(mail_sources.gather(None, None, thread))
            plan = asyncio.run(m.recommend(Obj(setup_id=sub), None, thread, live=live))
            assert plan.why.startswith("Mod application")
            assert not (plan.draft or plan.post or plan.close or plan.archive_first or plan.overturn)
            thread["messages"].extend([dict(mod=True, text="Thanks!"), dict(mod=False, text="All good!")])
    assert not m.moderator_application(dict(subject="[apply] mod application complaint"))


def test_reputation_hold_points_to_the_open_queue_card_only(monkeypatch):
    from reddit_mod_from_discord.discord_ui.mail import add_history
    rt = Obj(setup_id=SECOND_GAME, guild_id=42, settings=Obj(discord_mod_channel_id=9))
    t = sample()
    item = t["context"][0]
    item.pop("filter")
    item.pop("restorable")
    record = Obj(channel_id=9, guild_id=42, payload=dict(setup_id=SECOND_GAME, fullname=item["id"],
                 author=t["member"], removed_by_category="reddit"))
    logs = ["2026 UTC - u/reddit: removelink [modlog] (Reputation Filter)"]
    store = Obj(list_modlog_entries=AsyncMock(return_value=logs), get_view=AsyncMock(return_value=record),
                get_alert_message=AsyncMock(return_value=(9, 12, False)))
    asyncio.run(add_history(store, SECOND_GAME, t))
    plan = asyncio.run(m.recommend(rt, store, t, live=True))
    assert "discord.com/channels/42/9/12" in plan.why and not (plan.draft or plan.post or plan.close)
    for field, val in [("author","Other"),("setup_id",FIRST_GAME),("handled",True),("approved",True)]:
        previous = record.payload.get(field)
        record.payload[field] = val
        assert asyncio.run(m.held_post_plan(rt, store, t)) is None
        record.payload[field] = previous
    logs.append("2026 UTC - u/Example: removelink [modlog] (another reason)")
    asyncio.run(add_history(store, SECOND_GAME, t))
    assert asyncio.run(m.held_post_plan(rt, store, t)) is None
    # A filter can also hold a post after enough reports. Pass on what its card suggests.
    item["status"] = "filtered"
    record.payload.update(removed_by_category="automod_filtered", advice=dict(recommendation="remove", rule="3b"))
    seen = []

    async def suggest(_, __, thread, *, live):
        seen.append(thread["context"][0])
        return m.Plan("They called the company names.", "Hey! The feedback is fine without the insult.")
    monkeypatch.setattr(m, "_suggest", suggest)
    plan = asyncio.run(m.held_post_plan(rt, store, t))
    assert "removing it under Rule 3b" in plan.why and "discord.com/channels/42/9/12" in plan.why
    assert plan.draft == "Hey! The feedback is fine without the insult."
    assert seen[0]["status"] == "removed" and seen[0]["removal_rule"] == "3b" and item["status"] == "filtered"


def test_video_requires_own_work_explicit_history_and_complete_sample():
    facts = dict(participation=dict(other_threads_in_sample=0, earlier_posts_in_week=0, limited=False),
                 removal_policies=[dict(rule="9")])
    checks = {name: .98 for name in m.creator_checks(facts)}
    checks.update({name: .1 for name in m.QUESTIONS})
    t = sample()
    t["messages"][0]["text"] = "My guide is filtered. I have only lurked. Can it go up?"
    t["context"][0].pop("filter")
    plan = m.choose(t, response(), checks)
    assert plan.draft == m.PROMOTION_REPLY and plan.keep_removed and plan.close and not plan.post
    for name in ("own_guide", "lurker", "guide_request"):
        assert m.choose(t, response(), dict(checks, **{name: .2})).draft != m.PROMOTION_REPLY
    for field in (dict(limited=True), dict(other_threads_in_sample=1), dict(earlier_posts_in_week=1)):
        assert not m.creator_checks(dict(facts, participation={**facts["participation"], **field}))
    assert not m.creator_checks(dict(facts, removal_policies=[dict(rule="9d")]))
    t["context"][0]["differentAuthor"] = True
    assert m.choose(t, response(), checks).draft != m.PROMOTION_REPLY


def test_part_two_needs_the_same_author_full_text_and_current_original():
    from reddit_mod_from_discord.discord_ui.mail_sources import original_request
    t = sample()
    t.update(id="draft", subject="Review the draft of my post")
    item = t["context"][0]
    continuation = "More details about the policy. " * 10
    msg = dict(mod=False, text=f'Continuation of "{t["subject"]}".\n\n{continuation}')
    second = dict(id="second", member=t["member"], subject="Part 2 of my request", messages=[msg], canReply=True)
    t.update(revision="current")
    raw = dict(author=t["member"], name=item["id"], title=item["label"], subreddit=SECOND_GAME,
               body="Opening paragraph. " + continuation.replace("details", "[details](https://example.org/link)"))
    api = Obj(inbox=AsyncMock(return_value=dict(items=[t])), open_mail=AsyncMock(return_value=t),
              review_state=AsyncMock(return_value=raw))
    rt = Obj(setup_id=SECOND_GAME, guild_id=1, reddit=api)
    store = Obj(mail_card=AsyncMock(return_value=dict(answered=False,closed=None,revision="current")),
                mail_topic=AsyncMock(return_value=dict(starter=2,panel=3)))
    plan = asyncio.run(m.recommend(rt, store, second))
    assert plan.archive_first and not plan.draft and "discord.com/channels/1/2/3" in plan.why
    for obj, key, val in [(msg, "text", msg["text"]+"Another question?"), (t,"member","other"),
                          (raw,"author","other"), (raw,"subreddit", FIRST_GAME), (t,"revision","changed"),
                          (raw, "body", "only a partial match"), (t,"canReply", False)]:
        before, obj[key] = obj[key], val
        assert asyncio.run(original_request(rt,store,second)) is None
        obj[key] = before


def test_queue_notice_replaces_hold_and_invalidates_open_draft():
    from reddit_mod_from_discord.discord_ui.mail import add_history
    from reddit_mod_from_discord.discord_ui.mail_cards import binding, evidence_changed

    t = sample()
    item = t["context"][0]
    logs = ["2026-01-02 10:20 UTC - u/reddit: removelink [modlog] (Reputation Filter)",
            "2026-01-02 10:25 UTC - u/helper: removelink [modlog] (remove)"]
    post = dict(setup_id="example", fullname=item["id"], author=t["member"], removed=True,
                removed_by_category="moderator", handled=True, action_log=[], advice={"rule": "3"})
    store = Obj(list_modlog_entries=AsyncMock(return_value=logs),
                get_view=AsyncMock(return_value=Obj(channel_id=5, payload=post)),
                get_alert_message=AsyncMock(return_value=(5, 12, True)))
    def history():
        asyncio.run(add_history(store, "example", t))
        return item.get("removal_rule")

    assert history() is None
    old = dict(decision=binding(t, m.Plan("")))
    post["action_log"].append("2026-01-02 10:25 UTC - Mod: sent the removal notice · Rule 8a")
    assert asyncio.run(evidence_changed(store, "example", t, old))
    assert history()=="8a" and "Rule 8a" in item["history"]
    assert m.evidence(t,[])["items"][0]["removal_rule"]=="8a"
    assert not asyncio.run(evidence_changed(store,"example",t,dict(decision=binding(t,m.Plan("")))))
    checks = dict(grounded=.99, reply=.99, resolve=.99, quick_help=.96)
    plan=m.choose(t,response("answer"),checks,copied="https://example.invalid/destination")
    assert "8a" in plan.why and "destination" in plan.draft and plan.close and plan.keep_removed
    assert not plan.post and "already" not in m.choose(t,response("answer"),checks).why
    assert not m.choose(t,response("answer"),dict(checks,quick_help=.2)).keep_removed
    for field, value in (("setup_id","other"),("author","other"),("approved",True),("handled",False)):
        old = post.get(field)
        post[field] = value
        assert history() is None
        post[field] = old
    logs.append("2026-01-02 10:28 UTC - u/helper: approvelink [modlog]")
    assert history() is None
    logs.append("2026-01-02 10:29 UTC - u/helper: removelink [modlog] (another decision)")
    assert history() is None


def test_short_removed_post_uses_validated_native_media(monkeypatch):
    from reddit_mod_from_discord.discord_ui import post_rules
    t=sample()
    item=t["context"][0]
    raw=dict(name=item["id"],author=t["member"],title=item["label"],subreddit=SECOND_GAME,
             nsfw=False,is_self=False,url="https://i.redd.it/abc123.png",body="How do I open this?")
    api=Obj(review_state=AsyncMock(return_value=raw))
    rt=Obj(setup_id=SECOND_GAME,reddit=api)
    monkeypatch.setattr(post_rules,"current_rules",AsyncMock(return_value={}))
    assert asyncio.run(m.submission_evidence(rt,t,[]))["_media"]==[raw["url"]]
    for change in [dict(nsfw=True),dict(subreddit=FIRST_GAME),dict(author="other"),
                   dict(url="https://example.invalid/example.png"),dict(removed_by_category="deleted")]:
        api.review_state.return_value=dict(raw,**change)
        assert "_media" not in asyncio.run(m.submission_evidence(rt,t,[]))


def test_verified_question_link_only():
    hit = dict(post="t3_abc",thread="t3_def",comment="t1_ghi")
    api=Obj(_call=AsyncMock(return_value=hit))
    assert asyncio.run(m.question_link(api,"t3_abc"))=="https://www.reddit.com/comments/def/_/ghi/"
    for result in ({},dict(hit,post="t3_other"),dict(hit,comment="t1_bad/path")):
        api._call.return_value=result
        assert not asyncio.run(m.question_link(api,"t3_abc"))


def test_pending_question_does_not_claim_a_decision_or_ask_for_existing_media():
    t=sample()
    item=t["context"][0]
    item.pop("filter")
    item["history"]=m.REPUTATION_HOLD
    confused=dict(action="clarify",why="Was there an image?",reply="Please attach the image.")
    checks=dict(grounded=.9,reply=.9,resolve=.9,quick_help=.98,attachment_error=.99)
    held=m.choose(t,confused,checks)
    assert "remove" in held.why and "Questions Thread" in held.draft
    assert not held.close and not held.post and "removed" not in held.draft
    assert "attach" not in (m.choose(t,confused,dict(checks,quick_help=0)).draft or "")
    item["removal_rule"]="8a"
    other=m.choose(t,confused,dict(checks,quick_help=.1),copied="https://example.invalid/post")
    assert not other.keep_removed and "example.invalid/post" not in (other.draft or "")


def test_copy_can_arrive_after_notice_without_new_mail():
    from reddit_mod_from_discord.discord_ui.mail_cards import MailCards
    cards=MailCards(None)
    hit=dict(post="t3_xyz",thread="t3_def",comment="t1_ghi")
    rt=Obj(setup_id="example",reddit=Obj(_call=AsyncMock(side_effect=[{},hit])))
    t=sample()
    item=t["context"][0]
    item["removal_rule"]="8a"
    row=dict(suggestion=m.question_plan(item).draft)
    assert not asyncio.run(cards.copy_arrived(rt,t,row))
    assert not asyncio.run(cards.copy_arrived(rt,t,row))
    assert rt.reddit._call.await_count==1
    cards.copy_checks[("example","t3_xyz")]=(1,0)
    assert asyncio.run(cards.copy_arrived(rt,t,row))
    row["suggestion"]=m.question_plan(item,"https://example.invalid/copy").draft
    cards.copy_checks.clear()
    assert not asyncio.run(cards.copy_arrived(rt,t,row))
    assert rt.reddit._call.await_count==2


def test_verified_redirect_after_member_wrote_needs_no_guess_or_model(monkeypatch):
    t=sample()
    t["messages"]=[dict(mod=False,text="My submission is hidden. What now?",date="2026-01-02T10:15:00Z")]
    item=t["context"][0]
    item.update(removal_rule="8a",notice_minute="2026-01-02 10:30")
    rt=Obj(setup_id=SECOND_GAME,reddit=Obj(_call=AsyncMock(return_value=dict(
        post=item["id"],thread="t3_abc",comment="t1_def"))))
    monkeypatch.delenv("MAIL_ADVICE_KEY",raising=False)
    plan=asyncio.run(m._suggest(rt,None,t,live=False))
    assert plan.close and plan.keep_removed and "abc/_/def/" in plan.draft
    t["messages"][0]["date"]="2026-01-02T10:31:00Z"
    assert not m.asked_before_redirect(t,item)
    t["messages"][0].update(date="2026-01-02T10:15:00Z",text="I disagree with the rule. My post was removed.")
    assert not m.asked_before_redirect(t,item)
