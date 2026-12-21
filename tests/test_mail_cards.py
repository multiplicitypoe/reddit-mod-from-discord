import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord

from reddit_mod_from_discord.bot import RedditModBot
from reddit_mod_from_discord.discord_ui.mail_cards import MailCards
from reddit_mod_from_discord.store import BotStore


def authorize(guild, channel):
    guild.owner_id = 42
    guild.fetch_member = AsyncMock(return_value=Obj(roles=[Obj(id=10)]))
    channel._overwrites = [Obj(id=41,allow=1024,is_role=lambda:False)]



def test_incoming_card_lifecycle(tmp_path):
    async def run():
        store = BotStore(str(tmp_path / "mail.db"))
        await store.connect()
        try:
            partial = Obj(id=65, edit=AsyncMock())
            visible = Obj(view_channel=False)
            channel = Obj(get_partial_message=lambda i: partial, permissions_for=lambda r: visible,
                          send=AsyncMock(side_effect=[partial, Obj(id=66)]))
            settings = Obj(reddit_subreddit="examplesub", discord_mail_channel_id=22,
                           discord_mod_channel_id=11, reddit_mod_accounts={42:"ExampleMod"})
            client = Obj(inbox=AsyncMock(),open_mail=AsyncMock(return_value=dict(
                member="Guest",messages=[{"text":"private example","mod":False}],subject="Test",
                canReply=True,id="abc",revision="now/1/xyz")))
            runtime = Obj(setup_id="s",reddit=client,settings=settings,allowed_role_ids={10})
            bot = Obj(user=Obj(id=41),_get_runtimes_for_guild=lambda i: [runtime],store=store,
                      _delete_webhook_message=AsyncMock(),_devvit_webhook_ids=lambda:{45})
            guild = Obj(id=5,default_role=1,get_channel=lambda i:channel if i==22 else None)
            authorize(guild,channel)
            bot.mail_cards=MailCards(bot)

            async def deliver(idx,event,webhook=45,sub="examplesub"):
                embed = discord.Embed().set_footer(text=f"rmfd:mail1 {sub} abc {event}")
                msg = Obj(id=idx,webhook_id=webhook,guild=guild,embeds=[embed],
                          created_at=datetime.now(timezone.utc),channel=Obj(id=12))
                await RedditModBot.on_message(bot,msg)

            await deliver(1,"ab",webhook=9)
            await deliver(2,"ab",sub="another")
            visible.view_channel=True
            await deliver(3,"ab")
            visible.view_channel=False
            channel.send.assert_not_awaited()
            await asyncio.gather(deliver(5,"xyz"),deliver(6,"xyz"))
            channel.send.assert_awaited_once()
            card=channel.send.await_args.kwargs
            assert card["silent"] and card["view"].is_persistent()
            assert "private example" in card["embed"].description
            assert [getattr(b,"item",b).label for b in card["view"].children if not isinstance(b,discord.ui.Select)] == ["Custom reply","Custom reply + close","Close only","Private note","Note + close","Conversation"]
            client.open_mail.assert_awaited_once_with("abc")
            assert await store.mail_for_card("other",65) is None
            assert await store.mail_for_card("s",65) == "abc"
            interaction = Obj(guild=guild,guild_id=5,channel_id=22,message=Obj(id=65,author=bot.user),
                              user=Mock(spec=discord.Member,id=42,roles=[]),
                              response=AsyncMock(),followup=AsyncMock(),data={"custom_id":"inbox:reply"})
            await MailCards(bot).view().children[0].callback(interaction)
            client.open_mail.assert_awaited_once_with("abc")
            interaction.response.send_modal.assert_not_awaited()
            interaction.user.roles=[Obj(id=10)]
            await MailCards(bot).view().children[0].callback(interaction)
            modal = interaction.response.send_modal.await_args.args[0]
            assert modal.revision == "now/1/xyz"
            interaction.data={"custom_id":"inbox:open"}
            fresh=Obj(author=bot.user,embeds=[card["embed"]],edit=AsyncMock())
            channel.fetch_message=AsyncMock(return_value=fresh)
            await MailCards(bot).view().children[-1].callback(interaction)
            assert client.open_mail.await_count == 2
            interaction.response.defer.assert_awaited_once_with()
            interaction.followup.send.assert_not_awaited()
            assert "private example" in fresh.edit.await_args.kwargs["embeds"][1].description
            client.open_mail.return_value["revision"]="later/2/later"
            await deliver(7,"later")
            await deliver(4,"older")
            partial.edit.assert_awaited_once()
            await bot.mail_cards.answered(runtime,guild,"abc","xyz")
            assert not (await store.mail_card("s","abc"))["answered"]
            await bot.mail_cards.answered(runtime,guild,"abc","later",body="Our reply")
            assert (await store.mail_card("s","abc"))["answered"]
            client.open_mail.return_value["revision"]="again/3/again"
            fresh.embeds=partial.edit.await_args.kwargs["embeds"]
            await deliver(9,"again")
            successor=fresh.edit.await_args.kwargs
            assert successor["view"] is None
            summary=successor["embeds"][0]
            assert "/5/22/66" in summary.description
            assert not summary.footer.text and "Open" not in summary.description
            assert await store.mail_for_card("s",66) == "abc"
        finally:
            await store.close()
    asyncio.run(run())


def test_reconcile_without_mail_content_or_duplicate_cards(tmp_path):
    import time
    async def run():
        store = BotStore(str(tmp_path / "mail.db"))
        await store.connect()
        try:
            card = Obj(id=67,edit=AsyncMock())
            channel = Obj(get_partial_message=lambda _:card, permissions_for=lambda _:Obj(view_channel=False),
                          send=AsyncMock(return_value=card))
            guild = Obj(default_role=1,get_channel=lambda _:channel)
            cfg = Obj(discord_mail_channel_id=22,reddit_mod_accounts={42:"ExampleMod"},reddit_subreddit="examplesub")
            signal = dict(cid="abc",event="xyz",at=int(time.time()*1000)-120000,answered=False)
            client = Obj(inbox=AsyncMock(),mail_signals=AsyncMock(return_value=[signal,dict(signal,cid="old",at=1)]))
            rt = Obj(setup_id="s",settings=cfg,reddit=client,allowed_role_ids={10})
            authorize(guild, channel)
            client.open_mail=AsyncMock(return_value=dict(id="abc",member="Guest",subject="test",canReply=True,
                revision="v/1/xyz",messages=[dict(text="My post was removed",mod=False)],single=True))
            cards = MailCards(Obj(store=store,user=Obj(id=41)))
            channel._overwrites.append(Obj(id=99,allow=1024,is_role=lambda:False))
            await cards.reconcile(rt,guild)
            client.open_mail.assert_not_awaited()
            channel._overwrites.pop()
            await cards.reconcile(rt,guild)
            await cards.reconcile(rt,guild)
            channel.send.assert_awaited_once()
            assert channel.send.await_args.kwargs["silent"]
            client.inbox.assert_not_awaited()
            assert await store.mail_for_card("s",67) == "abc"
            signal["answered"]=True
            client.open_mail.return_value.update(canReply=False,lastMemberId="xyz",archived=True)
            client.open_mail.return_value["messages"].append(dict(mod=True,text="Checked and replied"))
            await cards.reconcile(rt,guild)
            await cards.reconcile(rt,guild)
            card.edit.assert_awaited_once()
            data=card.edit.await_args.kwargs["embeds"][0]
            assert "Closed" in data.description and "My post" in data.description
            assert data.fields[0].value=="Checked and replied"
            assert (await store.mail_card("s","abc"))["answered"]
        finally:
            await store.close()
    asyncio.run(run())


def test_embed_mentions_and_suggestion():
    from reddit_mod_from_discord.discord_ui.mail_cards import inbox_embed
    thread = dict(subject="Post", member="Guest", single=True, canReply=True,
                  messages=[dict(mod=False,text="@everyone my post was removed")])
    embed, draft = inbox_embed("example",thread,datetime.now(timezone.utc))
    assert "@everyone" not in embed.description
    assert draft and embed.fields[-1].value == draft
    thread["messages"][0]["text"]="a"*7000
    embed, draft = inbox_embed("example",thread,datetime.now(timezone.utc))
    assert draft is None and len(embed.description)<4096



def test_second_bot_requires_exact_id_and_bot_identity(monkeypatch):
    from reddit_mod_from_discord.discord_ui.mail_cards import private_inbox

    async def check():
        guild = Obj(default_role=1, fetch_member=AsyncMock(return_value=Obj(bot=True)))
        rt = Obj(settings=Obj(reddit_mod_accounts={42:"ExampleMod"}), allowed_role_ids={10})
        channel = Obj(permissions_for=lambda _:Obj(view_channel=False),
                      _overwrites=[Obj(id=65,allow=1024,is_role=lambda:False)])
        monkeypatch.setenv("DISCORD_MAIL_BOT_VIEWERS", "6,5")
        assert not await private_inbox(channel,rt,guild,41)
        monkeypatch.setenv("DISCORD_MAIL_BOT_VIEWERS", "65")
        assert await private_inbox(channel,rt,guild,41)
        guild.fetch_member.return_value.bot = False
        assert not await private_inbox(channel,rt,guild,41)
    asyncio.run(check())


def test_plan_for_appeal_uses_the_date_and_an_existing_decision():
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    thread = dict(canReply=True,messages=[
        dict(mod=True,text="We can't unban you. Request again in 6 months.",date="2090-08-31T00:00:00Z"),
        dict(mod=False,text="Can you clarify?")])
    plan=plan_for(thread)
    assert plan.close and not plan.post and "Feb 28, 2091" in plan.draft
    thread["messages"][0]["text"]="We cannot unban you yet. Appeal again in six months."
    assert plan_for(thread).close
    thread["messages"][0]["text"]="We cannot unban you. Please request it again in six months."
    assert plan_for(thread).close
    thread["messages"][0]["text"]="Your appeal is pending."
    assert not plan_for(dict(thread,subject="Example")).close


def test_action_plan_and_stale_guard():
    from reddit_mod_from_discord.discord_ui.mail_cards import Decision, inbox_embed, fingerprint
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    async def run():
        item = dict(id="t3_abc",status="removed",label="Skill example",linked=False,restorable=True,
                    excerpt="I wonder if this is worth it in my build.")
        thread = dict(subject="Post",id="xyz",member="Guest",single=True,canReply=True,revision="a/1/abc",
                      messages=[dict(mod=False,text="Could you check?")],context=[item])
        history = ["2026 UTC - u/AutoModerator: removelink [modlog] ([Warning] Price Check Thread: this is worth)"]
        cards=MailCards(Obj(store=Obj(list_modlog_entries=AsyncMock(return_value=history))))
        cards.answered=AsyncMock()
        cards.refresh=AsyncMock()
        client=Obj(open_mail=AsyncMock(return_value=thread),resolve_mail=AsyncMock(return_value=dict(approved=True)))
        runtime=Obj(setup_id="a",reddit=client)
        from reddit_mod_from_discord.discord_ui.mail import add_history
        await add_history(cards.bot.store,"a",thread)
        from reddit_mod_from_discord.discord_ui.mail_advice import choose
        from reddit_mod_from_discord.discord_ui.mail_cards import binding
        plan=choose(thread,dict(action="restore",why="Filter missed the context.",reply="Sorry, our filter missed that."),
                    dict(grounded=.98,reply=.97,resolve=.99))
        embed,draft=inbox_embed("example",thread,None,plan)
        assert plan.post=="t3_abc" and "https://redd.it/abc" in embed.fields[0].value
        assert "filter" in draft and "send a link" not in draft
        tag=fingerprint("xyz","a/1/abc",draft)
        button=cards.view(plan=plan,tag=tag).children[1]
        restored=await Decision.from_custom_id(None,button.item,button.template.fullmatch(button.custom_id))
        assert restored.tag==tag and restored.op=="approve"
        row=dict(revision="a/1/abc",suggestion=draft,event="abc",decision=binding(thread,plan))
        await cards.apply_decision(runtime,None,"xyz",row,"approve",None)
        client.resolve_mail.assert_awaited_once_with("xyz","a/1/abc",close=False,body=None,post="t3_abc")
        cards.refresh.assert_awaited_once()
        client.resolve_mail.return_value=dict(approved=True,sent=True,closed=False)
        result=await cards.apply_decision(runtime,None,"xyz",row,"restore","edited")
        assert result is None
        assert "unconfirmed" in cards.answered.await_args.args[4]
        assert cards.answered.await_args.kwargs["body"]=="edited"
        client.resolve_mail.assert_awaited_with("xyz","a/1/abc",close=True,body="edited",post="t3_abc")
        thread["revision"]="b/2/xyz"
        await cards.apply_decision(runtime,None,"xyz",row,"restore","edited")
        assert client.resolve_mail.await_count==2
        history.append("2026 UTC - u/OtherMod: removelink [modlog]")
        await add_history(cards.bot.store,"a",thread)
        assert not plan_for(thread).post
    asyncio.run(run())


def test_prefilled_reply_updates_same_card_without_success_message():
    from reddit_mod_from_discord.discord_ui.mail_cards import fingerprint
    async def run():
        card = Obj(id=123,author=Obj(id=41),edit=AsyncMock())
        channel = Obj(get_partial_message=lambda _:card,permissions_for=lambda _:Obj(view_channel=False))
        guild = Obj(id=5,default_role=1,get_channel=lambda _:channel)
        authorize(guild,channel)
        cfg = Obj(reddit_subreddit="examplesub",discord_mod_channel_id=11,discord_mail_channel_id=22,
                  reddit_mod_accounts={42:"ExampleMod"})
        thread = dict(id="abc",member="Guest",subject="Test",lastMemberId="xyz",
                      messages=[dict(text="my question",mod=False)])
        client = Obj(inbox=AsyncMock(),reply_to_mail=AsyncMock(return_value=True),open_mail=AsyncMock(return_value=thread))
        rt = Obj(setup_id="s",settings=cfg,reddit=client,allowed_role_ids={10})
        row = dict(answered=False,card=123,revision="a/1/xyz",event="xyz",suggestion="My draft",decision="reply/000")
        store = Obj(mail_for_card=AsyncMock(return_value="abc"),mail_card=AsyncMock(return_value=row),
                    mark_mail_answered=AsyncMock())
        bot = Obj(store=store,user=card.author,_get_runtimes_for_guild=lambda _: [rt])
        bot.mail_cards = cards = MailCards(bot)
        i=Obj(guild_id=5,guild=guild,channel_id=22,message=card,user=Mock(spec=discord.Member,id=42,roles=[Obj(id=10)]),
              response=AsyncMock(),followup=AsyncMock(),data={"custom_id":"inbox:reply"})
        await cards.compose(i)
        modal=i.response.send_modal.await_args.args[0]
        assert modal.body.default=="My draft"
        modal.body._value="My edited answer"
        await modal.on_submit(i)
        client.reply_to_mail.assert_awaited_once_with("abc","a/1/xyz","My edited answer")
        data=card.edit.await_args.kwargs["embeds"][0]
        assert "my question" in data.description and "Open" in data.description
        assert data.fields[0].value=="My edited answer"
        i.response.defer.assert_awaited_once_with()
        i.followup.send.assert_not_awaited()
        row["answered"]=True
        await modal.on_submit(i)
        assert client.reply_to_mail.await_count==1
        assert i.followup.send.await_args.kwargs["ephemeral"]
        row.update(answered=False,decision="t3_abc/000",suggestion="Restored")
        await cards.compose(i)
        assert not i.response.send_modal.await_args.args[0].body.default
        tag=fingerprint("abc",row["revision"],row["suggestion"],row["decision"])
        await cards.decide(i,"restore",tag)
        assert i.response.send_modal.await_args.args[0].body.default=="Restored"
    asyncio.run(run())


def test_member_followup_does_not_erase_question_or_hide_missing_context():
    from reddit_mod_from_discord.discord_ui.mail_cards import inbox_embed
    thread = dict(id="case123",subject="Help",member="Guest",canReply=True,revision="a/4/current",
                  messages=[dict(mod=True,text="Please confirm the post"),
                            dict(mod=False,text="This is the first paragraph.\nSecond paragraph."),
                            dict(mod=False,text="Any updates?")],
                  context=[dict(id="t3_abc",linked=True,status="removed",label="Example",
                                excerpt="More details about the issue")])
    data,_=inbox_embed("examplesub",thread,None)
    assert data.url.endswith("/case123")
    assert "first paragraph.\n> Second" in data.description and "Any updates?" in data.description
    assert "hidden" in data.description and "confirm the post" in data.fields[0].value
    assert "More details" in data.fields[1].value
    thread["revision"]="a/3/current"
    assert "hidden" not in inbox_embed("examplesub",thread,None)[0].description


def test_archive_and_ordinary_reply_choices():
    from reddit_mod_from_discord.discord_ui.mail_cards import Plan,binding,fingerprint
    async def run():
        client=Obj(inbox=AsyncMock(),open_mail=AsyncMock(return_value=dict(revision="a/1/xyz",canReply=True)),
                   resolve_mail=AsyncMock(return_value=dict(closed=True,sent=True)))
        cfg=Obj(discord_mail_channel_id=22,discord_mod_channel_id=11,reddit_subreddit="examplesub",
                reddit_mod_accounts={42:"ExampleMod"})
        rt=Obj(setup_id="s",settings=cfg,reddit=client,allowed_role_ids={10})
        plan=Plan("Ask","What happened?")
        row=dict(event="xyz",revision="a/1/xyz",decision=binding({},plan),answered=False,card=22,suggestion=plan.draft)
        tag=fingerprint("a",row["revision"],plan.draft,row["decision"])
        store=Obj(mail_for_card=AsyncMock(return_value="a"),mail_card=AsyncMock(return_value=row))
        bot=Obj(user=Obj(id=41),store=store,_get_runtimes_for_guild=lambda _:[rt])
        cards=MailCards(bot)
        cards.answered=AsyncMock(return_value=True)
        i=Obj(guild_id=5,guild=Obj(),channel_id=22,message=Obj(id=22,author=bot.user),
              user=Mock(spec=discord.Member,id=42,roles=[Obj(id=10)]),response=AsyncMock(),followup=AsyncMock())
        client.resolve_mail.return_value=dict(closed=True,sent=False)
        await cards.decide(i,"close",tag)
        i.response.defer.assert_awaited_once()
        i.response.send_modal.assert_not_awaited()
        client.resolve_mail.assert_awaited_once_with("a","a/1/xyz",close=True,body=None,post=None)
        assert cards.answered.await_args.args[4]=="Closed"
        assert cards.answered.await_args.kwargs["body"] is None
        i.followup.send.assert_not_awaited()
        client.resolve_mail.reset_mock()
        client.resolve_mail.return_value=dict(closed=True,sent=True)
        await cards.decide(i,"explain",tag)
        modal=i.response.send_modal.await_args.args[0]
        assert modal.body.default==plan.draft
        await modal.on_submit(i)
        client.resolve_mail.assert_awaited_once_with("a","a/1/xyz",close=True,body=plan.draft,post=None)
        i.followup.send.assert_not_awaited()
        client.resolve_mail.reset_mock()
        client.open_mail.return_value["revision"]="a/2/new"
        await cards.decide(i,"close",tag)
        client.resolve_mail.assert_not_awaited()
        assert "changed" in i.followup.send.await_args.args[0]
        for kind in (plan,Plan("",plan.draft,close=True),Plan("",plan.draft,post="t3_abc"),Plan("",plan.draft,post="t3_abc",manual=True)):
            buttons=[getattr(b,"item",b) for b in cards.view(draft=True,plan=kind,tag=tag).children]
            assert sum(b.style!=discord.ButtonStyle.secondary for b in buttons)==1
            if kind.manual:
                assert all(b.label!="Approve only" for b in buttons)
    asyncio.run(run())


def test_repeat_requires_exact_message_and_member_in_same_setup(tmp_path):
    from reddit_mod_from_discord.discord_ui.mail_tools import repeat_key
    async def run():
        store=BotStore(str(tmp_path/"repeat.db"))
        await store.connect()
        try:
            data=dict(member="Guest",subject="Hello",single=True,canReply=True,messages=[dict(text="A question")])
            digest=repeat_key(data)
            assert digest and repeat_key(dict(data,member="Another"))!=digest
            assert repeat_key(dict(data,messages=[dict(text="A question!")]))!=digest
            assert not repeat_key(dict(data,single=False))
            await store.save_mail_card("s","a","event",100,77)
            await store.remember_digest("s","a","event",digest)
            assert await store.find_repeat("s","b",digest,100+(11000<<22))==("a",77)
            assert not await store.find_repeat("s","b",digest,100+(121000<<22))
            assert not await store.find_repeat("other","b",digest,100)
            assert not await store.find_repeat("s","a",digest,100)
        finally:
            await store.close()
    asyncio.run(run())


def test_comment_restoration_uses_permalink_and_latest_filter_only():
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    from reddit_mod_from_discord.discord_ui.mail import add_history
    async def run():
        item=dict(id="t1_abc",path="/r/examplesub/comments/page/title/abc/",restorable=True,linked=True,status="removed")
        thread=dict(canReply=True,subject="Review",messages=[dict(text="Please check",mod=False)],context=[item])
        history=["2026 UTC - u/AutoModerator: removecomment [modlog] (Example rule)"]
        store=Obj(list_modlog_entries=AsyncMock(return_value=history))
        await add_history(store,"s",thread)
        plan=plan_for(thread)
        assert plan.post=="t1_abc" and "comment" in plan.draft and item["path"] in plan.draft
        item["linked"]=False
        assert not plan_for(thread).post
        item["linked"]=True
        history.append("2026 UTC - u/OtherMod: removecomment [modlog]")
        await add_history(store,"s",thread)
        assert not plan_for(thread).post
    asyncio.run(run())


def test_older_archive_reconciles_without_a_reply(tmp_path):
    async def run():
        store=BotStore(str(tmp_path/"sync.db"))
        await store.connect()
        try:
            await store.save_mail_card("s","abc","event",1,22,revision="a/1/event")
            thread=dict(id="abc",member="Guest",subject="Hello",archived=True,lastMemberId="event",messages=[dict(text="Question",mod=False)])
            card=Obj(edit=AsyncMock())
            ch=Obj(permissions_for=lambda _:Obj(view_channel=False),get_partial_message=lambda i:card)
            guild=Obj(get_channel=lambda _:ch,default_role=1)
            authorize(guild,ch)
            rt=Obj(setup_id="s",reddit=Obj(open_mail=AsyncMock(return_value=thread)),allowed_role_ids={10},
                   settings=Obj(discord_mail_channel_id=11,reddit_mod_accounts={42:"Mod"},reddit_subreddit="examplesub"))
            cards=MailCards(Obj(user=Obj(id=41),store=store))
            await cards.sync_known(rt,guild)
            assert "Closed" in card.edit.await_args.kwargs["embeds"][0].description
            assert not await store.tracked_mail("s")
        finally:
            await store.close()
    asyncio.run(run())


def test_unmatched_followup_explains_why_no_draft():
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    thread=dict(canReply=True, subject="New idea", context=[], single=False,
                messages=[dict(mod=True, text="Tell us more about the garden."),
                          dict(mod=False, text="The flowers are blue.")])
    plan=plan_for(thread)
    assert plan.why and not plan.draft and not plan.close and not plan.post


def test_closed_followup_keeps_earlier_reply_in_order():
    from reddit_mod_from_discord.discord_ui.mail_cards import receipt
    thread=dict(member="Guest",subject="Gardening",archived=True,messages=[
        dict(mod=False,text="Where can I plant?"),
        dict(mod=True,text="Try the greenhouse."),
        dict(mod=False,text="I'll try that.")])
    card=receipt("examplesub",thread,"Closed")
    assert card.description.index("plant") < card.description.index("greenhouse") < card.description.index("try that")
    assert "Member follow-up" in card.description and "No further reply" in card.footer.text
    assert not card.fields
    thread["messages"].append(dict(mod=True,text="Good luck!"))
    card=receipt("examplesub",thread,"Replied")
    assert card.fields[0].value=="Good luck!" and "greenhouse" in card.description


def test_archived_duplicate_links_to_current_original_in_same_setup(tmp_path):
    async def run():
        store=BotStore(str(tmp_path/"copies.db"))
        await store.connect()
        try:
            await store.save_mail_card("s","first","a",1,21)
            await store.save_mail_card("s","copy","b",2,22,duplicate_of="first")
            await store.save_mail_card("other","first","c",3,88)
            await store.save_mail_card("s","first","d",4,23)
            card=Obj(edit=AsyncMock())
            ch=Obj(id=11,permissions_for=lambda _:Obj(view_channel=False),get_partial_message=lambda i:card)
            guild=Obj(id=5,get_channel=lambda _:ch,default_role=1)
            authorize(guild,ch)
            rt=Obj(setup_id="s",allowed_role_ids={10},settings=Obj(
                discord_mail_channel_id=11,reddit_mod_accounts={42:"Mod"},reddit_subreddit="examplesub"))
            cards=MailCards(Obj(user=Obj(id=41),store=store))
            thread=dict(id="copy",member="Guest",subject="Hello",lastMemberId="b",messages=[dict(text="Question",mod=False)])
            assert await cards.answered(rt,guild,"copy","b","Closed",thread=thread)
            data=card.edit.await_args.kwargs["embeds"][0]
            assert "Duplicate closed" in data.description and "/5/11/23" in data.description
            assert "Question" not in data.description and not data.fields
            await store.save_mail_card("s","copy","new",5,24)
            assert (await store.mail_card("s","copy"))["duplicate_of"] is None
        finally:
            await store.close()
    asyncio.run(run())


def test_close_after_team_reply_is_bound_to_exact_visible_turn(tmp_path):
    from reddit_mod_from_discord.discord_ui.mail_cards import fingerprint

    async def run():
        store = BotStore(str(tmp_path / "mail.db"))
        await store.connect()
        try:
            await store.save_mail_card(
                "a",
                "cid",
                "userturn",
                1,
                22,
                revision="t/1/userturn",
                suggestion="old",
                decision="close/hash",
            )
            await store.mark_mail_answered(
                "a", "cid", "userturn", revision="t/2/teamturn"
            )
            row = await store.mail_card("a", "cid")
            thread = dict(
                canArchive=True, revision="t/2/teamturn", lastMemberId="userturn"
            )
            client = Obj(
                inbox=AsyncMock(),
                open_mail=AsyncMock(return_value=thread),
                resolve_mail=AsyncMock(return_value=dict(closed=True, sent=False)),
            )
            cfg = Obj(
                discord_mail_channel_id=22,
                discord_mod_channel_id=11,
                reddit_subreddit="examplesub",
                reddit_mod_accounts={42: "ExampleMod"},
            )
            rt = Obj(setup_id="a", settings=cfg, reddit=client, allowed_role_ids={10})
            cards = MailCards(
                Obj(
                    user=Obj(id=41), store=store, _get_runtimes_for_guild=lambda _: [rt]
                )
            )
            cards.answered = AsyncMock(return_value=True)
            buttons = cards.stored_view("cid", row, None).children
            tag = fingerprint("cid", thread["revision"], None, "after")
            assert {x.custom_id for x in buttons} == {
                "inbox:open",
                "case:archive:" + tag,
                "case:follow:" + tag, "case:waitnote:" + tag,
            }
            assert row["suggestion"] is None
            i = Obj(
                guild_id=5,
                guild=Obj(),
                channel_id=22,
                message=Obj(id=22, author=Obj(id=41)),
                user=Mock(spec=discord.Member, id=42, roles=[Obj(id=10)]),
                response=AsyncMock(),
                followup=AsyncMock(),
            )
            await cards.decide(i, "archive", tag)
            client.resolve_mail.assert_awaited_once_with(
                "cid", "t/2/teamturn", close=True, body=None, post=None
            )
            client.resolve_mail.reset_mock()
            thread.update(lastMemberId="next")
            await cards.decide(i, "archive", tag)
            await cards.decide(i, "explain", tag)
            i.response.send_modal.assert_not_awaited()
            client.resolve_mail.assert_not_awaited()
            await store.mark_mail_answered("a", "cid", "userturn", closed=True)
            closed = await store.mail_card("a", "cid")
            assert [
                x.custom_id for x in cards.stored_view("cid", closed, None).children
            ] == ["inbox:open", "case:reopen:"+fingerprint("cid","userturn",None,"closed")]
        finally:
            await store.close()

    asyncio.run(run())


def test_notices_and_latest_member_intent(monkeypatch):
    from reddit_mod_from_discord.discord_ui.mail_cards import inbox_embed, binding
    from reddit_mod_from_discord.discord_ui.mail import add_history
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for

    async def run():
        t = dict(
            member="Example",
            subject="Help",
            canReply=True,
            messages=[
                dict(mod=False, text="Can we talk about the ban?"),
                dict(mod=False, text="I saw the notice, thanks for explaining."),
            ],
            appealInfo=dict(banned=True, permanent=False, until="2030-01-01"),
        )
        plan = plan_for(t)
        assert plan.archive_first and binding(t, plan).startswith("ack/")
        rendered = MailCards(Obj()).view(plan=plan, draft=True, tag="a" * 20)
        assert rendered.children[0].item.label == "Close only"
        t["messages"][-1]["text"] += " But I still have a question."
        assert not plan_for(t).archive_first
        item = dict(id="t3_abc", label="Example", status="locked", linked=False)
        t = dict(
            canReply=True,
            member="Example",
            subject="Lock",
            context=[item],
            single=True,
            messages=[dict(mod=False, text="Why locked?")],
        )
        monkeypatch.setenv("MAIL_AUTOMATIC_LOCK_ACCOUNTS", "ExampleBot")
        store = Obj(
            list_modlog_entries=AsyncMock(
                return_value=["2026 UTC - u/ExampleBot: lock [modlog]"]
            )
        )
        await add_history(store, "x", t)
        assert "automatically" in plan_for(t).draft
        item.update(status="approved", history=" • Log: reddit removed → approved")
        t["subject"] = "Please approve"
        assert (
            "Reddit itself" in plan_for(t,just_approved="t3_abc").draft and "approved now" in plan_for(t,just_approved="t3_abc").draft
        )
        item.update(
            id="t1_def",
            status="removed",
            linked=True,
            notice="Check the rule",
            path="/r/examplesub/comments/abc/title/def/",
            noticePath="/r/examplesub/comments/abc/title/ghi/",
            restorable=True,
            label="I went to BlueTown this year.",
            filter="Referral code: BlueTown",
        )
        t["messages"][0]["text"] = (
            "https://reddit.com/r/examplesub/comments/abc/title/ghi/?tracking=hidden"
        )
        plan = plan_for(t)
        card, _ = inbox_embed("examplesub", t, None, plan)
        assert plan.post == "t1_def" and "BlueTown" in plan.draft
        assert "tracking" not in card.description
        assert "/ghi/" in card.fields[0].value and "/def/" in card.fields[0].value

    asyncio.run(run())


def test_overturn_appeal_only_from_verified_card_with_edited_reply():
    from reddit_mod_from_discord.discord_ui.mail_cards import Plan, binding, fingerprint, inbox_embed, LIFT_COPY
    async def run():
        t=dict(id="abc",subject="Ban question",lastMemberId="msg",member="Guest",
               messages=[dict(mod=False,text="Please review")],canReply=True,revision="t/1/msg",
               banKey="a"*24,appealInfo=dict(banned=True))
        plan=Plan("Reconsider", "We lifted your ban.", overturn=True)
        store=Obj(mail_for_card=AsyncMock(return_value="abc"),mail_card=AsyncMock())
        client=Obj(inbox=AsyncMock(),open_mail=AsyncMock(return_value=t),resolve_mail=AsyncMock(),
                   lift_ban=AsyncMock(return_value=dict(unbanned=True,sent=True,closed=True,noted=True)))
        cfg=Obj(discord_mail_channel_id=22,discord_mod_channel_id=11,reddit_subreddit="examplesub",
                reddit_mod_accounts={42:"ExampleMod"})
        rt=Obj(setup_id="s",settings=cfg,reddit=client,allowed_role_ids={10})
        bot=Obj(user=Obj(id=41),store=store,_get_runtimes_for_guild=lambda _:[rt])
        cards=MailCards(bot)
        cards.answered=AsyncMock(return_value=True)
        i=Obj(guild_id=5,guild=Obj(),channel_id=22,message=Obj(id=22,author=bot.user),
              user=Mock(spec=discord.Member,id=42,roles=[Obj(id=10)]),response=AsyncMock(),followup=AsyncMock())
        for choice in [Plan("Review", "An ordinary answer."),plan]:
            row=dict(event="msg",revision=t["revision"],decision=binding(t,choice),answered=False,card=22,suggestion=choice.draft)
            store.mail_card.return_value=row
            embed,draft=inbox_embed("examplesub",t,None,choice)
            i.message.embeds=[embed]
            tag=fingerprint("abc",t["revision"],draft,row["decision"])
            assert "case:unban:"+tag in [x.custom_id for x in cards.stored_view("abc",row,embed).children]
            await cards.decide(i,"unban",tag)
            modal=i.response.send_modal.await_args.args[0]
            assert modal.body.default==(plan.draft if choice.overturn else LIFT_COPY)
            assert not modal.note.required
            assert modal.note.default is None
            client.lift_ban.assert_not_awaited()
        modal.body._value="Edited reply"
        modal.note._value="Private reason"
        await modal.on_submit(i)
        client.lift_ban.assert_awaited_once_with("abc",t["revision"],"a"*24,"Edited reply","Private reason")
        assert cards.answered.await_args.kwargs["body"]=="Edited reply"
        assert "Note saved" in cards.answered.await_args.args[-1]
        i.followup.send.assert_not_awaited()
        client.lift_ban.reset_mock()
        t["banKey"]="b"*24
        await modal.on_submit(i)
        client.lift_ban.assert_not_awaited()
        client.resolve_mail.assert_not_awaited()
        assert "No action" in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_internal_note_is_edited_separately_and_never_passed_to_a_reply():
    from reddit_mod_from_discord.discord_ui.mail_cards import DecisionReply,binding,Plan
    async def run():
        cards=MailCards(Obj(store=Obj()))
        cards.answered=AsyncMock(return_value=True)
        cards.refresh=AsyncMock()
        t=dict(id="abc",canReply=True,revision="v",lastMemberId="e",context=[],accountRules=["conduct"])
        api=Obj(open_mail=AsyncMock(return_value=t),private_mail_note=AsyncMock(),resolve_mail=AsyncMock(),reply_to_mail=AsyncMock())
        runtime=Obj(setup_id="s",reddit=api)
        row=dict(event="e",answered=False,revision="v",decision=binding(t,Plan("",archive_first=True)))
        for action in ["note","noteclose"]:
            close=action=="noteclose"
            modal=DecisionReply(cards,42,99,action,"a"*20,"Private draft","member","community")
            assert "Mods only" in modal.body.label and modal.body.default=="Private draft"
            api.private_mail_note.return_value=dict(noted=True,closed=close)
            assert await cards.apply_decision(runtime,None,"abc",row,action,"Edited internal note") is None
            api.private_mail_note.assert_called_with("abc","v","Edited internal note",close=close)
        cards.answered.assert_awaited_once()
        cards.refresh.assert_awaited_once()
        t["accountRules"]=["evasion"]
        assert "changed" in await cards.apply_decision(runtime,None,"abc",row,"noteclose","Edited internal note")
        assert api.private_mail_note.await_count==2
        api.resolve_mail.assert_not_awaited()
        api.reply_to_mail.assert_not_awaited()
        cards.view(plan=Plan("","text",post="t3_a"),tag="a"*20,page=1,count=3)
    asyncio.run(run())


def test_refresh_starts_with_newest_unanswered_then_rotates(tmp_path):
    async def run():
        store=BotStore(str(tmp_path/"queue"))
        await store.connect()
        try:
            for mid in (1,2,3,4):
                await store.save_mail_card("s",str(mid),"e",mid,mid)
            await store.mark_mail_answered("s","4","e",closed=False)
            assert [x["card"] for x in await store.tracked_mail("s")]==[3,2,1,4]
        finally:
            await store.close()
    asyncio.run(run())


def test_close_only_follows_the_member_turn_not_sample_or_private_note():
    async def run():
        cards=MailCards(Obj())
        cards.answered=AsyncMock(return_value=True)
        original=dict(event="same",answered=False,decision="ack/old",revision="early/1/same")
        current=dict(canReply=True,revision="later/2/same/note:123",lastMemberId="same",
                     context=[dict(id="t3_moved")],accountRules=["conduct"])
        api=Obj(open_mail=AsyncMock(return_value=current),resolve_mail=AsyncMock(return_value={"closed":True}))
        rt=Obj(reddit=api)
        assert await cards.apply_decision(rt,None,"abc",original,"close",None) is None
        api.resolve_mail.assert_awaited_once_with("abc",current["revision"],close=True,body=None,post=None)
        for change in [dict(canReply=False),dict(lastMemberId="new"),dict(archived=True),dict(revision="later/3/other")]:
            api.open_mail.return_value=dict(current,**change)
            assert "changed" in await cards.apply_decision(rt,None,"abc",original,"close",None)
        assert api.resolve_mail.await_count==1
    asyncio.run(run())


def test_lifted_appeal_followup_and_fresh_questions():
    from reddit_mod_from_discord.discord_ui import mail_advice, mail_cards, mail_plan
    from reddit_mod_from_discord.discord_ui.mail_topics import analysis
    prior = [{"mod":False,"text":"Can I appeal?"},
             {"mod":True,"text":"We took another look and lifted your ban."}]
    ack = {"mod":False,"text":"Thanks everyone! I'll be more careful next time."}
    thread = dict(member="Member",subject="Ban appeal",canReply=True,
                  messages=prior+[ack],appealInfo=dict(banned=False),id="abc")
    plan = asyncio.run(mail_advice.recommend(Obj(setup_id="sample"), None, thread))
    assert plan.archive_first and not plan.draft
    assert plan == mail_plan.plan_for(thread)
    card=analysis(mail_cards.inbox_embed("sample", thread, None, plan)[0])
    assert [f.name for f in card.fields]==["Recommendation","Appeal context"]
    for messages in [prior+[ack,dict(mod=False,text="Please restore my comment too")],
                     prior+[dict(mod=False,text="Thanks, I still cannot post")],
                     prior+[dict(mod=False,text="Thanks. What about the strike?")],
                     prior[:1]+[ack]]:
        plan=mail_plan.plan_for(dict(thread,messages=messages))
        assert not plan.archive_first and "another community" not in plan.why
    assert not mail_plan.unban_ack(dict(thread,appealInfo={"banned":True}))


def test_live_replacement_does_not_offer_second_approval():
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    item=dict(id="t3_old",status="removed",linked=False,filter="Price Check Thread",
              label="Trading works",restoreBlock="duplicate",replacement="t3_new",match="title")
    thread=dict(canReply=True,context=[item],messages=[dict(text="My submission was hidden",mod=False)])
    plan=plan_for(thread)
    assert not plan.post and plan.close and "https://redd.it/new" in plan.draft
    assert "different text" in plan.why and plan.draft.startswith("Hey!")
    item.pop("replacement")
    assert not plan_for(thread).draft and not plan_for(thread).post


def test_recover_late_member_once_even_when_listing_is_down(tmp_path):
    from datetime import timedelta

    async def run():
        store=BotStore(str(tmp_path/"reopen.db"))
        await store.connect()
        try:
            now=datetime.now(timezone.utc)
            original=discord.utils.time_snowflake(now-timedelta(days=7))
            await store.save_mail_card("s","abc","first",original,22,revision="a/1/first")
            await store.mark_mail_answered("s","abc","first",closed=True)
            member=dict(mod=False,date=(now-timedelta(hours=2)).isoformat(),text="Another question")
            thread=dict(id="abc",member="Guest",subject="Question",archived=False,lastMemberId="second",
                        canReply=True,revision="b/3/second",messages=[member])
            api=Obj(mail_signals=AsyncMock(side_effect=TimeoutError),open_mail=AsyncMock(return_value=thread),inbox=AsyncMock())
            ch=Obj(permissions_for=lambda _:Obj(view_channel=False),send=AsyncMock(return_value=Obj(id=22)))
            guild=Obj(get_channel=lambda _:ch,default_role=1)
            authorize(guild,ch)
            rt=Obj(setup_id="s",reddit=api,allowed_role_ids={10},
                   settings=Obj(discord_mail_channel_id=11,reddit_mod_accounts={42:"Mod"},reddit_subreddit="examplesub"))
            cards=MailCards(Obj(user=Obj(id=41),store=store))
            cards.content=AsyncMock(return_value=(discord.Embed(),None,"b/3/second",None,None))
            for invalid in [dict(id="other"),dict(archived=True),dict(canReply=False),dict(revision="b/3/first"),
                            dict(messages=[dict(member,mod=True)]),dict(messages=[dict(member,date=(now-timedelta(days=8)).isoformat())]),
                            dict(lastMemberId="first",privateUpdate=True)]:
                api.open_mail.return_value=dict(thread,**invalid)
                await cards.reconcile(rt,guild)
            ch.send.assert_not_awaited()
            api.open_mail.return_value=thread
            await asyncio.gather(cards.reconcile(rt,guild),cards.reconcile(rt,guild))
            ch.send.assert_awaited_once()
            row=await store.mail_card("s","abc")
            assert row["event"]=="second" and not row["answered"] and not row["closed"]
        finally:
            await store.close()
    asyncio.run(run())


def test_mail_counts_have_no_identifiers_or_content(tmp_path):
    import time
    from reddit_mod_from_discord import mail_metrics

    async def run():
        store=BotStore(str(tmp_path/"counts.db"))
        await store.connect()
        try:
            assert mail_metrics.form_usage(time.monotonic(),None,"body")==("custom","lt10")
            assert mail_metrics.form_usage(time.monotonic()-80,"body"," body ")==("unchanged","60+")
            usage=mail_metrics.form_usage(time.monotonic()-25,"draft","private edit")
            for _ in range(2):
                async with mail_metrics.measure(store,"reply",usage):
                    mail_metrics.checking()
                    mail_metrics.checking(retry=True)
                    mail_metrics.delivery(True)
            async with store._require_conn().execute("SELECT * FROM mail_action_counts") as cur:
                assert [tuple(row)[1:] for row in await cur.fetchall()]==[("reply","edited","10-29","retry","confirmed",2)]
            broken=Obj(count_mail_action=AsyncMock(side_effect=RuntimeError))
            async with mail_metrics.measure(broken,"close"):
                mail_metrics.delivery(True)
            broken.count_mail_action.assert_awaited_once()
        finally:
            await store.close()
    asyncio.run(run())


def test_single_item_decision_after_filter_hold_refreshes_without_sending():
    from reddit_mod_from_discord.discord_ui.mail_cards import binding, evidence_changed, Plan
    from reddit_mod_from_discord.discord_ui.mail import add_history

    async def run():
        history=["2026 UTC - u/reddit: removelink [modlog] (Reputation Filter)"]
        store=Obj(list_modlog_entries=AsyncMock(return_value=history))
        thread=dict(canReply=True,revision="same/1/abc",lastMemberId="abc",accountRules=[],
                    messages=[dict(mod=False,text="Can you look at this?")],
                    context=[dict(id="t3_sample",status="removed",linked=True)])
        await add_history(store,"example",thread)
        row=dict(event="abc",revision=thread["revision"],decision=binding(thread,Plan("",close=True)))
        assert not await evidence_changed(store,"example",thread,row)
        history.append("2026 UTC - u/OtherMod: removelink [modlog]")
        assert await evidence_changed(store,"example",thread,row)
        cards=MailCards(Obj(store=store))
        cards.refresh=AsyncMock(return_value=True)
        api=Obj(open_mail=AsyncMock(return_value=thread),resolve_mail=AsyncMock())
        runtime=Obj(setup_id="example",reddit=api)
        message=await cards.apply_decision(runtime,None,"mail",row,"explain","Hey! Test")
        assert "refreshed" in message and "Nothing sent" in message
        cards.refresh.assert_awaited_once()
        api.resolve_mail.assert_not_awaited()
        row["decision"]=binding(thread,Plan("",close=True))
        assert not await evidence_changed(store,"example",thread,row)
    asyncio.run(run())


def test_log_only_refresh_may_continue_the_same_approved_reply_once():
    from copy import deepcopy
    from reddit_mod_from_discord.discord_ui.mail_cards import binding, Plan
    from reddit_mod_from_discord.discord_ui.mail import add_history

    async def run():
        logs=["2026 UTC - u/reddit: removelink [modlog] (Reputation Filter)"]
        thread=dict(canReply=True,revision="same/1/abc",lastMemberId="abc",
                    messages=[dict(mod=False,text="Could you have another look?")],
                    context=[dict(id="t3_sample",status="removed",linked=True)])
        store=Obj(list_modlog_entries=AsyncMock(return_value=logs),mail_card=AsyncMock())
        plan=Plan("",close=True)
        await add_history(store,"s",thread)
        row=dict(event="abc",card=1,source=2,revision=thread["revision"],suggestion="Hey! Draft.",
                 decision=binding(thread,plan),answered=0,closed=None,duplicate_of=None)
        logs.append("2026 UTC - u/OtherMod: removelink [modlog]")
        await add_history(store,"s",thread)
        new=dict(row,decision=binding(thread,plan))
        assert row["decision"]!=new["decision"]
        cards=MailCards(Obj(store=store))
        cards.refresh=AsyncMock(return_value=True)
        cards.answered=AsyncMock(return_value=True)
        api=Obj(open_mail=AsyncMock(return_value=thread),resolve_mail=AsyncMock(return_value=dict(sent=True,closed=True)))
        runtime=Obj(setup_id="s",reddit=api)
        async def submit(body=row["suggestion"]):
            return await cards.apply_decision(runtime,None,"mail",row,"explain",body)
        for delta in (dict(suggestion="A different draft"),dict(event="other"),dict(revision="new"),
                      dict(answered=1),dict(closed=True),dict(decision="reply/key"),dict(duplicate_of="other")):
            store.mail_card.return_value=dict(new,**delta)
            assert "Nothing sent" in await submit()
        store.mail_card.return_value=new
        assert "Nothing sent" in await submit("Handwritten text")
        changed=deepcopy(thread)
        changed["revision"]="later/2/next"
        api.open_mail.side_effect=[thread,changed]
        assert "Nothing sent" in await submit()
        api.resolve_mail.assert_not_awaited()
        api.open_mail.side_effect=None
        assert await submit() is None
        api.resolve_mail.assert_awaited_once_with("mail",thread["revision"],close=True,post=None,body=row["suggestion"])
    asyncio.run(run())


def test_inbox_rate_limit_before_action_says_nothing_was_written():
    from reddit_mod_from_discord.devvit_client import DevvitApiError
    from reddit_mod_from_discord.discord_ui import mail_cards
    client = Obj(open_mail=AsyncMock(side_effect=DevvitApiError("mailOpen", 429, "slow down")),
                 resolve_mail=AsyncMock())
    result = asyncio.run(mail_cards.MailCards.apply_decision(
        None, Obj(reddit=client), None, "sample", {}, "close", None))
    assert "didn’t take any action" in result
    client.resolve_mail.assert_not_awaited()
