import asyncio
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest

from reddit_mod_from_discord.discord_ui import applications as app, mail_cards
from reddit_mod_from_discord.discord_ui.mail_plan import plan_for


def sample(n=4, days=1):
    groups = [dict(comments=n, posts=0), dict(comments=0, posts=0)]
    return dict(posts=5, comments=12, activity=groups, limited=False, days=days,
                sample=[dict(id=str(i), text="Example exchange "+str(i)) for i in range(n)])


def read(info, *, picks=None, scores=None, form="", changed=False):
    async def lookup(i):
        return dict(text="Changed" if changed else info["sample"][int(i)]["text"], parent="Question",
                    title="Example", url="https://www.reddit.com/comments/abc/_/xyz"+i+"/")

    async def call(method, **payload):
        data = str(payload)
        assert "private answer" not in data
        if method == "chat/completions":
            import json
            value = {k: (picks or {}).get(k, 0) for k in app.FIELDS}
            return {"choices":[{"finish_reason":"stop","message":{"content":json.dumps(value)}}]}
        assert "Question" in data
        return dict(answers=[dict(type="predicate",name=k,probability=(scores or {}).get(k,0))
                             for k in app.CHECKS])

    return asyncio.run(app.assess(info, form, call, lookup))


def test_absent_activity_vs_incomplete_or_short_history():
    s = sample(0)
    assert read(s).startswith("🔴")
    s["limited"] = True
    assert read(s).startswith("🟡")
    s.update(posts=0,comments=0,limited=False)
    assert read(s).startswith("🟡")
    assert read(sample(1), picks=dict(help=1), scores=dict(help=.99)).startswith("🟡")


def test_hostility_needs_independent_confirmation_and_context():
    mixed = dict(attack=1,help=2)
    assert read(sample(), picks=mixed, scores=dict(attack=.99)).startswith("🔴")
    assert read(sample(), picks=mixed, scores=dict(attack=.99), changed=True).startswith("🟡")
    note = read(sample(14,11), picks=mixed, scores=dict(help=.99))
    assert note.startswith("🟡") and "xyz0" in note and "xyz1" in note
    assert read(sample(), picks=dict(civil=2), scores=dict(attack=.99)).startswith("🟡")
    with pytest.raises(ValueError):
        read(sample(), picks=dict(attack=12))


def test_highlight_requires_constructive_example_before_activity_or_experience():
    evidence = dict(picks=dict(help=2), scores=dict(help=.99))
    assert read(sample(20,11)).startswith("🟡")
    assert read(sample(), **evidence).startswith("🟢")
    assert read(sample(20,11), **evidence).startswith("🔵")
    for body in ("I was a moderator on a forum.", "I help out on the PoE Discord."):
        result = read(sample(), form="private answer\n"+body, **evidence)
        assert result.startswith("🔵") and "private answer" not in result
    for body in ("I never moderated.", "I modded my game.", "I was a moderator? No I wasn't.",
                 "I would help out on the PoE Discord.", "I've never been a mod."):
        assert read(sample(), form=body, **evidence).startswith("🟢")


def application():
    return dict(id="abc", subject="[apply] mod application", revision="date/1/msg", single=True,
                lastMemberId="msg", canReply=True, messages=[dict(text="Answers",mod=False)],
                context=[], member="ExampleGuest")


def test_private_note_never_becomes_a_draft_or_repeats(monkeypatch):
    monkeypatch.setenv("MAIL_ADVICE_KEY","dummy")
    monkeypatch.setenv("MAIL_ADVICE_SETUPS","example")
    text = "🟡 Application · Example"
    review = AsyncMock(return_value=text)
    monkeypatch.setattr(app,"review",review)
    thread = application()
    now = datetime.now(timezone.utc)
    store = Obj(reserve_advice=AsyncMock(return_value=True))
    fresh = dict(thread, single=False, privateUpdate=True, revision="later/2/msg/note:new")
    reddit = Obj(_call=AsyncMock(return_value=dict(noted=True)),open_mail=AsyncMock(return_value=fresh))
    rt = Obj(setup_id="example",settings=Obj(reddit_subreddit="example"),reddit=reddit)
    def run(t, at=now, event="msg"):
        return asyncio.run(app.annotate(rt,store,t,event,at))
    for change in (dict(subject="Other"),dict(single=False),dict(privateUpdate=True),dict(canReply=False)):
        run(dict(thread, **change))
    run(thread, now-timedelta(hours=2))
    run(thread,event="other")
    review.assert_not_awaited()
    result = run(thread)
    run(result)
    reddit._call.assert_awaited_once_with("mailNote",subreddit="example",id="abc",revision="date/1/msg",
                                         application=True,event="msg",close=False,note=text)
    plan = plan_for(result)
    assert plan.why == text and not plan.draft and not plan.close and not plan.archive_first
    embed,draft = mail_cards.inbox_embed("example",result,now,plan)
    assert not draft and [f.value for f in embed.fields]==[text]
    reddit._call.reset_mock()
    reddit._call.side_effect = TimeoutError()
    reddit.open_mail.return_value = dict(thread,privateUpdate=True)
    assert "applicationReview" not in run(thread)
    reddit._call.assert_awaited_once()
    reddit._call.reset_mock()
    review.side_effect = TimeoutError()
    assert run(thread) == thread
    reddit._call.assert_not_awaited()


def test_first_delivery_updates_card_revision_and_never_sends_on_refresh(tmp_path,monkeypatch):
    from reddit_mod_from_discord.store import BotStore
    monkeypatch.setenv("MAIL_ADVICE_KEY","dummy")
    monkeypatch.setenv("MAIL_ADVICE_SETUPS","example")
    text = "🟢 Application · Sample"
    monkeypatch.setattr(app,"review",AsyncMock(return_value=text))
    async def run():
        store=BotStore(str(tmp_path/"inbox.db"))
        await store.connect()
        try:
            thread=application()
            updated=dict(thread,single=False,revision="later/2/msg/note:note",privateUpdate=True)
            client=Obj(inbox=AsyncMock(),open_mail=AsyncMock(side_effect=[thread,thread,updated]),
                       _call=AsyncMock(return_value=dict(noted=True)))
            cfg=Obj(reddit_subreddit="example",discord_mail_channel_id=55,
                    discord_mod_channel_id=66,reddit_mod_accounts={7:"ExampleMod"})
            rt=Obj(setup_id="example",settings=cfg,allowed_role_ids={4},reddit=client)
            channel=Obj(id=55,permissions_for=lambda _: Obj(view_channel=False),
                        _overwrites=[Obj(id=2,allow=1024,is_role=lambda:False)],
                        send=AsyncMock(return_value=Obj(id=9)))
            guild=Obj(id=10,owner_id=7,default_role=1,get_channel=lambda _:channel,
                      fetch_member=AsyncMock(return_value=Obj(roles=[Obj(id=4)])))
            cards=mail_cards.MailCards(Obj(store=store,user=Obj(id=2),_get_runtimes_for_guild=lambda _:[rt]))
            now=datetime.now(timezone.utc)
            await cards.content(rt,guild,channel,"abc","msg",now,incoming={"source":99})
            client._call.assert_not_awaited()
            for source in (100,101):
                assert await cards.publish(rt,guild,"abc","msg",source,now)
            client._call.assert_awaited_once()
            assert channel.send.await_count==1
            assert channel.send.await_args.kwargs["embed"].fields[0].value==text
            row=await store.mail_card("example","abc")
            assert row["revision"]==updated["revision"] and not row["answered"]
        finally:
            await store.close()
    asyncio.run(run())


def test_scan_keeps_each_contribution_and_maps_older_examples(monkeypatch):
    rows = sample(151)["sample"]
    rows[12]["text"] = "a"*9500
    rows[13]["text"] = "b"*9500
    seen = []

    async def select(_, batch):
        assert len(batch) <= 64 and sum(len(row["text"]) for row in batch) <= 18000
        seen.extend(row["id"] for row in batch)
        return {key: next((i for i, row in enumerate(batch, 1)
                          if key == "attack" and row["id"] == "149"), 0) for key in app.FIELDS}

    monkeypatch.setattr(app, "select", select)
    assert asyncio.run(app.scan(None, rows))["attack"] == 150
    assert sorted(map(int, seen)) == list(range(151))
    assert "Read 151 of 151" in app.summary(dict(sample(151), comments=900))
