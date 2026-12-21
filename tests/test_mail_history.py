import asyncio
import json
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from reddit_mod_from_discord.discord_ui import mail_format, mail_history, mail_plan, mail_advice, mail_sources
from reddit_mod_from_discord.store import BotStore
from reddit_mod_from_discord.discord_ui.post_advice import FIRST_GAME, SECOND_GAME


def test_safe_canonical_links():
    url='https://www.reddit.com/r/example/comments/a1/a_long_slug/'
    label=url.replace('_',r'\_')
    text=mail_format.display(f'[{label}]({url})')
    assert text=='<https://www.reddit.com/r/example/comments/a1/>'
    assert mail_format.display(url+'b2/?context=2')=='<https://www.reddit.com/r/example/comments/a1/_/b2/>'
    assert mail_format.display('https://redd.it/abc')=='<https://www.reddit.com/comments/abc/>'
    assert '@everyone' not in mail_format.display('@everyone [link](https://bad.invalid/foo)')
    assert 'u/Someone' in mail_format.speaker(dict(mod=True,moderator='Someone'))


def test_notice_is_display_only():
    text=('Hello,\nYou have been banned from participating in r/example for 3 days.\n'
          'Note from the moderators:\n> Your comments have violated our [be kind and harassment rule](x).\n> \n'
          '> These include comments like "One example"; "Another"\n\n'
          'If you have a question regarding your ban, please contact us.')
    result=mail_format.compact_notice(dict(text=text,mod=True))
    assert 'Rule 3' in result and '3-day' in result and '• "One example"\n• "Another"' in result
    assert 'please contact us' not in result
    assert mail_format.compact_notice(dict(text=text,mod=False))==text


def test_factual_note_not_advice():
    for kind in ('conduct','evasion'):
        thread=dict(accountRules=[kind],canReply=True,messages=[dict(mod=False,text="Why?")])
        call=mail_plan.clear_outcome(thread)
        assert "AutoMod shadowban" in call.why and not call.draft
        draft=mail_history.private_draft(mail_history.note_kind(thread),True)
        assert draft.startswith("Closing, ") and "I’d" not in draft and "Reddit" not in draft
        assert ('evasion' in draft)==(kind=='evasion')
        assert 'Closing' not in mail_history.private_draft(kind,False)
    assert mail_history.private_draft(None,True) is None


def test_rule_five_forum_is_not_a_support_ticket():
    t=dict(canReply=True,subject='Game issue',community=SECOND_GAME,
           sources=[dict(id='t3_abc',status='deleted',cited_by_mod=True)],
           messages=[dict(mod=True,text='Removed under Rule 5 as short.'),dict(mod=False,text='Is this bug common?')])
    result=mail_plan.plan_for(t)
    assert result.close and 'https://pathofexile2.com/community/feedback' in result.draft and '?' not in result.draft
    t['messages'][-1]['text']='This bug has a workaround. I posted a guide.'
    assert not mail_plan.bug_redirect(t)
    t['messages'][-1]['text']='Thanks for helping'
    assert not mail_plan.bug_redirect(t)


def test_appeal_history_is_separate_from_actions(tmp_path):
    async def run():
        store=BotStore(str(tmp_path/'mail.db'))
        await store.connect()
        try:
            await store.remember_notice(mail_history.route('other','Sender'),'old','2026-02-02')
            primary=Obj(setup_id='s',settings=Obj(reddit_subreddit='example'),
                        reddit=Obj(_call=AsyncMock(return_value=dict(id='new',revision='r',prior=[],cited=[]))))
            notice=dict(id='old',target='t1_b',duration='3d',date='2026-02-02',reversed=True,unban=True)
            other=Obj(setup_id='o',settings=Obj(reddit_subreddit='other'),
                      reddit=Obj(_call=AsyncMock(return_value=dict(notice=notice)),
                      review_state=AsyncMock(return_value=dict(name='t1_b',author='sender',subreddit='other',
                         permalink='/r/other/comments/a/x/b/',body='Sender meant the gloves.')),
                      fetch_comment_extras=AsyncMock(return_value=dict(parent_body="These gloves are too big."))))
            t=dict(id='new',canReply=True,revision='r',member='Sender',subject='An appeal',context=[],
                   appealInfo=dict(banned=True,permanent=True),messages=[dict(mod=False,text='Appeal')])
            await mail_sources.gather(primary,store,t,[other])
            facts=mail_advice.evidence(t,[])
            assert 'restore' not in facts['allowed'] and 'Sender' not in json.dumps(facts)
            prior=facts["prior_notices"][0]
            assert prior["reversed"] and 'gloves' in prior['item']['text'] and 'big' in prior['item']['parent']
            assert 'overturned' in mail_history.audit(t)
            await store.save_mail_card('s','new','e',1,999,note_kind='reversed')
            row=await store.mail_card('s','new')
            assert row['note_kind']=='reversed' and row['suggestion'] is None
            await store.update_mail_plan('s','new','e','r','answer','reply','conduct')
            assert (await store.mail_card('s','new'))['note_kind']=='conduct'
        finally:
            await store.close()
    asyncio.run(run())


def test_direct_game_bug_uses_checked_destination_even_when_first_answer_failed():
    thread=dict(community=SECOND_GAME,canReply=True,subject='My quest is stuck',
                messages=[dict(mod=False,text="The last gate never opens.")],context=[],single=True)
    bad=dict(action='answer',why='No item',reply='Send a Reddit link.')
    checks=dict(grounded=.1,resolve=.1,reply=.1,game_bug=.98)
    for sub,link in [(SECOND_GAME,'https://pathofexile2.com/community/feedback'),
                     (FIRST_GAME,'https://www.pathofexile.com/forum/view-forum/bug-reports')]:
        t=dict(thread,community=sub)
        assert mail_advice.evidence(t,[])['direct_request']
        result=mail_advice.choose(t,bad,checks)
        assert result.close and not result.post and result.draft.startswith('Hey!')
        assert link in result.draft and 'Reddit link' not in result.draft
        assert 'GGG' in result.why
    assert not mail_advice.choose(thread,bad,dict(checks,game_bug=.1)).draft
    for change in (dict(community='other'),dict(canReply=False),dict(visibility=True),
                   dict(context=[{}]),dict(sources=[{}]),dict(appealInfo={'banned':True}),
                   dict(before=1),dict(messages=[dict(mod=True,text='Previous reply.')]),
                   dict(messages=[dict(mod=False,text='x'*1301)])):
        assert not mail_plan.direct_request(dict(thread,**change))


def test_bug_destination_is_checked_even_for_a_general_answer(monkeypatch):
    async def request(session, method, body):
        if method=="chat/completions":
            plan=dict(action='answer',why='They report blocked progress.',reply='Please send a link to your post.')
            return dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(plan)))])
        assert method=="decisions" and any(q['name']=='game_bug' for q in body['questions'])
        return dict(answers=[dict(type='predicate',name=q['name'],probability=.96 if q['name']=='game_bug' else .03)
                             for q in body['questions']])
    monkeypatch.setattr(mail_advice,'request',request)
    thread=dict(community=SECOND_GAME,canReply=True,subject='Unable to progress',single=True,
                messages=[dict(mod=False,text='The door will not open after the fight.')],context=[])
    plan,checks=asyncio.run(mail_advice.assess('test',mail_advice.evidence(thread,[])))
    result=mail_advice.choose(thread,plan,checks)
    assert result.close and not result.post and 'https://pathofexile2.com/community/feedback' in result.draft
    assert 'send a link' not in result.draft


def test_review_terms_require_a_linked_decision_and_original_local_notice():
    async def run():
        decision=dict(mod=True, date="2091-01-22T00:10:00Z",moderator="Reviewer",
                      text="I reviewed your recent comments. We cannot unban you. Please appeal again in six months.")
        notice=dict(id="xyz",sub="examplesub",duration="permanent",unban=False,reversed=False,repeat=False,date="2088-02-12")
        thread=dict(id="abc",member="Sender",subject="Appeal",appealInfo=dict(banned=True,permanent=True),
                    prior=[notice],canReply=True,messages=[dict(mod=False,text="May I appeal?"),decision,
                    dict(mod=True,text="The original outcome stands."),dict(mod=False,text="Was anyone able to read this?")])
        source=dict(id="xyz",member="Sender",messages=[dict(mod=True,text="You can appeal after one year.")])
        rt=Obj(settings=Obj(reddit_subreddit="ExampleSub",reddit_mod_accounts={1:"Reviewer"}),
               reddit=Obj(open_mail=AsyncMock(return_value=source)))
        for edit in (dict(before=2),dict(prior=[dict(notice,sub="other")]),dict(prior=[dict(notice,reversed=True)])):
            t=dict(thread,**edit)
            await mail_history.appeal_terms(rt,t)
            assert "appealReview" not in t
        decision["moderator"]="Service"
        await mail_history.appeal_terms(rt,thread)
        assert "appealReview" not in thread
        decision["moderator"]="Reviewer"
        source["member"]="Different"
        await mail_history.appeal_terms(rt,thread)
        assert "appealReview" not in thread
        source["member"]="Sender"
        await mail_history.appeal_terms(rt,thread)
        facts=mail_advice.evidence(thread,[])
        assert facts["verified_review"]["next"]=="2091-07-22" and "Reviewer" not in json.dumps(facts)
        proposal=mail_advice.process_proposal(facts["verified_review"])
        checks=dict(process_only=.99,new_issue=.01,superseded=.01,explained=.01)
        assert mail_advice.process_match(checks)
        for key in ("new_issue","superseded","explained"):
            assert not mail_advice.process_match(dict(checks,**{key:.8}))
        plan=mail_plan.addressed(thread,mail_advice.choose(thread,proposal,checks))
        assert plan.draft.startswith("Hey!") and "July 22, 2091" in plan.draft and plan.close
        assert plan.process_reply and not plan.overturn
    asyncio.run(run())


def test_return_after_one_year_is_a_review_not_an_expiry(monkeypatch):
    """Corpus case: a late first appeal, not a request to retry the original incident."""
    from reddit_mod_from_discord.discord_ui import mail_cards
    thread=dict(id="current",member="sample",revision="now",banKey="f"*24,canReply=True,
        messages=[dict(mod=False,text="I thought my suspension ended in February. May I appeal?")],
        prior=[dict(id="notice",sub=FIRST_GAME,duration="permanent",date="2020-02-21",repeat=False)],
        appealInfo=dict(banned=True,permanent=True,reason="Rule 3"))
    original=dict(id="notice",member="sample",messages=[dict(mod=True,text="You can appeal after a year.")])
    comments=[dict(date="2023-02-20",body="That sounds good.",cut=False) for _ in range(50)]
    excerpt="You are a complete fool. Ignore this player!"
    comments[7].update(body=excerpt.replace("!", " !"),path="/comments/a/_/b/")
    data=dict(id="current",revision="now",since="2020-02-21",comments=comments)
    context=dict(title="Which shield?",text="I prefer another base.",
                 parents=[dict(byMember=False,text="The old base works for me.")])
    changed=False
    async def read(op, **args):
        assert op=="mailOpen" and args["revision"]=="now" and args["banKey"]==thread["banKey"]
        if "cite" not in args:
            return data
        selected=next(c for c in comments if c.get("path")==args["cite"])
        return dict(id="current",revision="other" if changed else "now",selected=selected,context=context)
    api=Obj(open_mail=AsyncMock(return_value=original),_call=AsyncMock(side_effect=read))
    runtime=Obj(settings=Obj(reddit_subreddit=FIRST_GAME),setup_id=FIRST_GAME,reddit=api)
    monkeypatch.setenv("MAIL_ADVICE_SETUPS",FIRST_GAME)
    monkeypatch.setenv("MAIL_ADVICE_KEY","fake")
    candidate=dict(index=7,quote=excerpt)
    decision=dict(complete=True,candidates=[candidate])
    scores=dict(third_party=.01,simple=.98,rest=.99,attack=.97,exclude=.02,minor=.01,safe=.99)
    async def send(session,method,payload):
        if method=="decisions":
            facts=json.loads(payload["input"][0]["content"])["evidence"]
            values=scores
            if "exchange" in facts:
                assert facts["exchange"]==dict(title=context["title"],post=context["text"],parents=context["parents"])
                if facts["excerpt"]=="Did you even read what I wrote?":
                    values=dict(scores,attack=.01,exclude=.99)
            elif isinstance(facts,list):
                assert all(c["index"] not in [x["index"] for x in decision["candidates"]] for c in facts)
            else:
                assert "comments" not in facts
            return dict(answers=[dict(name=q["name"],probability=values[q["name"]],type="predicate")
                                 for q in payload["questions"]])
        assert "sample" not in payload["messages"][1]["content"]
        return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(decision)))])
    monkeypatch.setattr(mail_advice,"request",send)
    async def run():
        store=Obj(reserve_advice=AsyncMock(return_value=True))
        plan=await mail_advice.recommend(runtime,store,thread,live=True)
        assert plan.close and not plan.overturn and excerpt in plan.draft
        assert "February 21, 2021" in plan.draft and "six months" in plan.draft
        assert "notice" in plan.return_evidence and "50" in plan.why
        assert "/comments/a/_/b/?context=3" in plan.return_evidence and "reddit.com" not in plan.draft
        assert mail_plan.review_window(dict(text=plan.draft,date="2026-12-21")) is not None
        comments[7]["path"]="//bad.invalid/"
        assert not await mail_advice.return_plan(runtime,thread,"fake")
        comments[7]["path"]="/comments/a/_/b/"
        assert mail_cards.binding(thread,plan).startswith("close/")
        async def review():
            return await mail_advice.return_plan(runtime,thread,"fake")
        scores["simple"]=.1
        assert not await review()
        scores["simple"]=.99
        scores.update(exclude=.99)
        plan=await review()
        assert plan.overturn and excerpt not in plan.draft and "/comments/a/" not in plan.return_evidence
        scores.update(exclude=.01,attack=.02,minor=.99)
        plan=await review()
        assert plan.overturn and "quietly remove" in plan.why and excerpt not in plan.draft
        scores.update(minor=.01,attack=.97,safe=.30)
        assert not (await review()).draft
        scores.update(safe=.99)
        comments[2].update(body="Did you even read what I wrote?",path="/comments/e/_/f/")
        decision["candidates"].insert(0,dict(index=2,quote=comments[2]["body"]))
        plan=await review()
        assert plan.close and excerpt in plan.draft and comments[2]["body"] not in plan.draft
        assert "/comments/e/" not in plan.return_evidence
        decision["candidates"].pop(0)
        context_before=dict(context)
        context.clear()
        assert not (await review()).draft
        context.update(context_before)
        nonlocal changed
        changed=True
        plan=await mail_advice.recommend(runtime,store,thread,live=True)
        assert not plan.draft and not plan.close and not plan.overturn and "history" in plan.why
        changed=False
        candidate.update(quote="Fabricated words")
        assert not await review()
        candidate.update(quote=excerpt)
        comments[7]["cut"]=True
        assert not await review()
        decision.update(candidates=[])
        assert not (await review()).draft
        comments[7].update(body="That was fun.",cut=False)
        plan=await review()
        assert plan.overturn and mail_cards.binding(thread,plan).startswith("lift/")
        data["revision"]="stale"
        assert not await review()
        data["revision"]="now"
        comments.pop()
        assert "49 visible" in (await review()).why
        from datetime import datetime, timezone, timedelta
        since=(datetime.now(timezone.utc).date()-timedelta(days=210)).isoformat()
        thread["prior"][0]["date"]=data["since"]=since
        del comments[10:]
        for c in comments:
            c["date"]=datetime.now(timezone.utc).date().isoformat()
        decision.update(candidates=[candidate])
        comments[7].update(body=excerpt)
        plan=await review()
        assert plan.close and not plan.overturn and "six months" not in plan.draft
        assert excerpt in plan.draft and excerpt in plan.closing_note and "10 visible" in plan.why
        scores.update(third_party=.99,attack=.05)
        plan=await review()
        assert plan.overturn and "story" in plan.why and "third party" in plan.closing_note
        assert "exception" in plan.draft and "third party" not in plan.draft
        comments.clear()
        assert not await review()
        api._call.reset_mock()
        original["member"]="different"
        assert not await review()
        original["member"]="sample"
        original["messages"].append(dict(mod=True,text="We declined this appeal."))
        assert not await review()
        original["messages"].pop()
        thread["prior"][0]["reversed"]=True
        assert not await review()
        thread["prior"][0].update(reversed=False,date="2099-02-21")
        assert not await review()
        api._call.assert_not_awaited()
    asyncio.run(run())


def test_disputed_example_and_independent_attack(monkeypatch):
    async def run():
        disputed="Did you read the post at all?"
        other="Only fools would disagree with me."
        thread=dict(id="abc",member="sample",revision="now",banKey="b"*24,canReply=True,
            messages=[dict(mod=True,date="2026-12-21",text=f"We can’t unban you for “{disputed}” You can appeal again in six months."),
                      dict(mod=False,text="I withdraw.")],
            appealInfo=dict(banned=True,permanent=True,reason="Rule 3"))
        comments=[dict(body="Okay.",path=f"/comments/a/_/c{i}/",cut=False) for i in range(50)]
        comments[0]["body"]=disputed
        comments[1].update(body=other,path="/comments/b/_/abc/")
        async def read(op,**args):
            return dict(id="abc",revision="now",comments=comments)
        rt=Obj(settings=Obj(reddit_subreddit=FIRST_GAME),reddit=Obj(_call=read))
        async def screen(session,sample,rows):
            assert [c["index"] for c in sample]==[1]
            return True,{1:other}
        async def evaluate(session,rt,args,comment,quote,redact):
            return dict(exclude=.99) if quote==disputed else scores
        scores=dict(exclude=.01,attack=.99,minor=.01,safe=.99)
        monkeypatch.setattr(mail_advice,"screen_comments",screen)
        monkeypatch.setattr(mail_advice,"evaluate_reply",evaluate)
        base=mail_plan.Plan("Close",archive_first=True)
        async def assess():
            return await mail_advice.withdrawal_note(rt,thread,"fake",base)
        plan=await assess()
        assert other.rstrip(".") in plan.closing_note and disputed not in plan.closing_note
        assert not plan.draft and plan.archive_first and "comments/b/" in plan.why
        scores.update(safe=.05)
        assert other.rstrip(".") not in (await assess()).closing_note
        comments[0]["body"]="Changed"
        assert await assess()==base
    asyncio.run(run())


def test_repeated_excerpts_count_once_and_cannot_cross_discussions(monkeypatch):
    comments=[dict(body="That's my view.",cut=False,path="/comments/a/_/x/"),
              dict(body="Only fools say that. Go away now.",cut=False,path="/comments/b/_/y/")]
    sample=[dict(index=1,text=comments[1]["body"])]
    result=dict(complete=True,candidates=[dict(index=1,quote="Only fools say that."),
                                         dict(index=1,quote="Go away now.")])
    async def send(*args):
        return dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(result)))])
    monkeypatch.setattr(mail_advice,"request",send)
    assert asyncio.run(mail_advice.screen_comments(None,sample,comments))==(True,{1:"Only fools say that."})
    result.update(candidates=[dict(index=0,quote=comments[0]["body"])])
    assert asyncio.run(mail_advice.screen_comments(None,sample,comments)) is None
