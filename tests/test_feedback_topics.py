"""Repeated feedback can suggest a preview. It cannot start one."""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import discord
from reddit_mod_from_discord.discord_ui.topics import check_topics, suggestion, SIX_HOURS
from reddit_mod_from_discord.store import BotStore

NOW = 1800000000
DATA = dict(at=NOW, topic="Lag when opening doors", ids=["t3_abc", "t3_def", "t3_ghi", "t3_jkl", "t3_mno"])


async def scan(runtime, guild, store, now):
    from unittest.mock import patch
    # The scan finishes in the second after the request. Use a local clock
    # so event loop timers and the view store are unaffected.
    clock = Mock(time=Mock(side_effect=[now-1,now]))
    with patch("reddit_mod_from_discord.discord_ui.topics.time",clock):
        await check_topics(runtime,guild,store)


def test_only_links_reddit_posts_and_never_mentions_anyone():
    for bad in [None, {}, [], dict(DATA, topic="@everyone"), dict(DATA, topic='a\nlink'),
                dict(DATA, ids=["t3_abc"] * 3), dict(DATA, ids=DATA["ids"][:3]), dict(DATA, ids=DATA["ids"][:4]),
                dict(DATA, at=NOW + 1), dict(DATA, at=NOW - SIX_HOURS),
                dict(DATA, ids=DATA["ids"]+["https://example.invalid"])]:
        assert suggestion(bad, "examplesub", NOW) is None
    assert suggestion(DATA, "a/b", NOW) is None


def test_one_silent_suggestion_per_setup_even_after_restart(tmp_path):
    async def exercise():
        member = SimpleNamespace(send=AsyncMock(), guild_permissions=SimpleNamespace(administrator=True), roles=[])
        guild = SimpleNamespace(fetch_member=AsyncMock(return_value=member))
        service = SimpleNamespace(feedback_topics=AsyncMock(return_value=DATA))
        runtime = SimpleNamespace(topic_window=-1, setup_id="test", reddit=service,
                                  allowed_role_ids={42}, settings=SimpleNamespace(reddit_subreddit="examplesub",
                                  feedback_dm_user_id=123, reddit_mod_accounts={123:"some_mod"}))
        store = BotStore(str(tmp_path / "local.db"))
        await store.connect()
        try:
            await scan(runtime, guild, store, NOW)
            await scan(runtime, guild, store, NOW + 120)
            guild.fetch_member.assert_awaited_once_with(123)
            service.feedback_topics.assert_awaited_once()
            member.send.assert_awaited_once()
            args, kwargs = member.send.await_args
            assert kwargs["embeds"][0].description.count("https://redd.it/") == 5
            assert kwargs["view"].children[0].custom_id=="feedback-preview:test"
            assert kwargs["silent"]
            assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
            await store.close()
            await store.connect()
            runtime.topic_window = -1
            await scan(runtime, guild, store, NOW + 240)
            member.send.assert_awaited_once()
            assert await store.claim_topic_suggestion("second", NOW)
            assert await store.claim_topic_suggestion("test", NOW + 86400)
        finally:
            await store.close()
    asyncio.run(exercise())

def test_no_recipient_or_lost_permissions_never_sends():
    async def exercise():
        member = SimpleNamespace(send=AsyncMock(), guild_permissions=SimpleNamespace(administrator=False), roles=[])
        guild = SimpleNamespace(fetch_member=AsyncMock(return_value=member))
        service = SimpleNamespace(feedback_topics=AsyncMock(return_value=DATA))
        runtime = SimpleNamespace(topic_window=-1, setup_id="test", reddit=service, allowed_role_ids={42},
                                  settings=SimpleNamespace(reddit_subreddit="examplesub",feedback_dm_user_id=None,
                                                           reddit_mod_accounts={123:"some_mod"}))
        store = AsyncMock()
        for recipient in (None, 456, 123):
            runtime.settings.feedback_dm_user_id = recipient
            await scan(runtime, guild, store, NOW)
        guild.fetch_member.assert_awaited_once_with(123)
        member.send.assert_not_awaited()
        store.claim_topic_suggestion.assert_not_awaited()
    asyncio.run(exercise())


def test_long_list_keeps_all_titles_and_links(monkeypatch):
    from reddit_mod_from_discord.discord_ui import topics
    async def run():
        data=dict(DATA, ids=[f"t3_{i:03}" for i in range(50)])
        async def read(key):
            return dict(kind="submission",name=key,title="Game down ](https://example.invalid) @everyone "+"long "*100)
        runtime=SimpleNamespace(reddit=SimpleNamespace(review_state=read))
        monkeypatch.setattr(topics.asyncio,"sleep",AsyncMock())
        embeds=await topics.topic_embeds(runtime,data,suggestion(data,"examplesub",NOW))
        assert sum(map(len,embeds))<6000
        assert max(len(e.description) for e in embeds)<=4096
        text="".join(e.description for e in embeds)
        assert "@everyone" not in text and "](https://example" not in text
        assert text.count("Game down")==50
        assert all(text.count("https://redd.it/"+key[3:]+")")==1 for key in data["ids"])
    asyncio.run(run())


def test_review_stays_on_the_alert_and_skips_locked_and_hidden(monkeypatch):
    import discord
    from reddit_mod_from_discord.discord_ui import topic_review as review
    ids = ["aaa", "bbb", "ccc", "ddd", "eee", "fff"]
    e = discord.Embed(title="r/example · 6 of today's top posts\nLogin errors",
                      description="\n".join(f"[Entry](https://redd.it/{x})" for x in ids))
    assert review.alert_posts([e], "other") is None
    assert review.alert_posts([e], "Example") == ("Login errors", ids)
    async def state(key):
        return dict(kind="submission",name=key,author="example",title=key,num_comments=ord(key[-1]),
                    locked=key=="t3_fff",removed=key=="t3_eee")
    runtime=SimpleNamespace(reddit=SimpleNamespace(review_state=AsyncMock(side_effect=state)))
    monkeypatch.setattr(review.asyncio,"sleep",AsyncMock())
    rows=asyncio.run(review.open_posts(runtime,ids))
    cards,files=review.preview("Login errors",rows,len(ids))
    assert not files
    card=cards[0]
    assert runtime.reddit.review_state.await_count==6
    assert "/ddd)" in card.fields[0].value
    assert "4 of 6 open" in card.footer.text
    assert str(card.to_dict()).count("https://redd.it/")==3
    assert "wiki" not in str(card.to_dict())


def test_topic_only_draft_keeps_all_links_and_updates_in_place():
    from reddit_mod_from_discord.discord_ui import topic_review as review
    async def run():
        rows=[(str(i+100),"Title "*50,i) for i in range(50)]
        for n in (5,7,25,26,50):
            cards,files=review.preview("Lag",rows[:n],n)
            text=files[0].fp.read().decode()
            assert text.count("https://redd.it/")==n and "No changes" not in text
            assert sum(len(e) for e in cards)<6000
            assert len(cards[0].fields)==3
        allowed=AsyncMock(side_effect=[False,True])
        view=review.Focus("Lag",rows[:7],7,allowed)
        selector=view.children[0]
        selector._values=["105","103"]
        click=SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),edit_original_response=AsyncMock())
        await selector.callback(click)
        click.edit_original_response.assert_not_awaited()
        await selector.callback(click)
        out=click.edit_original_response.await_args.kwargs
        assert len(out["embeds"][0].fields)==2
        text=out["attachments"][0].fp.read().decode()
        assert text.count("https://redd.it/")==7 and "/105)" in text.split("**More from")[0]
    asyncio.run(run())


def test_model_only_gets_excerpts_and_must_choose_real_distinct_authors(monkeypatch):
    import json
    from reddit_mod_from_discord.discord_ui import topic_model as model

    rows = [{"id": f"t3_abc{i}", "author": max(1, i),
             "text": "lag u/example https://example.org"} for i in range(7)]
    data = {"at": NOW, "candidates": rows}

    async def exercise():
        indices = [1, 2, 3, 4, 5, 6]

        async def request(session, method, payload):
            body = payload["messages"][1]["content"]
            assert all(s not in body for s in ("author", "t3_", "example"))
            assert not payload["store"]
            content = json.dumps({"topic": "Lag on login", "posts": indices})
            return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}

        mock = AsyncMock(side_effect=request)
        monkeypatch.setattr(model, "request", mock)
        assert not await model.model_topic("fake", data, NOW + 300)
        assert not await model.model_topic("fake", dict(data, candidates=rows + rows), NOW)
        mock.assert_not_called()
        result = await model.model_topic("fake", data, NOW)
        assert result["ids"] == [rows[i]["id"] for i in (0, 2, 3, 4, 5)]
        for indices in ([1, 2, 3, 4, 5], [1, 3, 4, 5, 8], [1, 3, 4, 5, 5], [True, 3, 4, 5, 6]):
            assert not await model.model_topic("fake", data, NOW)

    asyncio.run(exercise())


def test_skip_model_after_restart_or_recent_alert(tmp_path):
    async def exercise():
        store = BotStore(str(tmp_path / "test.db"))
        await store.connect()
        try:
            assert await store.reserve_topic_scan("a", 1, NOW)
            await store.close()
            await store.connect()
            assert not await store.reserve_topic_scan("a", 1, NOW + 5)
            assert await store.reserve_topic_scan("a", 2, NOW + SIX_HOURS)
            assert await store.claim_topic_suggestion("a", NOW + SIX_HOURS)
            assert not await store.reserve_topic_scan("a", 3, NOW + 2 * SIX_HOURS)
            assert await store.reserve_topic_scan("b", 3, NOW + 2 * SIX_HOURS)
            assert await store.reserve_topic_scan("a", 6, NOW + 5 * SIX_HOURS)
        finally:
            await store.close()

    asyncio.run(exercise())


def test_picks_across_menus_survive():
    from reddit_mod_from_discord.discord_ui import topic_review
    async def run():
        rows=[(str(100+n),"A post",3) for n in range(28)]
        view=topic_review.Focus("Lag",rows,28,AsyncMock(return_value=True))
        click=SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),edit_original_response=AsyncMock())
        for selector,choice in zip(view.children,["105","126"]):
            selector._values=[choice]
            await selector.callback(click)
        featured=click.edit_original_response.await_args.kwargs["embeds"][0].fields
        assert len(featured)==2 and "/105)" in featured[0].value and "/126)" in featured[1].value
    asyncio.run(run())
