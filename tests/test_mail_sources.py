import asyncio
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from reddit_mod_from_discord.discord_ui import mail_sources, mail_cards, mail_advice, mail_plan


def case(link="https://www.reddit.com/r/example/comments/ab/title/cd/?context=3"):
    return dict(member="ExampleUser", canReply=True, subject="A question", context=[],
                messages=[dict(text=link,mod=True),dict(text="Could I appeal this?",mod=False)])


def read(t, **changes):
    state=dict(name="t1_cd",subreddit="example",author="exampleuser",removed=True,body="A quote",
               permalink="/r/example/comments/ab/title/cd/")
    state.update(changes)
    api=Obj(review_state=AsyncMock(return_value=state),
            fetch_comment_extras=AsyncMock(return_value={"parent_body":"A different point"}))
    rt=Obj(setup_id="service",settings=Obj(reddit_subreddit="example"),reddit=api)
    asyncio.run(mail_sources.gather(rt,Obj(list_modlog_entries=AsyncMock(return_value=[])),t))
    return api


def test_earlier_context_is_evidence_only():
    t=case()
    key=mail_cards.binding(t,mail_plan.Plan(""))
    read(t).review_state.assert_awaited_once_with("t1_cd")
    f=mail_advice.evidence(t,[])
    assert f["items"][0]["parent"]=="A different point"
    assert f["items"][0]["match"]=="earlier team link"
    assert "restore" not in f["allowed"] and mail_plan.eligible_item(t) is None
    assert key==mail_cards.binding(t,mail_plan.Plan(""))
    card,_=mail_cards.inbox_embed("example",t,None)
    assert "In reply to" in card.fields[1].value
    assert not mail_plan.plan_for(t).post


@pytest.mark.parametrize("fields",[dict(author="different"),dict(subreddit="other"),
                                   dict(name="t3_cd"),dict(body="[deleted]"),dict(permalink="//example.net")])
def test_mismatched_links(fields):
    t=case()
    read(t,**fields)
    assert not t["sources"]


def test_skip_foreign_links_and_restricted_mail():
    t=case("https://redd.it.example.org/cd https://reddit.com/r/other/comments/x/a/cd")
    read(t).review_state.assert_not_awaited()
    t=case()
    t["accountRules"]=["conduct"]
    read(t).review_state.assert_not_awaited()


def test_team_link_to_deleted_post_does_not_recover_content():
    t=case("https://redd.it/zz")
    read(t,name="t3_zz",author="[deleted]",body="discard",title="discard")
    assert "discard" not in str(t)
    assert t["sources"][0]["status"]=="deleted"
    assert mail_plan.eligible_item(t) is None


def test_conflicting_status_is_case_specific():
    t=case("https://redd.it/xy")
    t["context"]=[dict(id="t3_xy",label="Update",linked=False,status="removed"),
                  dict(id="t3_gh",label="Original",linked=False,status="approved")]
    read(t).review_state.assert_not_awaited()
    p=mail_plan.plan_for(t)
    assert "we linked is down" in p.why and not p.post and not p.draft
    assert "earlier team link" in str(mail_advice.evidence(t,[]))


def test_status_request_and_content_question_are_different():
    t=case()
    t.update(messages=[dict(mod=False,text="Hi, why was my post removed?")],single=True,
             context=[dict(id="t3_abc",label="Advice",status="approved",linked=False,
                           history="AutoModerator removed → approved",previous_filter="Possible accusation: hack")])
    p=mail_plan.plan_for(t)
    assert p.close and "hack" in p.draft and "redd.it/abc" in p.draft
    for question in ("Why was my post removed? Can I appeal?", "How should I change the post?",
                     "I asked about my other removed post."):
        t["messages"][0]["text"]=question
        assert not mail_plan.clear_outcome(t)
        assert not mail_plan.plan_for(t).archive_first


def test_temporary_ban_response_never_closes_a_request():
    t=case()
    t.update(appealInfo=dict(banned=True,permanent=False,until="2030-01-01",reason="Rule 3"))
    t["messages"][-1]["text"]="Fair enough, your call."
    assert mail_plan.plan_for(t).archive_first
    for change in ("I understand but please reconsider. Your call.", "Could I appeal?",
                   "Fair enough, your call. Can you shorten it?"):
        t["messages"][-1]["text"]=change
        assert not mail_plan.clear_outcome(t)
        assert not mail_plan.plan_for(t).archive_first


def test_thread_panel_places_sources_before_text_and_has_short_buttons():
    t=case()
    read(t)
    async def run():
        p=mail_plan.Plan("Compare the parent.", "Here is why.")
        data,_=mail_cards.inbox_embed("example",t,None,p)
        card=mail_cards.topics.analysis(data)
        assert [f.name for f in card.fields]==["Recommendation","Earlier link · removed","Suggested reply"]
        controls=mail_cards.MailCards(Obj()).view(plan=mail_plan.Plan("Review"),tag="0"*20)
        buttons=mail_cards.topics.controls(controls).to_components()
        assert [x["label"] for x in buttons[0]["components"]]==["Reply…","Reply + close…","Close only"]
    asyncio.run(run())


def test_no_public_reply_to_a_private_account_signal():
    t=case()
    t["accountRules"]=["conduct"]
    t.update(single=True,messages=[dict(text="Can you approve my post?",mod=False)])
    t["context"]=[dict(id="t3_ab",linked=True,status="approved",history="AutoModerator removed → approved")]
    assert not mail_plan.plan_for(t).draft
    assert not mail_plan.plan_for(t).post


@pytest.mark.parametrize("turn", [["Thanks, that worked!"], ["Okay!", "Thank you"], ["Great, will do."]])
def test_acknowledgment_requires_a_resolved_exchange(turn):
    t=case()
    t["context"]=[dict(id="t3_a",label="Garden",status="approved",linked=False)]
    t["messages"]=[dict(mod=False,text="Can I share my garden?"),
                   dict(mod=True,text="It's approved. Please include the planting date.")]+[
                       dict(mod=False,text=s) for s in turn]
    assert mail_plan.clear_outcome(t).archive_first
    for extra in ("Thanks! Where do I add the date?", "Please help", "Still missing", "Okay?"):
        more=dict(t,messages=t["messages"]+[dict(mod=False,text=extra)])
        assert mail_plan.clear_outcome(more) is None
    t["messages"].insert(2,dict(mod=False,text="What about the second photo?"))
    assert mail_plan.clear_outcome(t) is None
    t["messages"].pop(2)
    t["context"][0]["status"]="removed"
    assert mail_plan.clear_outcome(t) is None
    t["context"][0]["status"]="approved"
    t["messages"][1]["text"]="We will get that approved tomorrow."
    assert mail_plan.clear_outcome(t) is None


def followup():
    t=case("https://redd.it/zz")
    t["messages"]=[dict(mod=False,text="Could we share this guide? https://redd.it/zz"),
                   dict(mod=True,text="Could you add how you tested it to the guide?"),
                   dict(mod=False,text="We tested every recipe. Should we add that paragraph as is?")]
    return t


def test_member_followup_retains_other_accounts_post_as_read_only_evidence():
    t=followup()
    read(t,name="t3_zz",title="A guide",author="TeamAccount",removed=False,
         removed_by_category="reddit",body="An early guide. No test results yet.")
    source,=t["sources"]
    assert source["differentAuthor"] and source["status"]=="filtered"
    assert not source.get("history") and not source.get("restorable")
    facts=mail_advice.evidence(t,[])
    assert facts["items"][0]["different_author"] and "No test results" in facts["items"][0]["excerpt"]
    assert set(facts["allowed"])=={"answer","clarify","review"}
    assert not mail_plan.eligible_item(t)
    card,_=mail_cards.inbox_embed("example",t,None)
    assert "different account" in card.fields[1].name
    assert "https://redd.it/zz" in card.fields[1].value
    proposal=dict(action="clarify",why="The guide needs the test details.",
                  reply="That works! Could you add it to the guide and let us know?")
    plan=mail_advice.choose(t,proposal,dict(grounded=.96,reply=.98,resolve=.1))
    assert plan.draft==proposal["reply"] and not plan.post and not plan.close


@pytest.mark.parametrize("changes", [dict(author="[deleted]"),dict(removed_by_category="deleted"),
                                      dict(body="[removed]"),dict(subreddit="elsewhere")])
def test_followup_omits_inaccessible_posts(changes):
    t=followup()
    read(t,**dict(dict(name="t3_zz",author="Other"),**changes))
    assert not t["sources"]


def test_do_not_import_another_accounts_post_into_ban_evidence():
    t=followup()
    t["appealInfo"]={"banned":False}
    read(t,name="t3_zz",author="Other")
    assert not t["sources"]


def test_followup_includes_appended_edit_in_long_post():
    t=followup()
    read(t,name="t3_zz",author="Other",body="Long guide. "*400+"Edit: I tested all 40 recipes.")
    item,=mail_advice.evidence(t,[])["items"]
    assert item["excerpt"].endswith("I tested all 40 recipes.")
    assert "[middle omitted]" in item["excerpt"]
    assert len(item["excerpt"])<=3000


def test_edited_inferred_item_matches_original_message_without_broadening_permissions():
    t=followup()
    prefix="Food and cooking. "*75
    t["context"]=[dict(id="t3_zz",label="A recipe guide",excerpt=prefix[:1300],
                        status="removed",edited=True,linked=False)]
    read(t,name="t3_zz",title="A recipe guide",body=prefix+"Edit: We tested these recipes.")
    facts=mail_advice.evidence(t,[])
    item,=facts["items"]
    assert item["match"]=="earlier member link" and item["edited"]
    assert item["excerpt"].endswith("We tested these recipes.")
    assert "restore" not in facts["allowed"]
    assert not t["context"][0]["linked"]
    assert not mail_plan.plan_for(t).draft
    card,_=mail_cards.inbox_embed("example",t,None)
    assert "Member link" in card.fields[1].name and "Possible" not in card.fields[1].name
    proposal=dict(action="clarify",why="Ask whether this is the guide.",reply="Is this the guide you meant?")
    assert not mail_advice.choose(t,proposal,dict(grounded=.1,reply=.01,resolve=.1)).draft


def test_unrelated_edited_body_cannot_replace_verified_excerpt():
    t=followup()
    t["context"]=[dict(id="t3_zz",label="Guide",excerpt="x"*1300,status="removed",edited=True,linked=False)]
    read(t,name="t3_zz",title="Guide",body="different text")
    assert t["context"][0]["excerpt"]=="x"*1300


def test_team_citation_compares_both_versions_without_granting_approval():
    t=case("https://redd.it/ab")
    t["messages"][-1]["text"]="Why was this Rule 5?"
    t["context"]=[dict(id="t3_ab",linked=False,label="Update on the guide",status="removed",
                    history="removal reason added",edited=True,excerpt="a"*1298),
                  dict(id="t3_cd",linked=False,label="Guide",status="approved",edited=True,excerpt="b"*1300)]
    posts={x["id"]:dict(name=x["id"],title=x["label"],author="ExampleUser",subreddit="example",
                        body=x["excerpt"]+" more text"*190+"\n### Crafting tips\n### Boss guide\n",
                        removed=i==0,approved=i==1) for i,x in enumerate(t["context"])}
    api=Obj(review_state=AsyncMock(side_effect=lambda ref:posts[ref]))
    rt=Obj(setup_id="service",settings=Obj(reddit_subreddit="example"),reddit=api)
    asyncio.run(mail_sources.gather(rt,Obj(list_modlog_entries=AsyncMock(return_value=[])),t))
    f=mail_advice.evidence(t,[])
    assert f["disputed_post"]==1 and f["shared_sections"]==["crafting tips","boss guide"]
    assert all("Boss guide" in x["excerpt"] for x in f["items"])
    assert "restore" not in f["allowed"]
    plan=mail_plan.plan_for(t)
    assert plan.draft and "crafting tips" in plan.draft and not plan.post
    t["context"][1]["differentAuthor"]=True
    assert not mail_plan.shared_sections(t) and not mail_plan.plan_for(t).draft


def title_dispute():
    t=case()
    from reddit_mod_from_discord.discord_ui.post_advice import SECOND_GAME
    t["community"]=SECOND_GAME
    t["messages"]=[dict(mod=False,text="Is criticism against the rules? https://redd.it/zz")]
    t["context"]=[dict(id="t3_zz",label="My least favourite update",linked=True,
                       status="removed",filter="[Blocklist] Clickbait",excerpt=("My experience. "*100)[:1300])]
    return t


def test_unedited_linked_removal_recovers_the_argument_without_enabling_restoration():
    t=title_dispute()
    post=t["context"][0]
    key=mail_cards.binding(t,mail_plan.Plan(""))
    text=post["excerpt"]+" Additional details."*130+" My calculations about travel time."
    read(t,name=post["id"],title=post["label"],body=text).review_state.assert_awaited_once_with(post["id"])
    facts=mail_advice.evidence(t,[])
    item,=facts["items"]
    assert item["excerpt"]==text and item["filter"]==post["filter"]
    assert "Rule 5" in item["title_policy"]
    assert "uphold" in facts["allowed"] and "restore" not in facts["allowed"]
    assert mail_cards.binding(t,mail_plan.Plan(""))==key
    panel,_=mail_cards.inbox_embed("example",t,None)
    assert "calculations" not in str(panel.to_dict())


@pytest.mark.parametrize("changes",[dict(approved=True),dict(title="A new title"),
                                    dict(body="A different post"),dict(author="SomebodyElse")])
def test_disputed_post_must_still_match(changes):
    t=title_dispute()
    post=t["context"][0]
    before=post["excerpt"]
    read(t,**dict(dict(name=post["id"],title=post["label"],body=before+" Extra"),**changes))
    assert post["excerpt"]==before


def test_no_extra_fetch_for_short_post_or_inferred_match():
    t=title_dispute()
    t["context"][0]["linked"]=False
    t["messages"][0]["text"]="Why?"
    read(t).review_state.assert_not_awaited()
    t=title_dispute()
    t["context"][0]["excerpt"]="Short."
    read(t).review_state.assert_not_awaited()

def test_member_claim_or_superseded_filter_cannot_supply_the_title_reason():
    t=title_dispute()
    post=t["context"][0]
    t["messages"][0]["text"]+=" [Blocklist] Clickbait"
    post["previous_filter"]=post.pop("filter")
    assert "title_policy" not in mail_advice.evidence(t,[])["items"][0]


def test_filter_hold_and_approval_supply_a_verified_reply_even_when_wording_fails():
    from reddit_mod_from_discord.discord_ui.mail import add_history

    t = case()
    t.update(single=True, subject="Filtered again", messages=[dict(mod=False, text=(
        "Hello folks! My garden photo disappeared into the filters again. Could you help? "
        "[https://redd.it/abc](https://www.reddit.com/r/example/comments/abc/how_to_edit/)"))],
        context=[dict(id="t3_abc", linked=True, status="approved", label="Garden")])
    store = Obj(list_modlog_entries=AsyncMock(return_value=[
        "12:30 UTC - u/reddit: removelink [modlog] (Reputation Filter)",
        "12:31 UTC - u/examplemod: approvelink [modlog]",
    ]))
    asyncio.run(add_history(store, "example", t))
    read(t).review_state.assert_not_awaited()
    assert t["context"][0]["cited_by_mod"] is False
    assert mail_advice.evidence(t, [])["items"][0]["match"] == "linked"
    assert mail_advice.evidence(dict(t, single=False), [])["items"][0]["match"] == "earlier member link"
    question = t["messages"][0]["text"]
    t["messages"][0]["text"] = question.replace("Could you help?", "Please help!")
    update = mail_plan.clear_outcome(t)
    assert update.draft.startswith("Hey!") and "Reddit’s filters" in update.draft
    assert "reputation" in update.why and "reputation" not in update.draft
    assert update.draft.endswith("https://redd.it/abc") and not update.post and update.close
    for extra in (" Please explain why.", " The other post is still missing.", " How do I prevent it?"):
        assert not mail_plan.clear_outcome(dict(t, messages=[dict(mod=False, text=t["messages"][0]["text"] + extra)]))
    t["messages"][0]["text"] = question
    proposal = dict(action="answer", why="An answer", reply="Unsupported answer")
    checks = dict(grounded=.3, reply=.1, resolve=.1, approval_only=.98)
    plan = mail_advice.choose(t, proposal, checks)
    assert plan.draft == update.draft and plan.close and not plan.post
    assert not mail_advice.choose(t, proposal, dict(checks, approval_only=.1)).draft
    t["messages"][0]["text"] += " How can I prevent this next time?"
    assert not mail_plan.plan_for(t).draft
    item = t["context"][0]
    for change in (dict(differentAuthor=True), dict(cited_by_mod=True), dict(linked=False), dict(status="removed"),
                   dict(status="filtered"), dict(restoreBlock="duplicate")):
        assert not mail_plan.linked_approval(dict(t, context=[dict(item, **change)]))
    for change in (dict(context=[item, item]), dict(sources=[item]), dict(accountRules=["conduct"]),
                   dict(appealInfo={"banned": True}), dict(canReply=False), dict(before=3),
                   dict(messages=t["messages"]*2), dict(subject="[apply] Mod application")):
        assert not mail_plan.linked_approval(dict(t, **change))


def test_confirm_only_the_known_status_of_a_linked_comment():
    t = case()
    t.update(single=True, subject="Missing comment", messages=[dict(mod=False, text="Please approve my comment")],
             context=[dict(id="t1_cd", status="approved", linked=True, path="/r/example/comments/ab/title/cd/")])
    plan = mail_plan.plan_for(t)
    assert "comment" in plan.draft and "filter" not in plan.draft and plan.draft.endswith("/cd/")
