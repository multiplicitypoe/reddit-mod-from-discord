import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from reddit_mod_from_discord.bot import RedditModBot
from reddit_mod_from_discord.discord_ui import mail_cards as ui
from reddit_mod_from_discord.discord_ui import mail_topics as topics
from reddit_mod_from_discord.store import BotStore


def test_chunking_and_turn_identity():
    texts = list(topics.chunks("🎈" * 2000 + " @everyone"))
    assert all(
        len(x.encode("utf-16-le")) <= 3300 and "@everyone" not in x for x in texts
    )
    msgs = [{"mod": False, "date": d, "text": "Hello?"} for d in ("first", "later")]
    assert topics.changes(msgs, topics.identity(msgs[0])) == msgs[1:]


@pytest.mark.parametrize("existing,missing",[(False,False),(True,False),(True,True)])
def test_conversation(tmp_path, monkeypatch, existing,missing):
    async def run():
        store = BotStore(str(tmp_path / "mail.db"))
        await store.connect()
        try:
            me = Obj(id=41)
            mod = Mock(spec=discord.Member, id=42, roles=[Obj(id=10)], bot=False)
            guild = Obj(
                id=5,
                me=me,
                owner_id=42,
                default_role=1,
                fetch_member=AsyncMock(return_value=mod),
            )
            parent = Mock(spec=discord.TextChannel, name="parent", id=22, guild=guild)
            parent._overwrites = [Obj(id=41, allow=1024, is_role=lambda: False)]
            parent.permissions_for = lambda r: Obj(view_channel=False)
            room = Mock(
                spec=discord.Thread,
                name="room",
                id=65,
                parent_id=22,
                owner_id=me.id,
                guild=guild,
                locked=False,
                archived=False,
            )
            room.parent = parent
            guild.get_channel = lambda i: parent if i == 22 else None
            guild.get_thread = lambda i: room
            root = Obj(
                id=65,
                author=me,
                create_thread=AsyncMock(return_value=room),
                edit=AsyncMock(),
            )
            reminder = Obj(id=66, edit=AsyncMock())
            parent.send = AsyncMock(side_effect=[root, reminder])
            parent.fetch_message = AsyncMock(return_value=root)
            parent.get_partial_message = lambda i: reminder
            sent = {}

            async def send(**kwargs):
                i = len(sent) + 101
                sent[i] = Obj(
                    id=i,
                    author=me,
                    embeds=[kwargs.get("embed")],
                    edit=AsyncMock(),
                    delete=AsyncMock(),
                    **kwargs,
                )
                return sent[i]

            room.send = AsyncMock(side_effect=send)
            room.history=lambda **kwargs: empty_history()
            async def empty_history():
                for prior in ():
                    yield prior
            room.get_partial_message = sent.get
            room.fetch_message = AsyncMock(side_effect=sent.get)
            settings = Obj(
                reddit_subreddit="examplesub",
                discord_mail_channel_id=22,
                discord_mod_channel_id=11,
                reddit_mod_accounts={42: "ExampleMod"},
            )
            thread = {
                "member": "Guest",
                "messages": [
                    {"text": "A private request", "mod": False, "date": "today"}
                ],
                "subject": "Question",
                "canReply": True,
                "id": "abc",
                "revision": "now/1/xyz",
                "lastMemberId": "xyz",
            }
            client = Obj(
                inbox=AsyncMock(),
                open_mail=AsyncMock(return_value=thread),
                resolve_mail=AsyncMock(),
                private_mail_note=AsyncMock(),
                reply_to_mail=AsyncMock(),
            )
            runtime = Obj(
                setup_id="s", reddit=client, settings=settings, allowed_role_ids={10}
            )
            bot = Obj(
                user=me,
                _get_runtimes_for_guild=lambda i: [runtime],
                store=store,
                intents=Obj(message_content=True),
            )
            cards = bot.mail_cards = ui.MailCards(bot)
            now = datetime.now(UTC)

            async def publish(event, source):
                return await cards.publish(runtime, guild, "abc", event, source, now)

            if existing:
                parent.send = AsyncMock(return_value=reminder)
                root.thread=None
                root.flags=Obj(has_thread=False)
                root.embeds=[discord.Embed(title="Question",timestamp=now)]
                guild.get_thread=lambda i: None
                guild.fetch_channel=AsyncMock(side_effect=discord.NotFound(Obj(status=404,reason="not found"), ""))
                await store.save_mail_card("s","abc","xyz",1,65,revision=thread["revision"])
                await cards.sync_known(runtime,guild)
                assert (await store.mail_topic("s","abc"))["panel"]==102
                guild.get_thread=lambda i:room
            else:
                assert await publish("xyz", 1)
            assert await publish("xyz", 1)
            assert len(sent) == 2 and "private request" in sent[101].content
            root.create_thread.assert_awaited_once()
            assert "🟠" in root.edit.await_args.kwargs["embeds"][0].author.name
            assert "private request" not in str(
                root.edit.await_args.kwargs["embeds"][0].to_dict()
            )
            panel = sent[102]
            assert "private request" not in str(panel.embeds[0].to_dict())
            assert "inbox:open" not in [b.custom_id for b in panel.view.children]
            i = Obj(
                guild=guild,
                guild_id=5,
                channel_id=65,
                channel=room,
                user=mod,
                response=AsyncMock(),
                data={"custom_id": "inbox:reply"},
                message=panel,
            )
            assert await cards.entry(i, runtime, 102) == 65
            await cards.compose(i)
            modal = i.response.send_modal.await_args.args[0]
            assert modal.card_id == 65 and modal.revision == "now/1/xyz"
            root.embeds = root.edit.await_args.kwargs["embeds"]
            pending = Obj(
                client=bot,
                user=mod,
                channel=parent,
                channel_id=22,
                guild=guild,
                guild_id=5,
                edit_original_response=AsyncMock(),
            )
            await topics.show_pending(pending, 0)
            listing = pending.edit_original_response.await_args.kwargs["embed"]
            assert (
                "Question" in listing.description and "/65/101" in listing.description
            )
            mod.roles = []
            assert await cards.entry(i, runtime, 102) is None
            mod.roles = [Obj(id=10)]

            async def note(cid, revision, body, *, close):
                assert (
                    cid == "abc"
                    and not close
                    and revision == "now/1/xyz"
                    and body.endswith("Private thought")
                )
                thread.update(revision="later/2/xyz/note:n1", privateUpdate=True)
                return {"noted": True}

            client.private_mail_note.side_effect = note
            comment = Obj(
                author=mod,
                guild=guild,
                channel=room,
                id=441,
                content="Private thought",
                attachments=[],
                stickers=[],
                reply=AsyncMock(),
                add_reaction=AsyncMock(),
                webhook_id=None,
                type=discord.MessageType.default,
            )
            bot.intents.message_content = False
            await RedditModBot.on_message(bot, comment)
            client.private_mail_note.assert_not_awaited()
            comment.reply.assert_not_awaited()
            assert not topics.mirroring(bot)
            comment.content = "<@41> Private thought"
            await asyncio.gather(
                *(RedditModBot.on_message(bot, comment) for _ in range(2))
            )
            client.private_mail_note.assert_awaited_once()
            comment.add_reaction.assert_awaited_once_with("✅")
            assert (await store.mail_card("s", "abc"))["revision"] == thread["revision"]
            comment.author = Obj(bot=True)
            await RedditModBot.on_message(bot, comment)
            comment.author = mod
            comment.attachments = [1]
            await RedditModBot.on_message(bot, comment)
            comment.reply.assert_awaited_once()
            client.private_mail_note.assert_awaited_once()
            client.reply_to_mail.assert_not_awaited()
            client.resolve_mail.assert_not_awaited()
            assert list(cards.prior_revisions("s", "abc", thread["revision"])) == [
                "now/1/xyz"
            ]
            assert not list(cards.prior_revisions("s", "abc", "different/3/next"))
            client.reply_to_mail.return_value = False
            i.followup = AsyncMock()
            await modal.on_submit(i)
            assert client.reply_to_mail.await_args.args[:2] == (
                "abc",
                "later/2/xyz/note:n1",
            )
            thread.update(
                revision="third/3/answer",
                canArchive=True,
                canReply=False,
                privateUpdate=False,
            )
            thread["messages"].append({"mod": True, "text": "Got it"})
            assert await cards.answered(runtime, guild, "abc", "xyz", thread=thread)
            sent[102].delete.assert_awaited_once()
            sent[101].delete.assert_not_awaited()
            assert "Got it" in sent[103].content
            assert "Replied" in sent[104].embeds[0].description
            assert "⏳" in root.edit.await_args.kwargs["embeds"][0].author.name
            if missing:
                room.owner_id=me.id
                parent.fetch_message.side_effect=discord.NotFound(Obj(status=404,reason="not found"),"")
                parent.get_partial_message=lambda mid: reminder if mid==66 else Obj(id=mid)
                assert await topics.current_message(store,"s","abc",parent,65)==sent[104]
                room.owner_id=88
                with pytest.raises(discord.NotFound):
                    await topics.current_message(store,"s","abc",parent,65)
                room.owner_id=me.id
            room.edit.assert_not_awaited()
            room.archived = True
            thread.update(
                revision="week/4/next",
                lastMemberId="next",
                canReply=True,
                canArchive=False,
            )
            thread["messages"].append(
                {"mod": False, "text": "Checking in", "date": "next week"}
            )
            assert await publish("next", 2)
            room.edit.assert_awaited_once_with(archived=False)
            room.archived=False
            room.edit.reset_mock()
            assert "Checking in" in sent[105].content and len(sent) == 6
            assert await cards.entry(i, runtime, 102) is None
            assert await cards.entry(i, runtime, 106) == 65
            assert parent.send.await_count == (1 if existing else 2)
            assert "/65/105" in parent.send.await_args.kwargs["content"]
            assert "🟠" in parent.send.await_args.kwargs["content"]
            if not missing: assert "🟠" in root.edit.await_args.kwargs["embeds"][0].author.name
            assert await publish("next", 2)
            assert parent.send.await_count == (1 if existing else 2)
            client.resolve_mail.return_value = {"closed": True}
            row = await store.mail_card("s", "abc")
            assert (
                await cards.apply_decision(runtime, guild, "abc", row, "close", None)
                is None
            )
            room.edit.assert_awaited_once_with(archived=True)
            assert "Closed" in reminder.edit.await_args.kwargs["content"]
            assert "✅" in reminder.edit.await_args.kwargs["content"]
            if not missing: assert "✅" in root.edit.await_args.kwargs["embeds"][0].author.name
            assert "r/examplesub" in root.edit.await_args.kwargs["embeds"][0].author.name
            assert len(sent) == 6
        finally:
            await store.close()

    monkeypatch.setenv("DISCORD_MAIL_MIRROR", "1")
    monkeypatch.setattr(
        ui,
        "recommend",
        AsyncMock(return_value=ui.Plan("Check the guide", "Hey! Try this guide.")),
    )
    asyncio.run(run())


def test_repeated_canned_reply_and_missing_anchor_preserve_member_turn():
    a=dict(mod=True,text="Thank you.",date="earlier")
    b=dict(a,date="later")
    burst=[dict(mod=False,text=t,date=t) for t in ("I forgot this","Here is the link")]
    messages=[a,dict(mod=False,text="Hi"),b,*burst]
    assert topics.identity(a)!=topics.identity(b)
    assert topics.changes(messages,topics.identity(a))==messages[1:]
    assert topics.changes(messages,"removed")==burst
    assert topics.changes([b,*burst],topics.identity(dict(b,date=None)))==burst
    assert topics.changes(messages,topics.identity(dict(b,date=None)))==burst


def test_reply_order_and_raw_message_boundaries():
    from reddit_mod_from_discord.discord_ui.mail_plan import Plan,clear_outcome
    async def run():
        for close in (True,False):
            buttons=topics.controls(ui.MailCards(Obj()).view(plan=Plan("Reason","Text",close=close),draft=True,tag="0"*20))
            assert [b["label"] for b in buttons.to_components()[0]["components"]]==["Reply…","Reply + close…","Close only"]
    asyncio.run(run())
    long_text="Opening sentence. "*78+"\n\n"+"Rest of the exchange. "*17
    chunks=list(topics.chunks(long_text))
    assert chunks[1].startswith("Rest of")
    assert " ".join(" ".join(chunks).split())==" ".join(long_text.split())
    def lock(text):
        return clear_outcome(dict(canReply=True,subject="Thread locked",messages=[dict(mod=False,text="Why?")],
            context=[dict(id="t3_abc",label="A post",status="locked",auto_lock=True,excerpt=text)]))
    assert "hurt" in lock("The developers should be shot.").draft
    assert "hurt" not in lock("The boss killed me in one shot.").draft


def test_interrupted_echo_keeps_original_actor_and_distinct_member_turns():
    async def run():
        now=datetime.now(UTC)
        room=Mock(spec=discord.Thread)
        original=Obj(author=Obj(id=2),content="**Mod · u/Example**\n>>> All set.",created_at=now)
        rows=[original]
        async def history(**kwargs):
            assert kwargs["after"].id==42
            for msg in rows:
                yield msg
        room.history=history
        msg=dict(mod=True,date=now.isoformat())
        assert await topics.recover_echo(room,42,msg,"All set.",2) is original
        assert not await topics.recover_echo(room,42,msg,"A different answer",2)
        assert not await topics.recover_echo(room,42,dict(msg,mod=False),"All set.",2)
        rows.insert(0,Obj(author=Obj(id=2),content="**Member**\n>>> New question"))
        assert not await topics.recover_echo(room,42,msg,"All set.",2)
    asyncio.run(run())


def test_confirmed_reply_retries_only_discord_receipt(monkeypatch):
    async def run():
        cards=ui.MailCards(Obj())
        cards.render_receipt=AsyncMock(side_effect=[TimeoutError(),True])
        api=Obj(open_mail=AsyncMock(return_value=dict(lastMemberId="ev",archived=True,
                messages=[dict(mod=True,text="Delivered")])),resolve_mail=AsyncMock())
        monkeypatch.setattr(ui.asyncio,"sleep",AsyncMock())
        assert await cards.answered(Obj(reddit=api),Obj(),"case","ev","Replied · Closed",body="Delivered")
        assert cards.render_receipt.await_count==2
        api.resolve_mail.assert_not_awaited()
        api.open_mail.return_value.update(lastMemberId="new")
        cards.render_receipt.side_effect=[TimeoutError()]
        assert not await cards.answered(Obj(reddit=api),Obj(),"case","ev","Replied · Closed",body="Delivered")
    asyncio.run(run())


def test_followup_waiting_reopen_guards_and_no_duplicate_writes():
    async def run():
        cards=ui.MailCards(Obj())
        cards.answered=AsyncMock(return_value=True)
        cards.resume=AsyncMock(return_value=True)
        row=dict(revision="a/2/m",event="u",answered=1,decision="after",closed=None,duplicate_of=None)
        old=dict(canArchive=True,canFollowup=True,lastMemberId="u",revision="a/2/m",archived=False,
                 messages=[dict(mod=True,text="First",date="old")])
        new=dict(old,revision="b/3/n",messages=[dict(mod=True,text="Next",date="new")])
        api=Obj(open_mail=AsyncMock(side_effect=[old,new]),followup_mail=AsyncMock(side_effect=TimeoutError()),
                reopen_mail=AsyncMock(return_value=dict(reopened=True)),resolve_mail=AsyncMock())
        rt=Obj(reddit=api)
        assert not await cards.apply_decision(rt,Obj(),"c",row,"follow","Next")
        api.followup_mail.assert_awaited_once_with("c",row["revision"],"u","Next")
        assert cards.answered.await_args.kwargs["thread"]==new
        api.open_mail.side_effect=[new]
        assert "changed" in await cards.apply_decision(rt,Obj(),"c",row,"follow","Repeated")
        assert api.followup_mail.await_count==1
        closed=dict(row,closed="yes",revision=None,decision=None)
        api.open_mail.side_effect=[dict(new,archived=True),new]
        assert not await cards.apply_decision(rt,Obj(),"c",closed,"reopen",None)
        api.reopen_mail.assert_awaited_once_with("c",new["revision"],"u")
        api.resolve_mail.assert_not_awaited()
        view=topics.controls(cards.receipt_view("c",row["revision"]))
        assert [b["label"] for b in view.to_components()[0]["components"]]==["Follow up…","Close only","Private note…"]
        assert len(view.to_components())==1
        assert "Follow" not in str(topics.controls(cards.receipt_view("c",row["revision"],follow=False)).to_components())
    asyncio.run(run())


def test_acknowledgement_does_not_repeat_lock_notice_or_hide_a_new_request():
    from reddit_mod_from_discord.discord_ui.mail_plan import clear_outcome
    t=dict(canReply=True,subject="Help",messages=[dict(mod=True,text="We locked that thread."),dict(mod=False,text="Got it, thanks.")],
           context=[dict(id="t3_abc",label="A post",status="locked",auto_lock=True,excerpt="A guide")])
    assert clear_outcome(t).archive_first and not clear_outcome(t).draft
    t["messages"].append(dict(mod=False,text="Could you unlock it?"))
    assert clear_outcome(t) is None


def test_reconcile_only_verified_closed_cases_with_no_later_activity():
    async def run():
        row = dict(cid="thread", event="latest", card=23, closed="yes")
        state = dict(id="thread", lastMemberId="latest", archived=True)
        store = Obj(mail_card=AsyncMock(return_value=row), mail_topic=AsyncMock(return_value=dict(starter=23,panel=42)))
        cards = ui.MailCards(Obj(store=store))
        room = Mock(spec=discord.Thread, id=23, owner_id=32, parent_id=7,
                    last_message_id=42, archived=False,locked=False)
        guild=Obj(id=5,me=Obj(id=32),get_thread=lambda mid:room)
        room.guild=guild
        channel=Obj(id=7,guild=guild)

        async def check(**update):
            return await cards.sync_archive(channel,"sample",row,dict(state,**update))

        assert not await check(archived=False)
        assert not await check(lastMemberId="new")
        store.mail_card.return_value=dict(row,closed=None)
        assert not await check()
        store.mail_card.return_value=row
        for key, value in (("locked",True),("archived",True),("parent_id",9),("owner_id",11)):
            old=getattr(room,key)
            setattr(room,key,value)
            assert not await check()
            setattr(room,key,old)
        async def history(**kwargs):
            yield Obj(id=43)
        room.last_message_id=43
        room.history=history
        assert not await check()
        room.edit.assert_not_awaited()
        room.last_message_id=42
        room.edit.side_effect=discord.Forbidden(Obj(status=403,reason="Forbidden"),"no")
        assert not await check()
        room.edit.side_effect=None
        assert await check()
        room.edit.assert_awaited_with(archived=True)
    asyncio.run(run())


def test_available_unban_does_not_displace_suggested_action():
    from reddit_mod_from_discord.discord_ui.mail_plan import Plan
    async def run():
        for lift in (False,True):
            plan=Plan("Reason","Draft",overturn=lift,close=True)
            view=ui.MailCards(Obj()).view(plan=plan,tag="0"*20,draft=True,unban=True)
            rows=topics.controls(view).to_components()
            first=rows[0]["components"][0]
            assert first["label"]==("Unban + reply + close…" if lift else "Reply + close…")
            if not lift:
                assert rows[2]["components"][0]["label"]=="Unban + reply + close…"
                assert all("Unban" not in b["label"] for b in rows[0]["components"])
    asyncio.run(run())


def test_closing_note_preview_and_editor_stay_private(monkeypatch):
    async def run():
        t=dict(id="abc",subject="Appeal",member="Guest",canReply=True,revision="t/2/msg",
               lastMemberId="msg",banKey="a"*24,appealInfo=dict(banned=True),
               messages=[dict(mod=False,text="I withdraw.")])
        note="Closing, they withdrew. The decision stands for a separate incident."
        plan=ui.Plan("Save the correction and close.",archive_first=True,closing_note=note)
        data,draft=ui.inbox_embed("examplesub",t,None,plan)
        panel=topics.analysis(data)
        assert not draft and ui.closing_note(panel)==note
        assert panel.fields[0].name=="Recommendation" and panel.fields[0].value!=note
        entry,_=topics.compact(data,Obj(id=22,guild=Obj(id=5)),"examplesub","Awaiting reply",33)
        assert "Note + close" in entry.author.name and note not in str(entry.to_dict())
        row=dict(event="msg",revision=t["revision"],decision=ui.binding(t,plan),answered=False,card=22,suggestion=None)
        tag=ui.fingerprint("abc",row["revision"],None,row["decision"])
        store=Obj(mail_for_card=AsyncMock(return_value="abc"),mail_card=AsyncMock(return_value=row))
        api=AsyncMock()
        rt=Obj(setup_id="s",settings=Obj(reddit_subreddit="examplesub"),reddit=api)
        bot=Obj(user=Obj(id=41),store=store,_get_runtimes_for_guild=lambda _:[rt])
        cards=ui.MailCards(bot)
        for view in (cards.view(plan=plan,tag=tag,unban=True),cards.stored_view("abc",row,panel)):
            buttons=[getattr(x,"item",x) for x in topics.controls(view).children]
            assert buttons[0].label=="Note + close…" and buttons[0].row==0
            assert buttons[0].style==discord.ButtonStyle.primary
            assert sum(b.label=="Note + close…" for b in buttons)==1
            assert any(b.label=="Close only" and b.style==discord.ButtonStyle.secondary for b in buttons)
        cards.entry=AsyncMock(return_value=22)
        monkeypatch.setattr(ui,"private_inbox",AsyncMock(return_value=True))
        i=Obj(guild_id=5,guild=Obj(),channel=Obj(),message=Obj(id=33,author=bot.user,embeds=[panel]),
              user=Obj(id=42),response=AsyncMock(),followup=AsyncMock(),data={})
        await cards.decide(i,"noteclose",tag)
        modal=i.response.send_modal.await_args.args[0]
        assert modal.body.default==note and "Mods only" in modal.body.label
        await cards.compose(i)
        assert not i.response.send_modal.await_args.args[0].body.default
        await cards.decide(i,"note",tag)
        assert not i.response.send_modal.await_args.args[0].body.default
        assert not api.mock_calls
    asyncio.run(run())


@pytest.mark.parametrize("lift", [True, False])
def test_conduct_decision_edits_reply_and_conversation_note_separately(lift):
    async def run():
        t=dict(id="abc",subject="Appeal",member="Guest",canReply=True,revision="t/2/msg",
               lastMemberId="msg",banKey="a"*24,appealInfo=dict(banned=True,permanent=True),
               messages=[dict(mod=False,text="Can I come back?")])
        plan=ui.Plan("Review the appeal.", "Hey! Welcome back!" if lift else "Hey! Please appeal in May.",
                     close=True,overturn=lift,closing_note="Private rationale")
        data,draft=ui.inbox_embed("examplesub",t,None,plan)
        panel=topics.analysis(data)
        entry,_=topics.compact(data,Obj(id=22,guild=Obj(id=5)),"examplesub","Awaiting reply",33)
        assert ("Review unban" if lift else "Reply + private note") in entry.author.name
        row=dict(event="msg",revision=t["revision"],decision=ui.binding(t,plan),answered=False,
                 card=22,suggestion=draft,closed=False)
        tag=ui.fingerprint("abc",t["revision"],draft,row["decision"])
        store=Obj(mail_for_card=AsyncMock(return_value="abc"),mail_card=AsyncMock(return_value=row))
        api=AsyncMock()
        api.open_mail.return_value=t
        api.appeal_reply.return_value=dict(unbanned=lift,sent=True,noted=True,closed=True)
        rt=Obj(setup_id="s",settings=Obj(reddit_subreddit="examplesub"),reddit=api)
        bot=Obj(user=Obj(id=41),store=store,_get_runtimes_for_guild=lambda _:[rt])
        cards=ui.MailCards(bot)
        cards.entry=AsyncMock(return_value=22)
        cards.answered=AsyncMock(return_value=True)
        i=Obj(guild_id=5,guild=Obj(),channel=Obj(),message=Obj(id=33,author=bot.user,embeds=[panel]),
              user=Obj(id=42),response=AsyncMock(),followup=AsyncMock(),data={})
        op="unban" if lift else "explain"
        await cards.decide(i,op,tag)
        modal=i.response.send_modal.await_args.args[0]
        assert modal.body.default==plan.draft and modal.note.default==plan.closing_note
        assert "modmail" in modal.note.label and not api.mock_calls
        result=await cards.apply_decision(rt,i.guild,"abc",row,op,plan.draft,thread_note="Private edit")
        assert result is None
        api.appeal_reply.assert_awaited_once_with("abc",t["revision"],t["banKey"],plan.draft,"Private edit",lift=lift)
        api.lift_ban.assert_not_awaited()
        api.resolve_mail.assert_not_awaited()
    asyncio.run(run())
