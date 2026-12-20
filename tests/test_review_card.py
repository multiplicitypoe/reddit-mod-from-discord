import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from reddit_mod_from_discord.discord_ui.review import _inputs, review_alerts
from reddit_mod_from_discord.store import BotStore

NOW = 1800000000
HELD = dict(kind='submission', approved=False, author="example_author", removed_by_category="automod_filtered")
VISIBLE = dict(kind='submission', approved=True, author="example_author")
PAGE = dict(entries=[], held=[dict(id="t3_ab", created=NOW - 900, busy=True)])


def runtime(name, page, state):
    return SimpleNamespace(setup_id=name, settings=SimpleNamespace(reddit_subreddit=name),
                           reddit=SimpleNamespace(review_item=lambda raw:raw, review_state=AsyncMock(return_value=state),
                                                  review_attention=AsyncMock(return_value=page)))


def test_queue_and_signals_ignore_bad_input_and_expire():
    page = dict(held=PAGE["held"] + [dict(id="t3_x", created=NOW - 89), dict(id="t3_@everyone", created=1)],
                entries=[dict(member=m, score=(NOW - seconds) * 1000) for m, seconds in [
                    ("removed:t3_b", 0), ("game:t3_c", -1), ("replies:t3_d", 21600),
                    ("foo:t3_z", 12), ("removed:t3_/z", 9)]])
    assert set(_inputs([], page, NOW)) == {"t3_ab", "t3_b"}
    rows = [("t3_ab", NOW - 30, "now UTC - u/AutoModerator: removelink [modlog] ([Warning] Received reports)")]
    assert not _inputs(rows, PAGE, NOW)


def test_review_uses_live_state_and_skips_known_cards():
    async def run():
        store = BotStore(":memory:")
        await store.connect()
        a = runtime("examplesub", PAGE, HELD)
        try:
            alerts = await review_alerts(a,store,NOW)
            assert 'AutoModerator' in alerts["t3_ab"][1] or 'filtered' in alerts["t3_ab"][1]
            a.reddit.review_state.return_value = VISIBLE
            assert not await review_alerts(a,store,NOW)
            store.get_alert_message = AsyncMock(return_value=(1,42,False))
            assert not await review_alerts(a,store,NOW)
            assert a.reddit.review_state.await_count == 2
        finally:
            await store.close()
    asyncio.run(run())


def test_quality_controls_and_reason_for_checking_replies():
    async def run():
        store = BotStore(":memory:")
        await store.connect()
        try:
            a = runtime("examplesub",dict(held=[dict(id='t3_abc',created=NOW-90000)]),HELD)
            assert not await review_alerts(a,store,NOW)
            a.reddit.review_attention.return_value = dict(entries=[dict(member="replies:t3_def",score=NOW*1000)])
            a.reddit.review_state.return_value = VISIBLE
            assert not await review_alerts(a,store,NOW)
            a.reddit.review_state.assert_not_awaited()
            comment=dict(kind="comment",approved=False,removed=False,ignore_reports=False,author="example",
                         name="t1_a",permalink="/r/examplesub/comments/def/title/a/",body="You idiot",
                         num_reports=2,created_utc=NOW-120)
            report=SimpleNamespace(fullname="t1_a",kind="comment",permalink=comment["permalink"],
                                   num_reports=2,created_utc=NOW-120)
            a.reddit.review_state.return_value=comment
            cards=await review_alerts(a,store,NOW,[report])
            assert list(cards)==["t1_a"] and "Rule 3b" in cards["t1_a"][1]
            a.reddit.review_state.assert_awaited_once_with("t1_a")
            for field,value in [("removed",True),("approved",True),("ignore_reports",True),("body","[deleted]"),
                                ("num_reports",1),("permalink","/comments/other/title/a/")]:
                a.reddit.review_state.return_value={**comment,field:value}
                assert not await review_alerts(a,store,NOW,[report])
            report.num_reports=1
            a.reddit.review_state.return_value=comment
            assert not await review_alerts(a,store,NOW,[report])
            for state in (dict(VISIBLE,author="[deleted]"),dict(VISIBLE,ignore_reports=True),HELD):
                a.reddit.review_state.return_value = state
                assert not await review_alerts(a,store,NOW)
        finally:
            await store.close()
    asyncio.run(run())


def test_one_full_card_for_hold_and_reports(tmp_path):
    from reddit_mod_from_discord.bot import RedditModBot
    from reddit_mod_from_discord.devvit_client import DevvitRedditService
    from reddit_mod_from_discord.models import ReportViewPayload
    import time

    async def run():
        bot = object.__new__(RedditModBot)
        bot.store = BotStore(str(tmp_path / "db"))
        await bot.store.connect()
        bot.settings = SimpleNamespace(demo_mode=False)
        guild = Mock(id=23)
        channel = Mock(id=45)
        channel.permissions_for.return_value.view_channel = False
        channel.send = AsyncMock(return_value=Mock(id=123,channel=channel,guild=guild))
        bot._resolve_mod_channel = AsyncMock(return_value=channel)
        bot._refresh_modlog_cache = bot._refresh_unhandled_alerts = bot._recheck_recently_handled = AsyncMock()
        bot._update_existing_alert = AsyncMock()
        cfg = SimpleNamespace(held_digest=True,reddit_subreddit="examplesub",modlog_fetch_limit=0,
                              discord_silent_notifications=False,post_report_threshold=3,max_item_age_hours=0)
        api = object.__new__(DevvitRedditService)
        api.settings = cfg
        raw = dict(HELD,name='t3_abc', title='A short title', body='The details',subreddit="examplesub",
                   permalink='/r/examplesub/comments/abc/',num_comments=9,num_reports=0,is_self=True)
        api.review_state = AsyncMock(return_value=raw)
        api.review_attention = AsyncMock(return_value=dict(held=[dict(id='t3_abc',created=int(time.time())-1000)]))
        api.fetch_reports = AsyncMock(return_value=[api.review_item(raw)])
        rt = SimpleNamespace(reddit=api, setup_id="example", poll_lock=asyncio.Lock(), settings=cfg, allowed_role_ids={1})
        try:
            assert await bot._poll_once(guild, rt, scheduled=True) == 1
            kw = channel.send.await_args.kwargs
            assert kw["silent"] and kw["view"].children
            assert any(field.name=="Suggested action" for e in kw["embeds"] for field in e.fields)
            assert not any(field.name.startswith("Report reasons") for e in kw["embeds"] for field in e.fields)
            saved = ReportViewPayload.from_dict((await bot.store.get_view(123)).payload)
            assert saved.review_reason and saved.title==raw["title"] and saved.snippet==raw["body"]
            api.fetch_reports.return_value = [api.review_item(dict(raw,num_reports=3))]
            assert await bot._poll_once(guild,rt,scheduled=True)==0
            channel.send.assert_awaited_once()
            bot._update_existing_alert.assert_awaited_once()
        finally:
            await bot.store.close()
    asyncio.run(run())
