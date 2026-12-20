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
            assert [b.label for b in card["view"].children] == ["Reply","Conversation"]
            client.open_mail.assert_awaited_once_with("abc")
            assert await store.mail_for_card("other",65) is None
            assert await store.mail_for_card("s",65) == "abc"
            interaction = Obj(guild_id=5,channel_id=22,message=Obj(id=65,author=bot.user),
                              user=Mock(spec=discord.Member,id=42,roles=[]),
                              response=AsyncMock(),followup=AsyncMock(),data={"custom_id":"inbox:reply"})
            await MailCards(bot).view().children[0].callback(interaction)
            client.open_mail.assert_awaited_once_with("abc")
            interaction.response.send_modal.assert_not_awaited()
            interaction.user.roles=[Obj(id=10)]
            await MailCards(bot).view().children[0].callback(interaction)
            modal = interaction.response.send_modal.await_args.args[0]
            assert modal.revision == "now/1/xyz"
            await MailCards(bot).view().children[-1].callback(interaction)
            assert client.open_mail.await_count == 2
            assert interaction.followup.send.await_args.kwargs["ephemeral"]
            client.open_mail.return_value["revision"]="later/2/later"
            await deliver(7,"later")
            await deliver(4,"older")
            partial.edit.assert_awaited_once()
            await bot.mail_cards.answered(runtime,guild,"abc","xyz")
            assert not (await store.mail_card("s","abc"))["answered"]
            await bot.mail_cards.answered(runtime,guild,"abc","later")
            assert (await store.mail_card("s","abc"))["answered"]
            client.open_mail.return_value["revision"]="again/3/again"
            await deliver(9,"again")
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
            await cards.reconcile(rt,guild)
            await cards.reconcile(rt,guild)
            card.edit.assert_awaited_once()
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
        embed,draft=inbox_embed("example",thread,None)
        plan=plan_for(thread)
        assert plan.post=="t3_abc" and "https://redd.it/abc" in embed.fields[0].value
        assert "filter" in draft and "send a link" not in draft
        tag=fingerprint("xyz","a/1/abc",draft)
        button=cards.view(plan=plan,tag=tag).children[0]
        restored=await Decision.from_custom_id(None,button.item,button.template.fullmatch(button.custom_id))
        assert restored.tag==tag and restored.op=="approve"
        row=dict(revision="a/1/abc",suggestion=draft,event="abc")
        await cards.apply_decision(runtime,None,"xyz",row,"approve",None)
        client.resolve_mail.assert_awaited_once_with("xyz","a/1/abc",close=False,body=None,post="t3_abc")
        cards.refresh.assert_awaited_once()
        client.resolve_mail.return_value=dict(approved=True,sent=True,closed=False)
        result=await cards.apply_decision(runtime,None,"xyz",row,"restore","edited")
        assert "unconfirmed" in result
        client.resolve_mail.assert_awaited_with("xyz","a/1/abc",close=True,body="edited",post="t3_abc")
        thread["revision"]="b/2/xyz"
        await cards.apply_decision(runtime,None,"xyz",row,"restore","edited")
        assert client.resolve_mail.await_count==2
        history.append("2026 UTC - u/OtherMod: removelink [modlog]")
        await add_history(cards.bot.store,"a",thread)
        assert not plan_for(thread).post
    asyncio.run(run())


def test_question_with_a_tip_is_distinct_from_a_plain_question():
    from reddit_mod_from_discord.discord_ui.mail_plan import plan_for
    item = dict(id="t3_xyz",status="removed",filter="Short question",label="You can "+"share "*15+"?",linked=False,
                restorable=True,excerpt="A tip for new players")
    thread=dict(subject="Example",single=True,canReply=True,context=[item],messages=[dict(mod=False,text="Help")])
    assert plan_for(thread).post=="t3_xyz"
    item.update(label="Is this useful?",excerpt="")
    assert not plan_for(thread).post
